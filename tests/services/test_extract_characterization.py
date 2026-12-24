"""固定 0.2.11 的调用与输出。

预期不会随实现自动刷新。只有接受一次行为变化时才显式运行
``UPDATE_CHARACTERIZATION=1 pytest tests/services/test_extract_characterization.py``，
把当前输出写回 fixture，并同时提升 prompt_version / Profile 版本或补 ADR
（docs/proposals/2026-12-15-next-phase-characterization.md）。
"""

import json
import os
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from services import extract_service as ex
from services.extract_provenance import fingerprint
from tests.services.test_extract_agent_tools import _small_window, _tool_result, _two_page_source
from tests.services.test_extract_service import _committed_ok, _job, _parse_row, _patch_env, _task_result
from tests.services.test_long_lists import LIST_SCHEMA, FakeModel, _list_document, _response
from tests.services.test_task_extraction_execution import _draft, _full_window, _owner_source, _proof

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "extract-characterization-v1.json"
CASES = ("normal", "agentic", "plus", "list", "list_fallback", "reread", "per_page", "quota")


async def replay(monkeypatch, case):
    _full_window(monkeypatch)
    monkeypatch.setattr(ex.settings, "EXTRACT_AGENT_TOOLS", True)
    monkeypatch.setattr(ex.settings, "EXTRACT_THINKING_BUDGET_TOKENS", 0)
    monkeypatch.setattr(ex.settings, "EXTRACT_OUTPUT_RESERVE_TOKENS", 65536)
    monkeypatch.setattr(ex.settings, "EXTRACT_MIN_SOURCE_BUDGET_TOKENS", 0)
    job = _job()
    source = _owner_source()
    schema = {"type": "object", "properties": {"owner": {"type": "string"}}, "additionalProperties": False}
    params = job["execution_spec"]["effective_params"]
    params.update(data_schema=schema, thinking="disabled", extraction_strategy="full_document")
    answers = [_task_result({"owner": "Alice"})]
    fake = None
    if case in ("agentic", "plus"):
        _small_window(monkeypatch)
        monkeypatch.setattr(ex.settings, "EXTRACT_OUTPUT_RESERVE_TOKENS", 512)
        source = _two_page_source()
        strategy = "source_page_routed" if case == "agentic" else "agentic_source_page_routed"
        schema["properties"]["later"] = {"type": "string"}
        params.update(extraction_strategy=strategy, thinking="enabled")
        answers = [
            _tool_result("grep", "grep", '{"pattern":"Beta"}', reasoning_content="look up"),
            _tool_result("read", "read", '{"blocks":["p2-b1"]}', reasoning_content="read"),
            _draft({"owner": "Alice", "later": "Beta"},
                   {"/owner": _proof("p1-b1", "Alice"), "/later": _proof("p2-b1", "Beta")}),
        ]
    elif case in ("list", "list_fallback"):
        async def invalid_part(fake, messages):
            return _response('{"rows":[["bad"]]}')

        params["data_schema"] = LIST_SCHEMA
        source = {"pages": _list_document(1, 45)}
        fake = FakeModel(probe_answer={"holdings": {"pages": [1], "one_row_per_record": True}},
                         part_handler=invalid_part if case == "list_fallback" else None)
    elif case == "reread":
        answers = [_task_result({"owner": "Alice"}, block_id="p9-b9"),
                   _response("bad cite"), _task_result({"owner": "Alice"})]
    elif case == "per_page":
        params["target"] = "per_page"
        source["pages"].append({"page_no": 2, "blocks": []})
    _patch_env(monkeypatch, parse_row=_parse_row(source), llm_responses=answers)
    if fake:
        monkeypatch.setattr(ex, "invoke_llm", fake)
    if case == "quota":
        monkeypatch.setattr(ex, "consume_extract_request", AsyncMock(return_value={
            "allowed": False, "reason": "requests_exhausted"}))
    await ex.handle_extract_job(job)
    commit = ex.commit_extract_job.await_args
    if case == "quota":
        assert commit.args[3] == "failed" and not ex.invoke_llm.await_count
        return {"error": commit.kwargs["error"], "requests": ex.consume_extract_request.await_count}
    payload, engine = _committed_ok()
    evidence = engine["evidence_by_path"]
    routing = engine["routing"]
    context = routing["context"]
    if case in ("list", "list_fallback"):
        assert len(payload["holdings"]) == 45
        assert context["long_lists"]["status"] == ("failed" if case == "list_fallback" else "completed")
    if case == "reread":
        assert context["reread"]["rounds"] == 1
    if case in ("agentic", "plus"):
        assert context["agent"]["tool_turns"] == 2 and payload["later"] == "Beta"
    seen = fake.seen if fake else [(c.args[0], c.kwargs) for c in ex.invoke_llm.await_args_list]
    return {
        "result_sha256": fingerprint(payload), "evidence_sha256": fingerprint(evidence),
        "model_calls": [{"messages": fingerprint(messages), "tools": fingerprint(opts["tools"]) if opts.get("tools") else None,
                         "json_mode": opts.get("json_mode"), "thinking": opts.get("thinking"),
                         "max_output_tokens": opts.get("max_output_tokens")} for messages, opts in seen],
        "requests": ex.consume_extract_request.await_count,
        "units": [call["unit"] for call in engine["usage"]["calls"]],
        "profile": engine["strategy_profile"]["sha256"], "prompt_version": engine["prompt_version"],
        "mode": routing["mode"], "coverage": context["coverage"], "selected_pages": routing["selected_pages"],
        "source_sha256": context.get("actual_source_sha256"), "rereads": context["reread"]["rounds"],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("case", CASES)
async def test_extract_characterization_v1(monkeypatch, case):
    expected = json.loads(FIXTURE.read_text(encoding="utf-8"))
    actual = await replay(monkeypatch, case)
    if os.environ.get("UPDATE_CHARACTERIZATION") == "1":
        expected[case] = actual
        FIXTURE.write_text(json.dumps(expected, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        pytest.skip("UPDATE_CHARACTERIZATION=1：已把当前输出写回 fixture，本次不比较")
    assert set(expected) == set(CASES)
    assert actual == expected[case]
