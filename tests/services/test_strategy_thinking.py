"""Under task-context-v2 an Extraction Strategy selects the thinking level (ADR-0018)."""
import json

import pytest

from services import extract_service
from services.extract_service import (
    ExtractFailure,
    build_execution_spec,
    published_parse_profile_spec,
    resolve_extract_spec,
)
from tests.services.test_extract_service import (
    _committed_ok, _job, _llm_result, _parse_row, _patch_env, _task_result,
)

SCHEMA = {"type": "object", "properties": {"owner": {"type": "string"}},
          "required": ["owner"], "additionalProperties": False}
SOURCE = {"pages": [{"page_no": 1, "blocks": [
    {"id": "p1-b1", "type": "text", "text": "owner Alice", "reading_order": 1},
]}]}
LEVELS = [(None, "disabled"), ("full_document", "disabled"),
          ("source_page_routed", "disabled"), ("agentic_source_page_routed", "enabled")]


def _settings(monkeypatch, *, policy="task-context-v2", thinking="disabled"):
    monkeypatch.setattr(extract_service.settings, "EXTRACT_CONTEXT_POLICY", policy)
    monkeypatch.setattr(extract_service.settings, "EXTRACT_THINKING", thinking)
    monkeypatch.setattr(extract_service.settings, "LLM_MAX_OUTPUT_TOKENS", 8000)
    monkeypatch.setattr(extract_service.settings, "EXTRACT_OUTPUT_RESERVE_TOKENS", 20000)


def _definition(strategy=None):
    definition = {"target": "per_doc", "data_schema": SCHEMA}
    if strategy is not None:
        definition["extraction_strategy"] = strategy
    return definition


def _draft(block_id="p1-b1"):
    return _llm_result(json.dumps({"data": {"owner": "Alice"}, "evidence": {"/owner": [block_id]}}))


def _admitted(strategy):
    job = _job(schema=SCHEMA)
    job["execution_spec"] = build_execution_spec(_definition(strategy))
    return job


@pytest.mark.parametrize("strategy, level", LEVELS)
def test_snapshot_freezes_the_level_of_its_strategy(monkeypatch, strategy, level):
    _settings(monkeypatch)
    spec = build_execution_spec(_definition(strategy))
    assert spec["effective_params"]["thinking"] == level
    assert resolve_extract_spec({"execution_spec": spec})["thinking"] == level


def test_normal_follows_the_deployment_setting_and_other_tiers_do_not(monkeypatch):
    _settings(monkeypatch, thinking="auto")
    assert build_execution_spec(_definition("full_document"))["effective_params"]["thinking"] == "auto"
    assert build_execution_spec(_definition("agentic_source_page_routed"))["effective_params"]["thinking"] == "enabled"


def test_illegal_strategy_is_still_rejected_downstream(monkeypatch):
    _settings(monkeypatch)
    spec = build_execution_spec(_definition(["not", "a", "strategy"]))
    with pytest.raises(ExtractFailure) as caught:
        resolve_extract_spec({"execution_spec": spec})
    assert caught.value.reason == "strategy_invalid"


def test_published_revision_envelope_keeps_the_level(monkeypatch):
    _settings(monkeypatch)
    definition = _definition("source_page_routed")
    envelope = published_parse_profile_spec("r1", build_execution_spec(definition))
    assert envelope["thinking"] == "disabled"
    job = {"execution_spec": envelope, "configuration_revision_id": "r1"}
    resolved = resolve_extract_spec(job, revision={"id": "r1", "definition": definition})
    assert resolved["thinking"] == "disabled"
    envelope_without_level = {key: value for key, value in envelope.items() if key != "thinking"}
    job["execution_spec"] = envelope_without_level
    assert "thinking" not in resolve_extract_spec(job, revision={"id": "r1", "definition": definition})


@pytest.mark.parametrize("value", ["extreme", 3, None])
def test_invalid_frozen_level_fails_the_job(monkeypatch, value):
    _settings(monkeypatch)
    spec = build_execution_spec(_definition())
    spec["effective_params"]["thinking"] = value
    with pytest.raises(ExtractFailure) as caught:
        resolve_extract_spec({"execution_spec": spec})
    assert caught.value.reason == "thinking_invalid"


