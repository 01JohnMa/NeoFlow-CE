"""Engine size checks cover the complete metadata submitted by the handler."""

from copy import deepcopy
import json

import pytest

from services import extract_service
from tests.services.test_extract_service import (
    _committed_ok,
    _job,
    _parse_data,
    _parse_row,
    _patch_env,
    _task_result,
)


def _runtime_bytes(engine):
    """Engine bytes without the separately limited evidence payload."""
    return len(json.dumps(
        {key: value for key, value in engine.items() if key != "evidence_by_path"},
        ensure_ascii=False,
    ).encode("utf-8"))


@pytest.mark.asyncio
async def test_handler_rejects_oversized_required_source_metadata(monkeypatch):
    parse_data = _parse_data(pages=1600)
    original_parse_data = deepcopy(parse_data)
    job = _job()
    original_job = deepcopy(job)
    _patch_env(
        monkeypatch,
        parse_row=_parse_row(parse_data),
        llm_responses=[_task_result({"report_no": "WT-1"})],
    )
    monkeypatch.setattr(extract_service.settings, "LLM_CONTEXT_WINDOW_TOKENS", 128000)

    result = await extract_service.handle_extract_job(job)

    success_calls = [
        call for call in extract_service.commit_extract_job.await_args_list
        if call.args[3] == "ok"
    ]
    success_sizes = [
        len(json.dumps(call.kwargs["engine"], ensure_ascii=False).encode("utf-8"))
        for call in success_calls
    ]
    assert success_calls == [], f"Unexpected successful engine sizes: {success_sizes}"
    assert result is None
    commit = extract_service.commit_extract_job.await_args
    assert commit.args[3] == "failed"
    assert commit.kwargs["error"] == "engine_metadata_too_large"
    extract_service.invoke_llm.assert_awaited_once()
    assert extract_service.consume_extract_request.await_count == 2
    assert parse_data == original_parse_data
    assert job == original_job


@pytest.mark.asyncio
async def test_handler_preserves_quality_input_and_existing_request_count(monkeypatch):
    parse_data = _parse_data(pages=3)
    original_parse_data = deepcopy(parse_data)
    _patch_env(
        monkeypatch,
        parse_row=_parse_row(parse_data),
        llm_responses=[_task_result({"report_no": "WT-1"})],
    )

    result = await extract_service.handle_extract_job(_job())

    payload, engine = _committed_ok()
    assert result == payload == {"report_no": "WT-1"}
    assert engine["quality_input"] == {
        "content_sha256": extract_service.fingerprint({
            "pages": parse_data["pages"],
            "markdown": extract_service.render_document_source(parse_data["pages"]),
        }),
        "selected_pages": [1, 2, 3],
    }
    assert _runtime_bytes(engine) <= extract_service.ENGINE_MAX_BYTES
    assert engine["usage"]["requests"] == 2
    assert len(engine["usage"]["calls"]) == 1
    extract_service.invoke_llm.assert_awaited_once()
    assert extract_service.consume_extract_request.await_count == 2
    assert parse_data == original_parse_data


def test_builder_includes_quality_input_in_utf8_limit_without_mutating_inputs():
    spec = extract_service.resolve_extract_spec(_job())
    calls = [{
        "unit": "doc", "input_tokens": 10, "output_tokens": 5,
        "request_id": "x" * 500, "prompt_sha256": "a" * 64,
    } for _ in range(20)]
    evidence = {"/report_no": {"state": "supported", "reason": None, "context": [],
                               "supports": [{"block_id": f"p{i}-b1", "page_no": i, "start": 0, "end": 4}
                                            for i in range(1, 21)]}}
    routing = {"selected_pages": [1]}
    quality_input = {"content_sha256": "b" * 64, "selected_pages": list(range(1, 1501))}
    original_inputs = deepcopy((spec, calls, evidence, routing, quality_input))

    without_quality = extract_service.build_engine(
        spec, calls, 1, requests=20, routing=routing, evidence=evidence,
    )
    assert len(without_quality["usage"]["calls"]) == 20

    engine = extract_service.build_engine(
        spec, calls, 1, requests=20, routing=routing, evidence=evidence,
        quality_input=quality_input,
    )

    assert _runtime_bytes(engine) <= extract_service.ENGINE_MAX_BYTES
    assert engine["quality_input"] == quality_input
    assert engine["routing"] == routing
    assert "execution_profile" not in engine
    assert len(engine["usage"]["calls"]) < len(calls)
    assert "evidence_dropped" not in engine
    assert engine["evidence_by_path"] == without_quality["evidence_by_path"]
    assert (spec, calls, evidence, routing, quality_input) == original_inputs


