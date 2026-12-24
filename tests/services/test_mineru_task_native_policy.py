"""Native-PDF source policy preserves frozen intent and owns one remote task."""

import asyncio
import copy
import hashlib
import json
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from config.settings import settings
from services import mineru_task_adapter
from services.mineru_task_adapter import MinerUTaskApiAdapter, MinerUTaskApiError, effective_task_params
from services.source_page_index import SourcePage
from test_mineru_task_effective_tier import NativeScenario, docx_bytes


LEGACY_POLICY = "native_pdf_first_v1"
POLICY = "native_pdf_first_v2"
V3_POLICY = "native_pdf_first_v3"
CURRENT_POLICY = "native_pdf_first_v4"
PDF = b"%PDF-1.7 synthetic policy fixture"


@pytest.fixture(autouse=True)
def standard_default(monkeypatch):
    monkeypatch.setattr(settings, "MINERU_TASK_TIER", "standard")
    monkeypatch.setattr(settings, "MINERU_TASK_BASE_URL", "http://task.test")


@pytest.fixture
def probe(monkeypatch):
    reader = AsyncMock(return_value=[SourcePage(1, "text", "N" * 40)])
    monkeypatch.setattr(mineru_task_adapter, "read_source_pages", reader, raising=False)
    return reader


async def run_policy(tmp_path, scenario, params=None, *, content=PDF, filename="source.pdf", frozen_policy=True):
    path = tmp_path / filename
    path.write_bytes(content)
    supplied = {"poll_interval_seconds": 0, **(params or {})}
    if frozen_policy:
        supplied.setdefault("source_policy", POLICY)
    frozen = copy.deepcopy(supplied)
    adapter = MinerUTaskApiAdapter(
        api_key="synthetic-test-secret", base_url="http://task.test",
        transport=httpx.MockTransport(scenario.handle),
    )
    result = await adapter.parse(str(path), supplied)
    assert supplied == frozen
    return result


def pdf_scenario(tier="standard", mode="ocr", pages=(1,)):
    return NativeScenario(suffix="pdf", artifact_tier=tier, task_tier=tier, mode=mode, page_numbers=pages)


def test_new_auto_intent_freezes_current_source_policy(monkeypatch):
    supplied = {"backend": "mineru-task-api"}
    snapshot = effective_task_params(supplied)
    assert snapshot["source_policy"] == CURRENT_POLICY
    assert snapshot["tier"] == "standard" and snapshot["method"] == "auto"
    assert supplied == {"backend": "mineru-task-api"}
    monkeypatch.setattr(settings, "MINERU_TASK_TIER", "flash")
    assert effective_task_params(snapshot) == snapshot


@pytest.mark.parametrize("policy", [LEGACY_POLICY, POLICY, V3_POLICY])
def test_frozen_older_policies_are_not_upgraded_on_replay(policy):
    snapshot = {"backend": "mineru-task-api", "tier": "standard", "method": "auto", "source_policy": policy}
    assert effective_task_params(snapshot)["source_policy"] == policy


@pytest.mark.parametrize("params", [
    {"tier": "standard"}, {"tier": "flash"}, {"method": "txt"}, {"method": "ocr"},
])
def test_explicit_profile_choices_keep_existing_policy_absence(params):
    assert "source_policy" not in effective_task_params(params)


def test_non_standard_default_does_not_enable_policy(monkeypatch):
    monkeypatch.setattr(settings, "MINERU_TASK_TIER", "basic")
    assert "source_policy" not in effective_task_params({})


@pytest.mark.parametrize("tier", [None, ""])
def test_empty_tier_follows_existing_default_resolution(tier):
    snapshot = effective_task_params({"tier": tier})
    assert snapshot["tier"] == "standard"
    assert snapshot["source_policy"] == CURRENT_POLICY


def test_frozen_standard_snapshot_without_policy_keeps_provider_auto():
    snapshot = {"backend": "mineru-task-api", "tier": "standard", "method": "auto"}
    assert "source_policy" not in effective_task_params(snapshot)


