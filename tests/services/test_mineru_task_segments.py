"""native_pdf_first_v4 page split: one task per run of native (Flash/auto) or visual (Standard/OCR) pages, merged."""

import asyncio
import copy
import hashlib
import io
import json
import re
import zipfile
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from config.settings import settings
from services import mineru_task_adapter, parse_service
from services.mineru_task_adapter import MinerUTaskApiAdapter, MinerUTaskApiError, effective_task_params
from services.source_page_index import SourcePage

V1, V2, V3, V4 = (f"native_pdf_first_v{n}" for n in (1, 2, 3, 4))
PDF = b"%PDF-1.7 synthetic split fixture"
PAGE_COUNT = 38
BLANK = 20  # no text, not visual: stays on the native route
VISUAL = [31, 32, 33, 35, 36, 37, 38]  # image-only pages; native page 34 sits between them
RUNS = [("flash", "auto", "1-30"), ("standard", "ocr", "31-33"), ("flash", "auto", "34"), ("standard", "ocr", "35-38")]


def pages_of(page_range):
    pages = []
    for token in page_range.split(","):
        first, _, last = token.partition("-")
        pages.extend(range(int(first), int(last or first) + 1))
    return pages


class TaskService:
    """Fake task service: one task per POST, its artifact covers exactly that task's page_range."""

    def __init__(self, *, failing_tier=None, failing_task=None, stalled_tier=None, stalled_tasks=(),
                 running_until_created=None, image_pages=()):
        self.failing_tier, self.failing_task = failing_tier, failing_task
        self.stalled_tier, self.stalled_tasks = stalled_tier, set(stalled_tasks)
        self.running_until_created = running_until_created or {}
        self.image_pages = set(image_pages)
        self.bodies, self.cancelled, self.events = [], [], []
        self.last_status = {}  # task number -> the last status the service reported for it

    def artifact(self, body):
        mode = "ocr" if body["ocr_mode"] == "ocr" else "txt"
        partial = "page_range" in body
        numbers = pages_of(body["page_range"]) if partial else list(range(1, PAGE_COUNT + 1))
        pages = []
        for number in numbers:
            blocks = [{"type": "text", "index": 0, "bbox": [0.1, 0.1, 0.9, 0.2],
                       "content": [{"type": "text", "content": f"{mode} text of page {number}"}]}]
            if number in self.image_pages:
                blocks.append({"type": "image", "index": 1, "bbox": [0.1, 0.3, 0.9, 0.9], "content": []})
            pages.append({"page_idx": number - 1, "blocks": blocks})
        data = {
            "metadata": {"file_suffix": "pdf", "producer": {"name": "mineru", "version": "4.1.3"},
                         "document": {"page_count": PAGE_COUNT, "page_count_kind": "physical"}},
            "extensions": {
                "mineru": {"tier": body["tier"], "parse_mode": mode},
                "docvortex_layout": {"version": 1, "pages": [
                    {"page_idx": number - 1, "width_pt": 595.0, "height_pt": 842.0} for number in numbers]},
            },
            "pages": pages, "is_full_document": not partial, "schema": "docvortex.middle", "schema_version": "2.0",
        }
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            archive.writestr("middle_json.json", json.dumps(data))
            archive.writestr("markdown.md", f"MD {body.get('page_range', 'all')}")
        return stream.getvalue()

    def handle(self, request):
        path = request.url.path
        if request.method == "POST" and path == "/v1/tasks":
            self.bodies.append(json.loads(request.content))
            number = len(self.bodies)
            self.events.append(("create", number))
            return httpx.Response(202, json={"task_id": f"task_{number}", "status": "pending",
                                             "files": [{"file_id": f"file_{number}", "status": "pending"}]})
        if path.endswith("/cancel"):
            self.cancelled.append(path)
            return httpx.Response(200, json={})
        number = int(re.search(r"(?:task|result)_(\d+)", path)[1])
        body = self.bodies[number - 1]
        if path.endswith("/content"):
            self.events.append(("download", number))
            return httpx.Response(200, content=self.artifact(body))
        status = ("running" if body["tier"] == self.stalled_tier or number in self.stalled_tasks
                  or number in self.running_until_created and len(self.bodies) < self.running_until_created[number]
                  else "failed" if body["tier"] == self.failing_tier or number == self.failing_task else "completed")
        self.last_status[number] = status
        return httpx.Response(200, json={"task_id": f"task_{number}", "status": status, "files": [{
            "file_id": f"file_{number}", "status": status,
            "parse": {"tier": body["tier"], "parser_version": "4.1.3", "duration_ms": 1000 * number},
            "result_url": f"http://task.test/v1/files/result_{number}/content"}]})