def test_thinking_reserves_more_output_so_less_source_fits(monkeypatch):
    _settings(monkeypatch)
    off = extract_service._source_budget_tokens(SCHEMA, "per_doc", thinking="disabled")
    on = extract_service._source_budget_tokens(SCHEMA, "per_doc", thinking="high")
    assert off - on == 12000


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy, frozen, later, wire, cap", [
    ("full_document", None, "enabled", ("disabled", None), 8000),
    ("source_page_routed", None, "disabled", ("disabled", None), 20000),
    ("agentic_source_page_routed", None, "disabled", ("enabled", None), 20000),
    # Jobs and revisions frozen before ADR-0040 still carry a level; it is sent as it was frozen.
    ("source_page_routed", "low", "disabled", (None, "low"), 20000),
])
async def test_job_sends_the_frozen_level_even_if_the_setting_later_changes(
        monkeypatch, strategy, frozen, later, wire, cap):
    _settings(monkeypatch)
    job = _admitted(strategy)
    if frozen:
        job["execution_spec"]["effective_params"]["thinking"] = frozen
    monkeypatch.setattr(extract_service.settings, "EXTRACT_THINKING", later)
    _patch_env(monkeypatch, parse_row=_parse_row(SOURCE), llm_responses=[_draft()])
    await extract_service.handle_extract_job(job)
    _, engine = _committed_ok()
    options = extract_service.invoke_llm.await_args.kwargs
    assert (options["thinking"], options["reasoning_effort"]) == wire
    assert options["max_output_tokens"] == cap
    level = job["execution_spec"]["effective_params"]["thinking"]
    assert engine["thinking"] == level
    assert engine["execution_profile"]["thinking"] == level
    assert engine["extraction_strategy"] == strategy


@pytest.mark.asyncio
async def test_reread_keeps_the_frozen_level(monkeypatch):
    _settings(monkeypatch)
    _patch_env(monkeypatch, parse_row=_parse_row(SOURCE), llm_responses=[
        _draft("p9-b9"), _llm_result("not json"), _draft()])
    await extract_service.handle_extract_job(_admitted("agentic_source_page_routed"))
    calls = extract_service.invoke_llm.await_args_list
    assert len(calls) == 3
    extraction = [calls[0], calls[2]]
    assert [call.kwargs["thinking"] for call in extraction] == ["enabled", "enabled"]
    assert [call.kwargs["max_output_tokens"] for call in extraction] == [20000, 20000]
    # The citation call always runs unthinking with a bounded output.
    assert calls[1].kwargs["thinking"] == "disabled"
    assert calls[1].kwargs["temperature"] == 0.0
    assert calls[1].kwargs["max_output_tokens"] == 4096


@pytest.mark.asyncio
async def test_snapshot_without_a_level_keeps_using_the_setting(monkeypatch):
    _settings(monkeypatch, thinking="disabled")
    job = _job(schema=SCHEMA)
    job["execution_spec"]["effective_params"]["context_policy"] = "task-context-v2"
    _patch_env(monkeypatch, parse_row=_parse_row(SOURCE), llm_responses=[_draft()])
    await extract_service.handle_extract_job(job)
    _, engine = _committed_ok()
    assert extract_service.invoke_llm.await_args.kwargs["thinking"] == "disabled"
    assert extract_service.invoke_llm.await_args.kwargs["max_output_tokens"] == 8000
    assert engine["thinking"] == "disabled"


def test_output_reserve_adds_the_thinking_budget_only_when_effective(monkeypatch):
    _settings(monkeypatch, thinking="enabled")
    monkeypatch.setattr(extract_service.settings, "LLM_MODEL_ID", "qwen3.8-27b")
    monkeypatch.setattr(extract_service.settings, "EXTRACT_THINKING_BUDGET_TOKENS", 4096)
    assert extract_service.output_reserve_tokens() == 8000 + 4096
    assert extract_service.output_reserve_tokens("high") == 8000 + 4096

    monkeypatch.setattr(extract_service.settings, "EXTRACT_THINKING_BUDGET_TOKENS", 0)
    assert extract_service.output_reserve_tokens() == 20000

    monkeypatch.setattr(extract_service.settings, "EXTRACT_THINKING_BUDGET_TOKENS", 4096)
    monkeypatch.setattr(extract_service.settings, "LLM_MODEL_ID", "deepseek-flash")
    assert extract_service.output_reserve_tokens() == 20000

    monkeypatch.setattr(extract_service.settings, "LLM_MODEL_ID", "qwen3.8-27b")
    monkeypatch.setattr(extract_service.settings, "EXTRACT_THINKING", "disabled")
    assert extract_service.output_reserve_tokens() == 8000