@pytest.mark.parametrize("policy", [None, "", "future", 2])
def test_unknown_source_policy_is_rejected(policy):
    with pytest.raises(MinerUTaskApiError, match="source policy"):
        effective_task_params({"source_policy": policy})


@pytest.mark.parametrize("policy", [LEGACY_POLICY, POLICY, V3_POLICY, CURRENT_POLICY])
@pytest.mark.parametrize("params", [
    {"tier": "flash"}, {"tier": "basic"}, {"tier": "advanced"},
    {"method": "txt"}, {"method": "ocr"},
])
def test_policy_rejects_conflicting_tier_or_method(params, policy):
    with pytest.raises(MinerUTaskApiError, match="standard/auto"):
        effective_task_params({"source_policy": policy, **params})


def test_task_api_polls_at_settings_rate_and_retired_hosted_name_follows_it(monkeypatch):
    from services.parse_service import build_parse_params
    monkeypatch.setattr(settings, "MINERU_POLL_INTERVAL_SECONDS", 1.0)
    task = build_parse_params(configuration={"draft_definition": {"parse": {"backend": "mineru-task-api"}}})
    retired = build_parse_params(configuration={"draft_definition": {"parse": {"backend": "mineru-api"}}})
    assert task["poll_interval_seconds"] == 1.0
    assert retired == task
    assert effective_task_params(task) == task
    assert effective_task_params({"poll_interval_seconds": 0})["poll_interval_seconds"] == 0