@pytest.fixture(autouse=True)
def task_service_settings(monkeypatch):
    monkeypatch.setattr(settings, "MINERU_TASK_TIER", "standard")
    monkeypatch.setattr(settings, "MINERU_TASK_BASE_URL", "http://task.test")
    monkeypatch.setattr(settings, "MINERU_PARSE_SECONDS_PER_PAGE", 0)  # fixed timeouts unless a test scales them


@pytest.fixture
def source(monkeypatch):
    """Probe of the 38-page document: text everywhere except the visual pages and one blank page."""
    state = Mock(visual=list(VISUAL))
    texts = {number: "" if number in VISUAL or number == BLANK else "N" * 40 for number in range(1, PAGE_COUNT + 1)}
    monkeypatch.setattr(mineru_task_adapter, "read_source_pages", AsyncMock(
        side_effect=lambda path: [SourcePage(n, "text", t) for n, t in texts.items()]))
    # Like the real probe, only the pages it is asked about can be reported.
    finder = Mock(side_effect=lambda path, pages: [n for n in pages if n in state.visual])
    monkeypatch.setattr(mineru_task_adapter, "_pdf_visual_pages", finder)
    state.finder = finder
    state.texts = texts
    return state


def set_visual(source, visual):
    source.visual = list(visual)
    for number in range(1, PAGE_COUNT + 1):
        source.texts[number] = "" if number in visual or number == BLANK else "N" * 40


async def run(tmp_path, service, params=None, policy=V4):
    path = tmp_path / "source.pdf"
    path.write_bytes(PDF)
    supplied = {"poll_interval_seconds": 0, "timeout_seconds": 300, "source_policy": policy, **(params or {})}
    frozen = copy.deepcopy(supplied)
    adapter = MinerUTaskApiAdapter(api_key="synthetic-test-secret", base_url="http://task.test",
                                   transport=httpx.MockTransport(service.handle))
    result = await adapter.parse(str(path), supplied)
    assert supplied == frozen
    return result


def submitted(service):
    return [(body["tier"], body["ocr_mode"], body.get("page_range")) for body in service.bodies]


def assert_no_task_left_running(service):
    """Every submitted task came back with its output, ended at the provider, or was cancelled there."""
    for number in range(1, len(service.bodies) + 1):
        assert (("download", number) in service.events or service.last_status.get(number) in ("failed", "cancelled")
                or f"/v1/tasks/task_{number}/cancel" in service.cancelled), f"task_{number} left running"


@pytest.mark.asyncio
async def test_v4_submits_one_task_per_run_of_one_kind_in_page_order(tmp_path, source):
    service = TaskService()
    await run(tmp_path, service)
    assert submitted(service) == RUNS
    assert [body["files"][0]["sha256sum"] for body in service.bodies] == [hashlib.sha256(PDF).hexdigest()] * 4
    assert source.finder.call_args.args[1] == [BLANK, *VISUAL]  # only sparse pages are checked for visual content


@pytest.mark.asyncio
async def test_runs_are_submitted_together_and_merged_in_page_order(tmp_path, source):
    # The first run only completes once every run has been submitted: one run after another would time out.
    service = TaskService(running_until_created={1: 4})
    result = await run(tmp_path, service, {"timeout_seconds": 1, "poll_interval_seconds": 0.01})
    assert submitted(service) == RUNS
    assert service.events.index(("create", 4)) < service.events.index(("download", 1))
    assert result.markdown == "\n\n".join(f"MD {run}" for _, _, run in RUNS)
    assert [page.page_no for page in result.pages] == list(range(1, PAGE_COUNT + 1))
    assert [segment["page_ranges"] for segment in result.engine["segments"]] == [run for _, _, run in RUNS]


