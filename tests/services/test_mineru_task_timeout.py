"""MinerU task timeout grows with page count; the frozen value is a floor and the job deadline still wins."""

import asyncio
import copy
import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from config.settings import Settings, settings
from services import extract_service as ex
from services import mineru_task_adapter
from services.mineru_task_adapter import MinerUTaskApiAdapter, effective_task_params, task_timeout_seconds
from test_mineru_task_effective_tier import NativeScenario, docx_bytes
from tests.services.test_pdfium_pdf import _write_visual_pdf

PDF = b"%PDF-1.7 synthetic timeout fixture"
# What the Extract/Parse paths freeze today (PARSE_DEFAULTS), with an explicit tier so no source probe runs.
FROZEN = {"tier": "flash", "method": "txt", "timeout_seconds": 300, "poll_interval_seconds": 0}


@pytest.fixture(autouse=True)
def task_service(monkeypatch):
    monkeypatch.setattr(settings, "MINERU_TASK_BASE_URL", "http://task.test")
    monkeypatch.setattr(settings, "MINERU_PARSE_SECONDS_PER_PAGE", 5)
    monkeypatch.setattr(settings, "MINERU_PARSE_TIMEOUT_MAX_SECONDS", 900)


@pytest.fixture
def timeouts(monkeypatch):
    """Every asyncio.timeout() delay the adapter arms; the first is the task deadline."""
    seen = []
    real = asyncio.timeout

    def spy(delay):
        seen.append(delay)
        return real(delay)

    monkeypatch.setattr(mineru_task_adapter.asyncio, "timeout", spy)
    return seen


@pytest.fixture
def pdf_pages(monkeypatch):
    """Page count the adapter reads from the PDF; fake PDF bytes cannot be opened by pdfium."""
    calls = []

    def count(path):
        calls.append(path)
        return count.pages

    count.pages = 107
    count.calls = calls
    monkeypatch.setattr(mineru_task_adapter, "_pdf_page_count", count, raising=False)
    return count


async def parse(tmp_path, params, *, content=PDF, filename="source.pdf", page_numbers=(1,), suffix="pdf",
                tier="flash"):
    path = tmp_path / filename
    path.write_bytes(content)
    scenario = NativeScenario(suffix=suffix, artifact_tier=tier, task_tier=tier, mode="txt", page_numbers=page_numbers)
    frozen = copy.deepcopy(params)
    adapter = MinerUTaskApiAdapter(
        api_key="synthetic-test-secret", base_url="http://task.test",
        transport=httpx.MockTransport(scenario.handle),
    )
    result = await adapter.parse(str(path), params)
    assert params == frozen  # replay input is never rewritten
    return result


def test_settings_defaults():
    assert Settings.model_fields["MINERU_PARSE_SECONDS_PER_PAGE"].default == 5
    assert Settings.model_fields["MINERU_PARSE_TIMEOUT_MAX_SECONDS"].default == 900


@pytest.mark.parametrize("base,pages,expected", [
    (300, None, 300),
    (300, 0, 300),
    (300, 38, 300),
    (300, 60, 300),
    (300, 61, 305),
    (300, 107, 535),
    (300, 180, 900),
    (300, 1000, 900),
    # An explicit timeout above the cap is never shortened by the cap.
    (1200, 50, 1200),
    (1200, 1000, 1200),
    (0.01, None, 0.01),
])
def test_timeout_is_the_page_scaled_value_between_the_frozen_floor_and_the_cap(base, pages, expected):
    assert task_timeout_seconds(base, pages) == expected


def test_zero_seconds_per_page_disables_scaling(monkeypatch):
    monkeypatch.setattr(settings, "MINERU_PARSE_SECONDS_PER_PAGE", 0)
    assert task_timeout_seconds(300, 1000) == 300


def test_frozen_params_keep_their_timeout_on_replay():
    snapshot = effective_task_params({"timeout_seconds": 300})
    assert snapshot["timeout_seconds"] == 300
    assert effective_task_params(snapshot) == snapshot


def test_pdf_page_count_reads_the_real_file(tmp_path):
    path = tmp_path / "pages.pdf"
    _write_visual_pdf(path)
    assert mineru_task_adapter._pdf_page_count(str(path)) == 3