def test_three_thousand_evidence_entries_fit_the_evidence_limit():
    spec = {"target": "per_doc", "data_schema": {"type": "object", "properties": {"report_no": {"type": "string"}}},
            "schema_source": "execution_spec", "context_policy": "task-context-v2"}
    calls = [{"unit": "doc", "input_tokens": 10, "output_tokens": 5, "prompt_sha256": "a" * 64}]
    evidence = {
        f"/field_{index}": {
            "state": "supported", "reason": None, "context": [],
            "supports": [{"page_no": 1, "block_id": f"p1-b{index}", "start": 0, "end": 4}],
        }
        for index in range(3000)
    }

    engine = extract_service.build_engine(spec, calls, 1, requests=1, evidence=evidence)

    assert extract_service.EVIDENCE_MAX_BYTES == 1_048_576
    assert len(json.dumps(engine, ensure_ascii=False).encode("utf-8")) > extract_service.ENGINE_MAX_BYTES
    assert "evidence_dropped" not in engine
    assert len(engine["evidence_by_path"]) == 3000
    assert len(json.dumps(engine["evidence_by_path"], ensure_ascii=False).encode("utf-8")) <= extract_service.EVIDENCE_MAX_BYTES
    assert engine["usage"]["calls"] == calls


def test_evidence_over_its_own_limit_is_dropped_alone(monkeypatch):
    monkeypatch.setattr(extract_service, "EVIDENCE_MAX_BYTES", 64)
    spec = {"target": "per_doc", "data_schema": {"type": "object", "properties": {"report_no": {"type": "string"}}},
            "schema_source": "execution_spec", "context_policy": "task-context-v2"}
    calls = [{"unit": "doc", "input_tokens": 10, "output_tokens": 5, "prompt_sha256": "a" * 64}]
    routing = {"selected_pages": [1, 2]}
    evidence = {"/report_no": {"state": "supported", "reason": None, "context": [],
                               "supports": [{"page_no": 1, "block_id": "p1-b1", "start": 0, "end": 4}]}}

    engine = extract_service.build_engine(spec, calls, 1, requests=1, routing=routing, evidence=evidence)

    assert engine["evidence_dropped"] is True
    assert "evidence_by_path" not in engine
    assert engine["evidence_by_path_format"] == "json_pointer_task_v1"
    assert engine["usage"]["calls"] == calls
    assert engine["routing"] == routing


def test_runtime_metadata_overflow_keeps_evidence():
    spec = {"target": "per_doc", "data_schema": {"type": "object", "properties": {"report_no": {"type": "string"}}},
            "schema_source": "execution_spec", "context_policy": "task-context-v2"}
    calls = [{"unit": "doc", "input_tokens": 10, "output_tokens": 5, "request_id": "x" * 1200}
             for _ in range(20)]
    evidence = {"/report_no": {"state": "supported", "reason": None, "context": [],
                               "supports": [{"page_no": 1, "block_id": "p1-b1", "start": 0, "end": 4}]}}
    quality_input = {"content_sha256": "b" * 64, "selected_pages": list(range(1, 1001))}

    engine = extract_service.build_engine(
        spec, calls, 1, requests=20, evidence=evidence, quality_input=quality_input,
    )

    assert _runtime_bytes(engine) <= extract_service.ENGINE_MAX_BYTES
    assert len(engine["usage"]["calls"]) < len(calls)
    assert "evidence_dropped" not in engine
    assert engine["evidence_by_path"]["/report_no"]["state"] == "supported"
    assert engine["quality_input"] == quality_input