@pytest.mark.asyncio
async def test_merged_pages_are_physical_and_keep_each_runs_provenance(tmp_path, source):
    result = await run(tmp_path, TaskService())
    assert [page.page_no for page in result.pages] == list(range(1, PAGE_COUNT + 1))
    block_ids = [block.id for page in result.pages for block in page.blocks]
    assert len(block_ids) == len(set(block_ids)) == PAGE_COUNT
    by_page = {page.page_no: page.blocks[0] for page in result.pages}
    for number, block in by_page.items():
        visual = number in VISUAL
        assert block.id == f"p{number}-b1"
        assert block.source == ("ocr" if visual else "native-text")
        assert block.text == f"{'ocr' if visual else 'txt'} text of page {number}"
    assert by_page[34].source == "native-text" and by_page[33].source == by_page[35].source == "ocr"


@pytest.mark.asyncio
@pytest.mark.parametrize("visual,runs", [
    (VISUAL, ["1-30", "31-33", "34", "35-38"]),
    ([2], ["1", "2", "3-38"]),  # a scanned signature page inside a native document
    ([1, 2, 3], ["1-3", "4-38"]),
    (list(range(31, 39)), ["1-30", "31-38"]),
])
async def test_markdown_concatenates_in_physical_page_order(tmp_path, source, visual, runs):
    set_visual(source, visual)
    service = TaskService()
    result = await run(tmp_path, service)
    assert [body["page_range"] for body in service.bodies] == runs
    assert [body["tier"] for body in service.bodies] == [
        "standard" if int(run.split("-")[0]) in visual else "flash" for run in runs]
    assert result.markdown == "\n\n".join(f"MD {run}" for run in runs)
    assert not any("page order" in warning for warning in result.warnings)
    assert [page.page_no for page in result.pages] == list(range(1, PAGE_COUNT + 1))


@pytest.mark.asyncio
async def test_coverage_is_recomputed_over_the_union(tmp_path, source):
    result = await run(tmp_path, TaskService())
    coverage = result.engine["coverage"]
    assert coverage["status"] == "complete" and coverage["reason"] == "all_source_pages_represented"
    assert coverage["page_inventory_complete"] is True
    assert coverage["expected_page_count"] == PAGE_COUNT
    assert coverage["reported_pages"] == coverage["observed_page_numbers"] == list(range(1, PAGE_COUNT + 1))
    assert list(coverage["page_states"]) == [str(n) for n in range(1, PAGE_COUNT + 1)]
    assert set(coverage["page_states"].values()) == {"parsed"}
    assert coverage["uninterpreted_image_pages"] == []


@pytest.mark.asyncio
async def test_downstream_provenance_reads_the_merged_coverage(tmp_path, source, monkeypatch):
    monkeypatch.setattr(parse_service, "_pdf_page_count", lambda path: PAGE_COUNT)
    result = await run(tmp_path, TaskService())
    annotated = parse_service.annotate_parse_provenance(result, str(tmp_path / "source.pdf"), effective_task_params(
        {"source_policy": V4, "timeout_seconds": 300}))
    assert annotated.engine["coverage"]["status"] == "complete"
    assert annotated.engine["coverage"]["observed_page_numbers"] == list(range(1, PAGE_COUNT + 1))


@pytest.mark.asyncio
async def test_uninterpreted_image_page_keeps_the_union_incomplete(tmp_path, source):
    result = await run(tmp_path, TaskService(image_pages=[32]))
    coverage = result.engine["coverage"]
    assert coverage["status"] == "incomplete" and coverage["reason"] == "uninterpreted_visual_content"
    assert coverage["uninterpreted_image_pages"] == [32]
    assert coverage["page_inventory_complete"] is True
    assert coverage["page_states"]["32"] == "unknown"
    assert result.engine["image_placeholders"] == ["p32-b2"]
    assert result.engine["provider_block_types"] == {"text": PAGE_COUNT, "image": 1}