@pytest.mark.asyncio
async def test_pdf_timeout_scales_with_its_page_count(tmp_path, timeouts, pdf_pages):
    await parse(tmp_path, FROZEN)
    assert timeouts[0] == 535
    assert pdf_pages.calls == [str(tmp_path / "source.pdf")]


@pytest.mark.asyncio
async def test_missing_timeout_param_uses_the_setting_as_floor(tmp_path, monkeypatch, timeouts, pdf_pages):
    monkeypatch.setattr(settings, "MINERU_PARSE_TIMEOUT_SECONDS", 700)
    await parse(tmp_path, {k: v for k, v in FROZEN.items() if k != "timeout_seconds"})
    assert timeouts[0] == 700


@pytest.mark.asyncio
async def test_page_ranges_size_the_timeout_without_opening_the_pdf(tmp_path, monkeypatch, timeouts, pdf_pages):
    monkeypatch.setattr(settings, "MINERU_PARSE_TIMEOUT_MAX_SECONDS", 400)
    await parse(tmp_path, {**FROZEN, "page_ranges": "1-100"}, page_numbers=tuple(range(1, 101)))
    assert timeouts[0] == 400
    assert pdf_pages.calls == []


@pytest.mark.asyncio
async def test_few_requested_pages_keep_the_frozen_timeout(tmp_path, timeouts, pdf_pages):
    await parse(tmp_path, {**FROZEN, "page_ranges": "2"}, page_numbers=(2,))
    assert timeouts[0] == 300
    assert pdf_pages.calls == []


@pytest.mark.asyncio
async def test_unreadable_pdf_keeps_the_frozen_timeout(tmp_path, timeouts, monkeypatch):
    def unreadable(path):
        raise RuntimeError("synthetic")

    monkeypatch.setattr(mineru_task_adapter, "_pdf_page_count", unreadable, raising=False)
    await parse(tmp_path, FROZEN)
    assert timeouts[0] == 300


@pytest.mark.asyncio
async def test_non_pdf_keeps_the_frozen_timeout(tmp_path, timeouts, pdf_pages):
    await parse(tmp_path, {**FROZEN, "tier": "standard", "method": "auto"}, content=docx_bytes(),
                filename="source.docx", suffix="docx")
    assert timeouts[0] == 300
    assert pdf_pages.calls == []


@pytest.mark.asyncio
async def test_job_deadline_still_bounds_a_page_scaled_parse(tmp_path, monkeypatch, timeouts, pdf_pages):
    """The task's own limit (535 s here) may exceed what the Extract job has left; the job deadline cancels first."""
    cancelled = []

    def handle(request):
        if request.method == "POST" and request.url.path == "/v1/tasks":
            return httpx.Response(202, json={"task_id": "job_stuck", "status": "pending",
                                             "files": [{"file_id": "file_stuck", "status": "pending"}]})
        if request.url.path.endswith("/cancel"):
            cancelled.append(request.url.path)
            return httpx.Response(200, json={})
        return httpx.Response(200, json={"task_id": "job_stuck", "status": "running",
                                         "files": [{"file_id": "file_stuck", "status": "running"}]})

    adapter = MinerUTaskApiAdapter(
        api_key="synthetic-test-secret", base_url="http://task.test", transport=httpx.MockTransport(handle),
    )
    monkeypatch.setattr(ex, "get_parser_adapter", lambda params: adapter)
    path = tmp_path / "source.pdf"
    path.write_bytes(PDF)
    deadline = datetime.now(timezone.utc) + timedelta(seconds=0.3)

    started = time.monotonic()
    with pytest.raises(ex.ExtractFailure) as caught:
        await ex._parse_for_extract(str(path), {**FROZEN, "poll_interval_seconds": 0.01}, None, deadline,
                                    "full_document_parse")

    assert caught.value.reason == "deadline_exceeded"
    assert time.monotonic() - started < 5
    assert timeouts[0] == 535
    assert cancelled == ["/v1/tasks/job_stuck/cancel"]


def test_status_checks_start_fast_and_never_exceed_the_frozen_interval():
    from services.mineru_task_adapter import next_poll_delay

    assert next_poll_delay(0, 1.0) == 0.2
    assert next_poll_delay(5, 1.0) == 0.5
    assert next_poll_delay(60, 1.0) == 1.0
    assert next_poll_delay(60, 0) == 0
    waited, checks = 0.0, 0
    while waited < 40:
        waited += next_poll_delay(waited, 1.0)
        checks += 1
    assert checks < 60