@pytest.fixture
def visual_pages(monkeypatch):
    finder = Mock(return_value=[])
    monkeypatch.setattr(mineru_task_adapter, "_pdf_visual_pages", finder, raising=False)
    return finder


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", [V3_POLICY, CURRENT_POLICY])
async def test_current_policy_ignores_blank_page_and_leaves_detection_to_provider(tmp_path, probe, visual_pages, policy):
    probe.return_value = [SourcePage(1, "text", "T" * 50), SourcePage(2, "image", "")]
    scenario = pdf_scenario("flash", "txt", (1, 2))
    result = await run_policy(tmp_path, scenario, {"source_policy": policy})
    assert scenario.request_body["tier"] == "flash"
    assert scenario.request_body["ocr_mode"] == "auto"
    assert scenario.calls.count(("POST", "/v1/tasks")) == 1
    assert visual_pages.call_args.args[1] == [2]
    selection = result.engine["source_selection"]
    assert selection["reason"] == "native_text_available"
    assert selection["visual_pages"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("policy,texts,visual,reason", [
    (V3_POLICY, ["T" * 50, ""], [2], "visual_page_without_text"),
    (V3_POLICY, ["", ""], [], "insufficient_native_text"),
    (CURRENT_POLICY, ["", ""], [], "insufficient_native_text"),
])
async def test_pages_without_native_text_go_to_standard_ocr(
    tmp_path, probe, visual_pages, policy, texts, visual, reason,
):
    probe.return_value = [SourcePage(number, "image", text) for number, text in enumerate(texts, 1)]
    visual_pages.return_value = visual
    scenario = pdf_scenario(pages=tuple(range(1, len(texts) + 1)))
    result = await run_policy(tmp_path, scenario, {"source_policy": policy})
    assert scenario.request_body["tier"] == "standard"
    assert scenario.request_body["ocr_mode"] == "ocr"
    assert result.engine["source_policy"] == policy
    assert result.engine["source_selection"]["reason"] == reason


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", [V3_POLICY, CURRENT_POLICY])
async def test_current_policy_visual_probe_failure_keeps_standard_ocr(tmp_path, probe, visual_pages, policy):
    probe.return_value = [SourcePage(1, "text", "T" * 50), SourcePage(2, "image", "")]
    visual_pages.side_effect = RuntimeError("synthetic")
    scenario = pdf_scenario(pages=(1, 2))
    result = await run_policy(tmp_path, scenario, {"source_policy": policy})
    assert scenario.request_body["tier"] == "standard"
    assert scenario.request_body["ocr_mode"] == "ocr"
    selection = result.engine["source_selection"]
    assert selection["reason"] == "probe_failed"
    assert selection["error_type"] == "RuntimeError"


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", [V3_POLICY, CURRENT_POLICY])
async def test_current_policy_native_route_requires_reported_mode(tmp_path, probe, policy):
    with pytest.raises(MinerUTaskApiError, match="did not report native text mode"):
        await run_policy(tmp_path, pdf_scenario("flash", None), {"source_policy": policy})


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", [V3_POLICY, CURRENT_POLICY])
async def test_current_policy_records_provider_ocr_on_the_flash_route(tmp_path, probe, policy):
    result = await run_policy(tmp_path, pdf_scenario("flash", "ocr"), {"source_policy": policy})
    assert result.engine["submitted_tier"] == "flash"
    assert result.engine["submitted_method"] == "auto"
    assert result.engine["observed_parse_mode"] == "ocr"


def test_visual_page_probe_separates_scans_from_blank_pages_and_logos(tmp_path):
    from tests.services.test_pdfium_pdf import _write_visual_pdf

    path = tmp_path / "pages.pdf"
    _write_visual_pdf(path)
    assert mineru_task_adapter._pdf_visual_pages(str(path), [1, 2, 3]) == [2]


@pytest.mark.asyncio
async def test_native_pdf_uses_one_flash_txt_task_with_fixed_character_threshold(tmp_path, probe, monkeypatch):
    monkeypatch.setattr(settings, "SOURCE_PAGE_MIN_TEXT_CHARS", 9999)
    probe.return_value = [SourcePage(1, "image", "N \n\t" * 40), SourcePage(2, "image", "中" * 80)]
    scenario = pdf_scenario("flash", "txt", (1, 2))
    result = await run_policy(tmp_path, scenario)
    assert scenario.request_body["tier"] == "flash"
    assert scenario.request_body["ocr_mode"] == "txt"
    assert scenario.calls.count(("POST", "/v1/tasks")) == 1
    assert result.engine["requested_tier"] == "standard"
    assert result.engine["submitted_tier"] == result.engine["effective_tier"] == "flash"
    assert result.engine["requested_method"] == "auto"
    assert result.engine["submitted_method"] == result.engine["observed_parse_mode"] == "txt"
    assert result.engine["method"] == "auto"
    assert result.engine["task_api_profile_version"] == 2
    selection = result.engine["source_selection"]
    assert result.engine["source_policy"] == selection["version"] == POLICY
    assert selection["reason"] == "native_text_available"
    assert selection["min_text_characters"] == 40
    assert selection["page_text_characters"] == {"1": 40, "2": 80}
    assert selection["evaluated_pages"] == [1, 2]
    assert "NNNN" not in json.dumps(selection)
    assert "中" not in json.dumps(selection, ensure_ascii=False)
    assert result.engine["source_document_hash"] == hashlib.sha256(PDF).hexdigest()


@pytest.mark.asyncio
@pytest.mark.parametrize("texts", [["", ""], ["T" * 50, ""], ["T" * 39], [" \n\t" * 50]])
async def test_scan_mixed_and_short_text_use_standard_ocr(tmp_path, probe, texts):
    probe.return_value = [SourcePage(number, "text", text) for number, text in enumerate(texts, 1)]
    scenario = pdf_scenario(pages=tuple(range(1, len(texts) + 1)))
    result = await run_policy(tmp_path, scenario)
    assert scenario.request_body["tier"] == "standard"
    assert scenario.request_body["ocr_mode"] == "ocr"
    assert result.engine["source_selection"]["reason"] == "insufficient_native_text"
    assert scenario.calls.count(("POST", "/v1/tasks")) == 1


@pytest.mark.asyncio
async def test_range_uses_only_requested_pages_for_the_native_decision(tmp_path, probe):
    probe.return_value = [SourcePage(1, "image", ""), SourcePage(2, "text", "N" * 40)]
    scenario = pdf_scenario("flash", "txt", (2,))
    result = await run_policy(tmp_path, scenario, {"page_ranges": "2"})
    assert scenario.request_body["tier"] == "flash"
    assert scenario.request_body["page_range"] == "2"
    assert result.engine["source_selection"]["evaluated_pages"] == [2]
    assert result.engine["source_selection"]["page_text_characters"] == {"1": 0, "2": 40}
    assert [page.page_no for page in result.pages] == [2]


@pytest.mark.asyncio
async def test_missing_requested_page_keeps_standard(tmp_path, probe):
    probe.return_value = [SourcePage(1, "text", "N" * 80)]
    scenario = pdf_scenario(pages=(2,))
    result = await run_policy(tmp_path, scenario, {"page_ranges": "2"})
    assert scenario.request_body["tier"] == "standard"
    assert scenario.request_body["ocr_mode"] == "ocr"
    assert result.engine["source_selection"]["reason"] == "missing_requested_pages"


@pytest.mark.asyncio
@pytest.mark.parametrize("pages", [[], [SourcePage(2, "text", "N" * 80)], [SourcePage(1, "text", "N" * 80)] * 2])
async def test_incomplete_probe_inventory_keeps_standard(tmp_path, probe, pages):
    probe.return_value = pages
    scenario = pdf_scenario()
    result = await run_policy(tmp_path, scenario)
    assert scenario.request_body["tier"] == "standard"
    assert scenario.request_body["ocr_mode"] == "ocr"
    assert result.engine["source_selection"]["reason"] == "incomplete_page_inventory"


@pytest.mark.asyncio
async def test_probe_failure_keeps_standard_and_records_only_safe_error_type(tmp_path, probe):
    probe.side_effect = RuntimeError("private source text must stay out of telemetry")
    scenario = pdf_scenario()
    result = await run_policy(tmp_path, scenario)
    assert scenario.request_body["tier"] == "standard"
    assert scenario.request_body["ocr_mode"] == "ocr"
    assert result.engine["source_selection"]["reason"] == "probe_failed"
    assert result.engine["source_selection"]["error_type"] == "RuntimeError"
    assert "private source text" not in json.dumps(result.engine)


@pytest.mark.asyncio
async def test_probe_cancellation_creates_no_remote_task(tmp_path, probe):
    probe.side_effect = asyncio.CancelledError
    scenario = pdf_scenario()
    with pytest.raises(asyncio.CancelledError):
        await run_policy(tmp_path, scenario)
    assert scenario.calls == []


@pytest.mark.asyncio
async def test_probe_is_inside_overall_deadline(tmp_path, probe):
    cancelled = asyncio.Event()

    async def wait_for_cancel(_):
        try:
            await asyncio.sleep(10)
        finally:
            cancelled.set()

    probe.side_effect = wait_for_cancel
    scenario = pdf_scenario()
    with pytest.raises(MinerUTaskApiError, match="deadline exceeded"):
        await run_policy(tmp_path, scenario, {"timeout_seconds": 0.01})
    assert cancelled.is_set()
    assert scenario.calls == []


@pytest.mark.asyncio
async def test_source_change_during_probe_is_refused_before_submission(tmp_path, probe):
    async def mutate(path):
        from pathlib import Path

        Path(path).write_bytes(b"%PDF-1.7 changed")
        return [SourcePage(1, "text", "N" * 80)]

    probe.side_effect = mutate
    scenario = pdf_scenario("flash", "txt")
    with pytest.raises(MinerUTaskApiError, match="Source document changed"):
        await run_policy(tmp_path, scenario)
    assert scenario.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tier,method", [("standard", "auto"), ("flash", "txt"), ("basic", "ocr")])
async def test_explicit_historical_profile_skips_probe(tmp_path, probe, tier, method):
    scenario = pdf_scenario(tier, "ocr" if method == "auto" else method)
    result = await run_policy(tmp_path, scenario, {"tier": tier, "method": method}, frozen_policy=False)
    probe.assert_not_awaited()
    assert scenario.request_body["tier"] == tier
    assert scenario.request_body["ocr_mode"] == method
    assert result.engine["task_api_profile_version"] == 1
    assert "source_policy" not in result.engine


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", [LEGACY_POLICY, POLICY, V3_POLICY, CURRENT_POLICY])
async def test_native_office_keeps_standard_wire_and_effective_flash_without_pdf_probe(tmp_path, probe, policy):
    scenario = NativeScenario()
    result = await run_policy(tmp_path, scenario, {"source_policy": policy}, content=docx_bytes(), filename="source.docx")
    probe.assert_not_awaited()
    assert scenario.request_body["tier"] == "standard"
    assert scenario.request_body["ocr_mode"] == "auto"
    assert result.engine["requested_tier"] == result.engine["submitted_tier"] == "standard"
    assert result.engine["effective_tier"] == "flash"
    assert result.engine["source_selection"]["reason"] == "native_office"


@pytest.mark.asyncio
@pytest.mark.parametrize("policy,method", [
    (LEGACY_POLICY, "auto"), (POLICY, "ocr"), (V3_POLICY, "ocr"), (CURRENT_POLICY, "ocr"),
])
async def test_image_keeps_standard_without_pdf_probe(tmp_path, probe, policy, method):
    scenario = NativeScenario(suffix="png", artifact_tier="standard", task_tier="standard", mode="ocr")
    result = await run_policy(tmp_path, scenario, {"source_policy": policy}, content=b"\x89PNG\r\n\x1a\nsynthetic", filename="source.png")
    probe.assert_not_awaited()
    assert result.engine["submitted_tier"] == "standard"
    assert result.engine["submitted_method"] == scenario.request_body["ocr_mode"] == method
    assert result.engine["source_selection"]["reason"] == "non_pdf"


@pytest.mark.asyncio
@pytest.mark.parametrize("tier,mode,error", [
    ("standard", "txt", "tier differs"),
    ("flash", "ocr", "explicit OCR mode"),
])
async def test_provider_must_match_actual_selected_wire_profile(tmp_path, probe, tier, mode, error):
    with pytest.raises(MinerUTaskApiError, match=error):
        await run_policy(tmp_path, pdf_scenario(tier, mode))


@pytest.mark.asyncio
async def test_v2_requires_a_reported_tier(tmp_path, probe):
    with pytest.raises(MinerUTaskApiError, match="did not report effective tier"):
        await run_policy(tmp_path, pdf_scenario(None, "txt"))


@pytest.mark.asyncio
async def test_v2_native_text_requires_reported_txt_mode(tmp_path, probe):
    with pytest.raises(MinerUTaskApiError, match="did not report native text mode"):
        await run_policy(tmp_path, pdf_scenario("flash", None))


@pytest.mark.asyncio
async def test_v2_artifact_and_task_tiers_cannot_disagree(tmp_path, probe):
    scenario = NativeScenario(suffix="pdf", artifact_tier="flash", task_tier="standard", mode="txt")
    with pytest.raises(MinerUTaskApiError, match="tier differs"):
        await run_policy(tmp_path, scenario)


@pytest.mark.asyncio
async def test_v1_preserves_missing_mode_and_tier_metadata_compatibility(tmp_path, probe):
    result = await run_policy(tmp_path, pdf_scenario(None, None), {"tier": "flash", "method": "txt"}, frozen_policy=False)
    probe.assert_not_awaited()
    assert result.engine["task_api_profile_version"] == 1
    assert result.engine["effective_tier"] == "flash"


@pytest.mark.asyncio
@pytest.mark.parametrize("texts,tier,method", [
    (["N" * 40], "flash", "txt"),
    ([""], "standard", "auto"),
    (["N" * 40, ""], "standard", "auto"),
])
async def test_frozen_legacy_policy_keeps_its_native_and_fallback_wire_profiles(tmp_path, probe, texts, tier, method):
    probe.return_value = [SourcePage(number, "text", text) for number, text in enumerate(texts, 1)]
    scenario = pdf_scenario(tier, "txt", tuple(range(1, len(texts) + 1)))
    snapshot = {"tier": "standard", "method": "auto", "source_policy": LEGACY_POLICY}
    result = await run_policy(tmp_path, scenario, snapshot)
    assert scenario.request_body["tier"] == tier
    assert scenario.request_body["ocr_mode"] == method
    assert result.engine["source_policy"] == result.engine["source_selection"]["version"] == LEGACY_POLICY
    assert result.engine["task_api_profile_version"] == 2


@pytest.mark.asyncio
async def test_frozen_legacy_policy_probe_failure_keeps_auto(tmp_path, probe):
    probe.side_effect = RuntimeError("probe failed")
    scenario = pdf_scenario("standard", "txt")
    result = await run_policy(tmp_path, scenario, {"tier": "standard", "method": "auto", "source_policy": LEGACY_POLICY})
    assert scenario.request_body["ocr_mode"] == result.engine["submitted_method"] == "auto"
    assert result.engine["source_selection"]["reason"] == "probe_failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("reported_mode,error", [("txt", "explicit OCR mode"), (None, "did not report OCR mode")])
async def test_v2_ocr_fallback_requires_reported_ocr(tmp_path, probe, reported_mode, error):
    probe.return_value = [SourcePage(1, "text", "N" * 690), SourcePage(2, "image", "")]
    with pytest.raises(MinerUTaskApiError, match=error):
        await run_policy(tmp_path, pdf_scenario("standard", reported_mode, (1, 2)))


@pytest.mark.asyncio
@pytest.mark.parametrize("content,suffix,tier,method,confirmed", [
    (PDF, "pdf", "flash", "txt", True),
    (PDF, "pdf", "flash", "auto", True),
    (PDF, "pdf", "standard", "txt", False),
    (b"\x89PNG\r\n\x1a\nsynthetic", "png", "flash", "txt", False),
    (docx_bytes(), "docx", "standard", "auto", False),
], ids=["pdf-flash-txt", "pdf-flash-auto", "pdf-standard-txt", "image-flash-txt", "office-standard-auto"])
async def test_native_text_confirmation_requires_pdf_flash_and_provider_txt(
    tmp_path, probe, monkeypatch, content, suffix, tier, method, confirmed,
):
    original = mineru_task_adapter.normalize_task_output
    confirmations = []

    def capture(directory, **kwargs):
        confirmations.append(kwargs.get("native_text_confirmed"))
        return original(directory, **kwargs)

    monkeypatch.setattr(mineru_task_adapter, "normalize_task_output", capture)
    effective_tier = "flash" if suffix == "docx" else tier
    scenario = NativeScenario(suffix=suffix, artifact_tier=effective_tier, task_tier=effective_tier, mode="txt")
    result = await run_policy(tmp_path, scenario, {"tier": tier, "method": method}, content=content, frozen_policy=False)
    assert confirmations == [confirmed]
    expected_source = "native-text" if confirmed else "unknown"
    assert all(block.source == expected_source for page in result.pages for block in page.blocks)


@pytest.mark.asyncio
@pytest.mark.parametrize("tier", ["flash", "standard"])
@pytest.mark.parametrize("observed_mode", ["txt", "ocr"])
async def test_explicit_tier_auto_request_delegates_detection_to_mineru(tmp_path, probe, tier, observed_mode):
    scenario = pdf_scenario(tier, observed_mode)

    result = await run_policy(tmp_path, scenario, {"tier": tier}, frozen_policy=False)

    probe.assert_not_awaited()
    assert scenario.request_body["tier"] == tier
    assert scenario.request_body["ocr_mode"] == "auto"
    assert scenario.calls.count(("POST", "/v1/tasks")) == 1
    assert result.engine["submitted_method"] == "auto"
    assert result.engine["observed_parse_mode"] == observed_mode
    assert "source_policy" not in result.engine
    expected = "ocr" if observed_mode == "ocr" else "native-text" if tier == "flash" else "unknown"
    assert all(block.source == expected for page in result.pages for block in page.blocks)