@pytest.mark.asyncio
async def test_caller_page_ranges_limit_every_run(tmp_path, source):
    service = TaskService()
    result = await run(tmp_path, service, {"page_ranges": "30-35"})
    assert submitted(service) == [
        ("flash", "auto", "30"), ("standard", "ocr", "31-33"), ("flash", "auto", "34"), ("standard", "ocr", "35")]
    assert source.finder.call_args.args[1] == [31, 32, 33, 35]
    assert [page.page_no for page in result.pages] == list(range(30, 36))
    assert result.markdown == "MD 30\n\nMD 31-33\n\nMD 34\n\nMD 35"
    coverage = result.engine["coverage"]
    assert coverage["status"] == "incomplete" and coverage["page_inventory_complete"] is False
    assert coverage["reported_pages"] == list(range(30, 36)) and coverage["expected_page_count"] == PAGE_COUNT


@pytest.mark.asyncio
async def test_a_run_never_spans_pages_the_caller_skipped(tmp_path, source):
    service = TaskService()
    result = await run(tmp_path, service, {"page_ranges": "30-31,33-35"})
    # 31 and 33 are both image-only but page 32 was not requested, so they are separate runs with exact ranges.
    assert submitted(service) == [("flash", "auto", "30"), ("standard", "ocr", "31"), ("standard", "ocr", "33"),
                                  ("flash", "auto", "34"), ("standard", "ocr", "35")]
    assert [page.page_no for page in result.pages] == [30, 31, 33, 34, 35]
    assert result.markdown == "MD 30\n\nMD 31\n\nMD 33\n\nMD 34\n\nMD 35"
    assert [segment["page_ranges"] for segment in result.engine["segments"]] == ["30", "31", "33", "34", "35"]
    coverage = result.engine["coverage"]
    assert coverage["reported_pages"] == [30, 31, 33, 34, 35] and coverage["status"] == "incomplete"


@pytest.mark.asyncio
async def test_native_runs_separated_by_a_skipped_page_are_not_joined(tmp_path, source):
    service = TaskService()
    await run(tmp_path, service, {"page_ranges": "1-2,4-5,31"})
    assert submitted(service) == [("flash", "auto", "1-2"), ("flash", "auto", "4-5"), ("standard", "ocr", "31")]


@pytest.mark.asyncio
async def test_engine_top_level_values_describe_every_task(tmp_path, source):
    service = TaskService()
    engine = (await run(tmp_path, service)).engine
    assert engine["requested_tier"] == "standard" and engine["requested_method"] == engine["method"] == "auto"
    assert engine["submitted_tier"] == engine["effective_tier"] == engine["tier"] == "flash+standard"
    assert engine["submitted_method"] == "auto+ocr"
    assert engine["observed_parse_mode"] == "txt+ocr"
    assert engine["provider_task_id"] == "task_1+task_2+task_3+task_4"
    assert engine["provider_file_id"] == "file_1+file_2+file_3+file_4"
    assert engine["provider_duration_ms"] == 10000
    assert engine["http_requests"] == {"create": 4, "upload": 0, "poll": 4, "download": 4}
    assert engine["upload_requests"] == 0
    assert engine["source_upload_required"] is False and engine["source_upload_acknowledged"] is False
    assert engine["task_wall_seconds"] >= max(segment["task_wall_seconds"] for segment in engine["segments"])
    assert engine["source_policy"] == engine["source_selection"]["version"] == V4
    assert engine["source_selection"]["reason"] == "visual_page_without_text"
    assert engine["source_selection"]["visual_pages"] == VISUAL
    assert "split_fallback" not in engine["source_selection"]
    assert engine["task_api_profile_version"] == 2
    assert engine["source_document_hash"] == hashlib.sha256(PDF).hexdigest()
    assert engine["normalizer"] == mineru_task_adapter.normalize_task_output.__globals__["NORMALIZER_VERSION"]
    assert engine["version"] == "4.1.3" and engine["provider_parser_version"] == "4.1.3"
    assert engine["page_reference_kind"] == "physical"
    assert [(s["role"], s["page_ranges"], s["pages"], s["submitted_tier"], s["submitted_method"],
             s["effective_tier"], s["observed_parse_mode"], s["provider_task_id"], s["provider_file_id"],
             s["provider_duration_ms"]) for s in engine["segments"]] == [
        ("native", "1-30", 30, "flash", "auto", "flash", "txt", "task_1", "file_1", 1000),
        ("visual", "31-33", 3, "standard", "ocr", "standard", "ocr", "task_2", "file_2", 2000),
        ("native", "34", 1, "flash", "auto", "flash", "txt", "task_3", "file_3", 3000),
        ("visual", "35-38", 4, "standard", "ocr", "standard", "ocr", "task_4", "file_4", 4000),
    ]
    assert all(s["task_wall_seconds"] >= 0 for s in engine["segments"])
    json.dumps(engine)  # the engine is stored as JSON