@pytest.mark.asyncio
async def test_job_passes_the_qwen_thinking_budget_with_one_request(monkeypatch):
    _settings(monkeypatch, thinking="enabled")
    monkeypatch.setattr(extract_service.settings, "LLM_MODEL_ID", "qwen3.8-27b")
    monkeypatch.setattr(extract_service.settings, "EXTRACT_THINKING_BUDGET_TOKENS", 4096)
    _patch_env(monkeypatch, parse_row=_parse_row(SOURCE),
               llm_responses=[_task_result({"owner": "Alice"})])
    job = _admitted("full_document")
    job["parse_result_id"] = "bound-parse"

    await extract_service.handle_extract_job(job)

    _, engine = _committed_ok()
    options = extract_service.invoke_llm.await_args.kwargs
    assert options["thinking_budget"] == 4096
    assert options["max_output_tokens"] == 8000 + 4096
    assert extract_service.consume_extract_request.await_count == 1
    assert len(engine["usage"]["calls"]) == 1
    assert engine["execution_profile"]["thinking_budget_tokens"] == 4096


@pytest.mark.asyncio
async def test_job_omits_the_thinking_budget_when_not_configured(monkeypatch):
    _settings(monkeypatch, thinking="enabled")
    monkeypatch.setattr(extract_service.settings, "LLM_MODEL_ID", "qwen3.8-27b")
    monkeypatch.setattr(extract_service.settings, "EXTRACT_THINKING_BUDGET_TOKENS", 0)
    _patch_env(monkeypatch, parse_row=_parse_row(SOURCE),
               llm_responses=[_task_result({"owner": "Alice"})])

    await extract_service.handle_extract_job(_admitted("full_document"))

    options = extract_service.invoke_llm.await_args.kwargs
    assert "thinking_budget" not in options
    assert options["max_output_tokens"] == 20000


def test_cite_sources_default_snapshot_and_envelope_are_unchanged(monkeypatch):
    _settings(monkeypatch)
    definition = _definition()
    spec = build_execution_spec(definition)
    assert spec == build_execution_spec(definition, cite_sources=True)
    assert "cite_sources" not in spec["effective_params"]
    assert "cite_sources" not in published_parse_profile_spec("r1", spec)
    assert "cite_sources" not in resolve_extract_spec({"execution_spec": spec})


def test_cite_sources_off_is_frozen_in_both_snapshot_shapes(monkeypatch):
    _settings(monkeypatch)
    definition = _definition()
    spec = build_execution_spec(definition, cite_sources=False)
    assert spec["effective_params"]["cite_sources"] is False
    assert resolve_extract_spec({"execution_spec": spec})["cite_sources"] is False
    envelope = published_parse_profile_spec("r1", spec)
    assert envelope["cite_sources"] is False
    job = {"execution_spec": envelope, "configuration_revision_id": "r1"}
    revision = {"id": "r1", "definition": definition}
    assert resolve_extract_spec(job, revision=revision)["cite_sources"] is False


@pytest.mark.parametrize("shape", ["snapshot", "envelope"])
def test_invalid_frozen_cite_sources_fails_the_job(monkeypatch, shape):
    _settings(monkeypatch)
    definition = _definition()
    if shape == "snapshot":
        spec = build_execution_spec(definition)
        spec["effective_params"]["cite_sources"] = "no"
        job, revision = {"execution_spec": spec}, None
    else:
        envelope = published_parse_profile_spec("r1", build_execution_spec(definition))
        envelope["cite_sources"] = "no"
        job = {"execution_spec": envelope, "configuration_revision_id": "r1"}
        revision = {"id": "r1", "definition": definition}
    with pytest.raises(ExtractFailure) as caught:
        resolve_extract_spec(job, revision=revision)
    assert caught.value.reason == "cite_sources_invalid"


def test_template_definition_cite_sources_is_ignored(monkeypatch):
    _settings(monkeypatch)
    definition = {**_definition(), "cite_sources": False}
    spec = build_execution_spec(definition)
    assert "cite_sources" not in spec["effective_params"]
    envelope = published_parse_profile_spec("r1", spec)
    assert "cite_sources" not in envelope
    job = {"execution_spec": envelope, "configuration_revision_id": "r1"}
    assert "cite_sources" not in resolve_extract_spec(job, revision={"id": "r1", "definition": definition})
    assert "cite_sources" not in resolve_extract_spec({"execution_spec": None}, revision={"definition": definition})