@pytest.mark.asyncio
async def test_each_run_has_its_own_page_scaled_timeout(tmp_path, source, monkeypatch):
    monkeypatch.setattr(settings, "MINERU_PARSE_SECONDS_PER_PAGE", 20)
    monkeypatch.setattr(mineru_task_adapter, "_pdf_page_count", lambda path: PAGE_COUNT)
    delays, real = [], asyncio.timeout
    monkeypatch.setattr(mineru_task_adapter.asyncio, "timeout", lambda delay: (delays.append(delay), real(delay))[1])
    await run(tmp_path, TaskService())
    # probe: 38 pages -> 760; runs: 30 pages -> 600, then 3, 1 and 4 pages -> the 300 floor
    assert delays[:5] == [760, 600, 300, 300, 300]


@pytest.mark.asyncio
async def test_eight_runs_are_still_split(tmp_path, source):
    set_visual(source, [1, 3, 5, 7])  # 1 / 2 / 3 / 4 / 5 / 6 / 7 / 8-38
    service = TaskService()
    result = await run(tmp_path, service)
    assert len(service.bodies) == len(result.engine["segments"]) == 8
    assert "split_fallback" not in result.engine["source_selection"]


@pytest.mark.asyncio
@pytest.mark.parametrize("page_ranges,expected_range", [(None, None), ("1-20", "1-20")])
async def test_too_many_runs_fall_back_to_one_standard_ocr_task_and_record_why(
        tmp_path, source, page_ranges, expected_range):
    set_visual(source, [2, 4, 6, 8])
    service = TaskService()
    result = await run(tmp_path, service, {"page_ranges": page_ranges} if page_ranges else None)
    assert submitted(service) == [("standard", "ocr", expected_range)]
    selection = result.engine["source_selection"]
    assert selection["split_fallback"] == "too_many_runs"
    assert selection["reason"] == "visual_page_without_text" and selection["visual_pages"] == [2, 4, 6, 8]
    assert result.engine["source_policy"] == V4
    assert result.engine["submitted_tier"] == "standard" and result.engine["submitted_method"] == "ocr"
    assert "segments" not in result.engine
    assert result.markdown == f"MD {expected_range or 'all'}"
    assert {page.blocks[0].source for page in result.pages} == {"ocr"}


@pytest.mark.asyncio
async def test_failed_visual_run_fails_the_whole_parse(tmp_path, source):
    service = TaskService(failing_tier="standard")
    with pytest.raises(MinerUTaskApiError, match="ended with failed"):
        await run(tmp_path, service)
    assert submitted(service) == RUNS
    assert_no_task_left_running(service)


@pytest.mark.asyncio
async def test_failed_native_run_fails_the_whole_parse(tmp_path, source):
    service = TaskService(failing_tier="flash")
    with pytest.raises(MinerUTaskApiError, match="ended with failed"):
        await run(tmp_path, service)
    assert submitted(service) == RUNS
    assert_no_task_left_running(service)


@pytest.mark.asyncio
async def test_failure_of_a_later_run_discards_the_earlier_runs(tmp_path, source):
    service = TaskService(failing_task=3)
    with pytest.raises(MinerUTaskApiError, match="ended with failed"):
        await run(tmp_path, service)
    assert submitted(service) == RUNS
    assert_no_task_left_running(service)


@pytest.mark.asyncio
async def test_a_failed_run_cancels_the_runs_still_in_flight(tmp_path, source):
    service = TaskService(failing_task=1, stalled_tasks={2, 3, 4})
    with pytest.raises(MinerUTaskApiError, match="ended with failed"):
        await run(tmp_path, service, {"timeout_seconds": 30, "poll_interval_seconds": 0.01})
    assert sorted(service.cancelled) == [f"/v1/tasks/task_{n}/cancel" for n in (2, 3, 4)]


@pytest.mark.asyncio
async def test_run_timeout_cancels_that_task_and_fails_the_parse(tmp_path, source):
    service = TaskService(stalled_tier="standard")
    with pytest.raises(MinerUTaskApiError, match="deadline exceeded"):
        await run(tmp_path, service, {"timeout_seconds": 0.05, "poll_interval_seconds": 0.01})
    assert len(service.bodies) == 4
    assert {"/v1/tasks/task_2/cancel", "/v1/tasks/task_4/cancel"} <= set(service.cancelled)
    assert_no_task_left_running(service)


@pytest.mark.asyncio
async def test_cancellation_while_runs_are_in_flight_cancels_every_task(tmp_path, source):
    service = TaskService(stalled_tasks={1, 2, 3, 4})
    running = asyncio.create_task(run(tmp_path, service, {"timeout_seconds": 30, "poll_interval_seconds": 0.01}))
    async with asyncio.timeout(5):  # a regression must fail, not hang
        while len(service.bodies) < 4:
            await asyncio.sleep(0.01)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert sorted(service.cancelled) == [f"/v1/tasks/task_{n}/cancel" for n in (1, 2, 3, 4)]


@pytest.mark.asyncio
@pytest.mark.parametrize("policy,expected", [
    (V1, ("standard", "auto")),
    (V2, ("standard", "ocr")),
    (V3, ("standard", "ocr")),
])
async def test_frozen_older_policies_replay_the_mixed_pdf_as_one_whole_document_task(tmp_path, source, policy, expected):
    service = TaskService()
    result = await run(tmp_path, service, policy=policy)
    assert [(tier, method, range_) for tier, method, range_ in submitted(service)] == [(*expected, None)]
    assert "segments" not in result.engine
    assert "split_fallback" not in result.engine["source_selection"]
    assert result.engine["source_policy"] == policy


@pytest.mark.asyncio
async def test_frozen_v3_never_records_a_split_fallback_however_fragmented_the_pages(tmp_path, source):
    set_visual(source, [2, 4, 6, 8])
    service = TaskService()
    result = await run(tmp_path, service, policy=V3)
    assert submitted(service) == [("standard", "ocr", None)]
    assert "split_fallback" not in result.engine["source_selection"]


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario,reason", [("scan", "insufficient_native_text"), ("probe_failed", "probe_failed")])
async def test_v4_other_reasons_keep_whole_document_ocr(tmp_path, source, monkeypatch, scenario, reason):
    if scenario == "scan":
        source.texts.update({number: "" for number in source.texts})
    else:
        source.finder.side_effect = RuntimeError("synthetic")
    service = TaskService()
    result = await run(tmp_path, service)
    assert submitted(service) == [("standard", "ocr", None)]
    assert result.engine["source_selection"]["reason"] == reason
    assert "segments" not in result.engine


@pytest.mark.asyncio
async def test_v4_text_pdf_stays_one_flash_task(tmp_path, source):
    source.visual = []
    source.texts.update({number: "N" * 40 for number in source.texts})
    service = TaskService()
    result = await run(tmp_path, service)
    assert submitted(service) == [("flash", "auto", None)]
    assert "segments" not in result.engine
