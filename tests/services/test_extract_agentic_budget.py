"""ADR-0045 Agentic（source_page_routed）：整本原文的共享工具循环，只按预算设限。"""

import pytest

from services import extract_service
from services.extraction import agentic_budget as agentic_budget_module
from services.extraction.agentic_budget import (
    AGENTIC_BUDGET_VERSION, AGENTIC_BUDGETS, AgenticBudget, AgenticBudgetError,
    agentic_budget_exhausted, agentic_budget_for_strategy, agentic_budget_usage,
)
from services.source_tools import AGENT_RULES_WHOLE, TOOLS
from tests.services.test_extract_agent_tools import (
    _agent_job, _agent_on, _agent_trace, _grep_rounds, _invoke_kwargs,
    _owner_answers, _trace_capture, _tool_result,
)
from tests.services.test_extract_service import _llm_result, _parse_row, _patch_env
from tests.services.test_task_extraction_execution import (
    _cite, _draft, _full_window, _owner_schema, _owner_source, _proof, _task_job,
)


def _agentic_budget_on(monkeypatch):
    monkeypatch.setattr(extract_service.settings, "EXTRACT_AGENTIC_BUDGET_ENABLED", True)


def _only_owner_schema():
    return {"type": "object", "properties": {"owner": {"type": "string"}},
            "required": ["owner"], "additionalProperties": False}


def _agentic_definition(strategy):
    return {"target": "per_doc", "data_schema": _only_owner_schema(),
            "extraction_strategy": strategy}


def test_agentic_budget_is_the_default_and_is_the_only_enabled_budget():
    assert extract_service.settings.EXTRACT_AGENTIC_BUDGET_ENABLED is True
    assert extract_service.settings.EXTRACT_AGENTIC_THINKING == "disabled"
    assert AGENTIC_BUDGET_VERSION == "agentic-budget-v1"
    assert AGENTIC_BUDGETS == {
        "source_page_routed": AgenticBudget("source_page_routed", 3, 8, 200_000),
    }
    assert agentic_budget_for_strategy("source_page_routed") == AGENTIC_BUDGETS["source_page_routed"]
    for strategy in ("full_document", "agentic_source_page_routed", "other", ["x"], None):
        assert agentic_budget_for_strategy(strategy) is None


def test_agentic_budget_thinking_override_only_changes_the_agentic_snapshot(monkeypatch):
    monkeypatch.setattr(extract_service.settings, "EXTRACT_THINKING", "auto")
    monkeypatch.setattr(extract_service.settings, "EXTRACT_AGENTIC_THINKING", "disabled")
    monkeypatch.setattr(extract_service.settings, "EXTRACT_AGENTIC_BUDGET_ENABLED", False)
    for strategy in ("source_page_routed", "agentic_source_page_routed"):
        spec = extract_service.build_execution_spec(_agentic_definition(strategy))
        assert spec["effective_params"]["thinking"] == "enabled"

    monkeypatch.setattr(extract_service.settings, "EXTRACT_AGENTIC_BUDGET_ENABLED", True)
    spec = extract_service.build_execution_spec(_agentic_definition("source_page_routed"))
    assert spec["effective_params"]["thinking"] == "disabled"
    assert extract_service.resolve_extract_spec({"execution_spec": spec})["thinking"] == "disabled"
    # A catalog adds a tool; it does not change what the mode freezes.
    with_catalog = extract_service.build_execution_spec(
        _agentic_definition("source_page_routed"), catalog=[{"name": "x"}])
    assert with_catalog["effective_params"]["thinking"] == "disabled"
    # Agentic is the only strategy whose thinking snapshot is overridden.
    agentic = extract_service.build_execution_spec(_agentic_definition("agentic_source_page_routed"))
    assert agentic["effective_params"]["thinking"] == "enabled"
    full = extract_service.build_execution_spec(_agentic_definition("full_document"))
    assert full["effective_params"]["thinking"] == "auto"

    monkeypatch.setattr(extract_service.settings, "EXTRACT_AGENTIC_THINKING", "")
    spec = extract_service.build_execution_spec(_agentic_definition("source_page_routed"))
    assert spec["effective_params"]["thinking"] == "enabled"


def test_agentic_budget_thinking_override_must_be_a_known_level(monkeypatch):
    monkeypatch.setattr(extract_service.settings, "EXTRACT_AGENTIC_BUDGET_ENABLED", True)
    monkeypatch.setattr(extract_service.settings, "EXTRACT_AGENTIC_THINKING", "extreme")
    with pytest.raises(extract_service.ExtractFailure) as caught:
        extract_service.build_execution_spec(_agentic_definition("source_page_routed"))
    assert caught.value.reason == "thinking_invalid"


@pytest.mark.asyncio
async def test_agentic_budget_without_thinking_still_gets_the_whole_source_tool_loop(monkeypatch):
    _full_window(monkeypatch)
    _agent_on(monkeypatch)
    _agentic_budget_on(monkeypatch)
    job = _agent_job(_only_owner_schema())
    job["execution_spec"] = extract_service.build_execution_spec(_agentic_definition("source_page_routed"))
    _patch_env(monkeypatch, parse_row=_parse_row(_owner_source()), llm_responses=_owner_answers())
    await extract_service.handle_extract_job(job)
    payload = extract_service.commit_extract_job.await_args.kwargs["extract_data"]
    engine = extract_service.commit_extract_job.await_args.kwargs["engine"]

    assert payload == {"owner": "Alice"}
    kwargs = _invoke_kwargs(0)
    assert kwargs["tools"] == TOOLS
    assert kwargs["thinking"] == "disabled" and kwargs["reasoning_effort"] is None
    assert "thinking_budget" not in kwargs
    assert kwargs["max_output_tokens"] == extract_service.settings.EXTRACT_OUTPUT_RESERVE_TOKENS
    assert _agent_trace(engine)["status"] == "answered"
    assert engine["routing"]["context"]["agentic_budget"]["strategy"] == "source_page_routed"


@pytest.mark.asyncio
async def test_empty_thinking_override_falls_back_to_agentic_thinking(monkeypatch):
    _full_window(monkeypatch)
    _agent_on(monkeypatch)
    _agentic_budget_on(monkeypatch)
    monkeypatch.setattr(extract_service.settings, "EXTRACT_AGENTIC_THINKING", "")
    job = _agent_job(_only_owner_schema())
    job["execution_spec"] = extract_service.build_execution_spec(_agentic_definition("source_page_routed"))
    _patch_env(monkeypatch, parse_row=_parse_row(_owner_source()), llm_responses=_owner_answers())
    await extract_service.handle_extract_job(job)

    assert _invoke_kwargs(0)["thinking"] == "enabled"


def test_agentic_budget_rejects_malformed_budgets():
    with pytest.raises(AgenticBudgetError):
        AgenticBudget("source_page_routed", -1, 2, 10)
    with pytest.raises(AgenticBudgetError):
        AgenticBudget("source_page_routed", 0, True, 10)


def test_agentic_budget_usage_records_both_exhausted_dimensions():
    budget = AgenticBudget("source_page_routed", 1, 2, 20)
    calls = [{"input_tokens": 10, "output_tokens": 5},
             {"input_tokens": 4, "output_tokens": 1}]
    assert agentic_budget_exhausted(budget, calls) is True
    assert agentic_budget_usage(budget, calls) == {
        "version": AGENTIC_BUDGET_VERSION, "strategy": "source_page_routed",
        "limits": {"tool_turns": 1, "max_calls": 2, "max_tokens": 20},
        "used": {"calls": 2, "input_tokens": 14, "output_tokens": 6, "total_tokens": 20},
        "exhausted": True, "exhausted_by": ["calls", "tokens"],
    }
    assert agentic_budget_exhausted(budget, [{"input_tokens": 10, "output_tokens": 5}]) is False


@pytest.mark.asyncio
async def test_agentic_budget_flag_off_keeps_whole_agent_without_tools(monkeypatch):
    _full_window(monkeypatch)
    _agent_on(monkeypatch)
    _patch_env(monkeypatch, parse_row=_parse_row(_owner_source()), llm_responses=_owner_answers())
    await extract_service.handle_extract_job(_agent_job(_owner_schema("string")))
    payload = extract_service.commit_extract_job.await_args.kwargs["extract_data"]
    engine = extract_service.commit_extract_job.await_args.kwargs["engine"]

    assert payload == {"owner": "Alice"}
    assert extract_service.invoke_llm.await_count == 1
    assert "tools" not in _invoke_kwargs(0)
    context = engine["routing"]["context"]
    assert "agent" not in context and "agentic_budget" not in context


@pytest.mark.asyncio
async def test_agentic_budget_keeps_tools_for_a_whole_document(monkeypatch):
    _full_window(monkeypatch)
    _agent_on(monkeypatch)
    _agentic_budget_on(monkeypatch)
    _patch_env(monkeypatch, parse_row=_parse_row(_owner_source()), llm_responses=_owner_answers())
    await extract_service.handle_extract_job(_agent_job(_only_owner_schema()))
    payload = extract_service.commit_extract_job.await_args.kwargs["extract_data"]
    engine = extract_service.commit_extract_job.await_args.kwargs["engine"]

    assert payload == {"owner": "Alice"}
    assert extract_service.invoke_llm.await_count == 1
    kwargs = _invoke_kwargs(0)
    assert kwargs["tools"] == TOOLS and kwargs["json_mode"] is False
    prompt = extract_service.invoke_llm.await_args_list[0].args[0][1]["content"]
    assert AGENT_RULES_WHOLE.format(total_pages=1) in prompt
    assert "原文太长" not in prompt
    context = engine["routing"]["context"]
    assert context["coverage"] == "full"
    assert _agent_trace(engine)["status"] == "answered"
    assert context["agentic_budget"]["strategy"] == "source_page_routed"
    assert context["agentic_budget"]["limits"] == {
        "tool_turns": 3, "max_calls": 8, "max_tokens": 200_000}
    assert context["agentic_budget"]["used"]["calls"] == 1
    assert context["agentic_budget"]["exhausted"] is False


@pytest.mark.asyncio
async def test_agentic_budget_caps_tool_turns_at_three(monkeypatch):
    from tests.services.test_extract_agent_tools import _small_window

    _small_window(monkeypatch)
    _agent_on(monkeypatch)
    _agentic_budget_on(monkeypatch)
    responses = [*_grep_rounds(3), *_owner_answers()]
    _patch_env(monkeypatch, parse_row=_parse_row(_owner_source()), llm_responses=responses)
    await extract_service.handle_extract_job(_agent_job(_owner_schema("string")))
    payload = extract_service.commit_extract_job.await_args.kwargs["extract_data"]
    engine = extract_service.commit_extract_job.await_args.kwargs["engine"]

    assert payload == {"owner": "Alice"}
    assert extract_service.invoke_llm.await_count == 4
    agent = _agent_trace(engine)
    assert agent["status"] == "turn_limit"
    assert agent["tool_turns"] == 3
    assert agent["tools"] == {"grep": 3}
    assert agent["fallback"] is None
    assert engine["routing"]["context"]["agentic_budget"]["limits"]["tool_turns"] == 3


@pytest.mark.asyncio
async def test_agentic_budget_stops_tool_execution_and_forces_a_no_tools_answer(monkeypatch):
    _full_window(monkeypatch)
    _agent_on(monkeypatch)
    _agentic_budget_on(monkeypatch)
    create_result = _trace_capture(monkeypatch)
    monkeypatch.setitem(agentic_budget_module.AGENTIC_BUDGETS, "source_page_routed",
                        AgenticBudget("source_page_routed", 3, 1, 200_000))
    _patch_env(monkeypatch, parse_row=_parse_row(_owner_source()), llm_responses=[
        _tool_result("call-grep", "grep", '{"pattern": "Beta"}'),
        *_owner_answers(),
    ])
    await extract_service.handle_extract_job(_agent_job(_only_owner_schema()))
    payload = extract_service.commit_extract_job.await_args.kwargs["extract_data"]
    engine = extract_service.commit_extract_job.await_args.kwargs["engine"]

    assert payload == {"owner": "Alice"}
    assert extract_service.invoke_llm.await_count == 2
    assert _invoke_kwargs(0)["tools"] == TOOLS
    assert "tools" not in _invoke_kwargs(1) and _invoke_kwargs(1)["json_mode"] is True
    second_messages = extract_service.invoke_llm.await_args_list[1].args[0]
    assert not any(message.get("role") == "tool" for message in second_messages)
    agent = _agent_trace(engine)
    assert agent["status"] == "cost_budget"
    assert agent["fallback"] == "cost_budget"
    assert agent["tool_turns"] == 0 and agent["tools"] == {}
    context = engine["routing"]["context"]
    assert context["cite"]["status"] == "skipped_no_values"
    assert context["agentic_budget"]["exhausted"] is True
    assert context["agentic_budget"]["exhausted_by"] == ["calls"]
    assert context["agentic_budget"]["used"]["calls"] == 2
    trace = create_result.await_args.args[0]["data"]
    assert trace["call_count"] == 2
    assert trace["calls"][0]["outcome"] == "cost_budget"
    assert trace["calls"][0]["with_tools"] is True and trace["calls"][1]["with_tools"] is False


@pytest.mark.asyncio
async def test_agentic_budget_exhausted_by_tokens_still_cites_and_keeps_the_value(monkeypatch):
    _full_window(monkeypatch)
    _agent_on(monkeypatch)
    _agentic_budget_on(monkeypatch)
    monkeypatch.setitem(agentic_budget_module.AGENTIC_BUDGETS, "source_page_routed",
                        AgenticBudget("source_page_routed", 3, 8, 10))
    source = {"pages": [{"page_no": 1, "blocks": [
        {"id": "p1-b1", "type": "text", "text": "项目名称：示例研究。", "reading_order": 1},
        {"id": "p1-b2", "type": "text", "text": "研究设计概述：采用随机对照。", "reading_order": 2},
    ]}]}
    schema = {"type": "object", "properties": {
        "name": {"type": "string"},
        "summary": {"type": "string", "description": "研究设计概述"},
    }, "required": ["name"], "additionalProperties": False}
    _patch_env(monkeypatch, parse_row=_parse_row(source), llm_responses=[
        _draft({"name": "示例研究", "summary": "随机对照研究"},
               {"/name": _proof("p1-b1", "示例研究")}),
        _cite([{"id": 1, "blocks": ["p1-b2"]}]),
    ])
    await extract_service.handle_extract_job(_agent_job(schema))
    payload = extract_service.commit_extract_job.await_args.kwargs["extract_data"]
    engine = extract_service.commit_extract_job.await_args.kwargs["engine"]

    context = engine["routing"]["context"]
    assert context["cite"]["status"] == "completed"
    assert context["agentic_budget"]["exhausted_by"] == ["tokens"]
    assert payload == {"name": "示例研究", "summary": "随机对照研究"}
    assert [call["unit"] for call in engine["usage"]["calls"]] == ["doc", "evidence-cite"]


@pytest.mark.asyncio
async def test_agentic_budget_exhausted_by_tokens_still_rereads(monkeypatch):
    _full_window(monkeypatch)
    _agent_on(monkeypatch)
    _agentic_budget_on(monkeypatch)
    monkeypatch.setitem(agentic_budget_module.AGENTIC_BUDGETS, "source_page_routed",
                        AgenticBudget("source_page_routed", 3, 8, 10))
    source = _owner_source()
    source["pages"][0]["blocks"][0]["text"] += " unverified 未注明"
    first = {"/owner": _proof("p1-b1", "Alice"), "/unverified": _proof("p9-b9", "invented")}
    repair = {"/unverified": _proof("p9-b9", "invented")}
    _patch_env(monkeypatch, parse_row=_parse_row(source), llm_responses=[
        _draft({"owner": "Alice", "unverified": "invented"}, first),
        _llm_result("not json"),
        _draft({"unverified": "invented"}, repair),
    ])
    await extract_service.handle_extract_job(_agent_job(_owner_schema("string")))
    payload = extract_service.commit_extract_job.await_args.kwargs["extract_data"]
    engine = extract_service.commit_extract_job.await_args.kwargs["engine"]

    context = engine["routing"]["context"]
    assert context["agentic_budget"]["exhausted_by"] == ["tokens"]
    assert context["reread"]["rounds"] == 1
    assert context["reread"].get("stop_reason") != "cost_budget"
    assert payload == {"owner": "Alice"}
    assert [call["unit"] for call in engine["usage"]["calls"]] == ["doc", "evidence-cite", "task-reread"]


@pytest.mark.asyncio
async def test_agentic_budget_sends_the_full_output_reserve_when_the_window_allows(monkeypatch):
    _full_window(monkeypatch)
    _agent_on(monkeypatch)
    _agentic_budget_on(monkeypatch)
    monkeypatch.setattr(extract_service.settings, "EXTRACT_OUTPUT_RESERVE_TOKENS", 65536)
    job = _agent_job(_only_owner_schema())
    job["execution_spec"] = extract_service.build_execution_spec(_agentic_definition("source_page_routed"))
    _patch_env(monkeypatch, parse_row=_parse_row(_owner_source()), llm_responses=_owner_answers())
    await extract_service.handle_extract_job(job)

    kwargs = _invoke_kwargs(0)
    assert kwargs["thinking"] == "disabled"
    assert kwargs["max_output_tokens"] == extract_service.settings.EXTRACT_OUTPUT_RESERVE_TOKENS


@pytest.mark.asyncio
async def test_agentic_budget_sends_the_window_remaining_when_it_is_smaller(monkeypatch):
    _full_window(monkeypatch)
    _agent_on(monkeypatch)
    _agentic_budget_on(monkeypatch)
    monkeypatch.setattr(extract_service.settings, "LLM_CONTEXT_WINDOW_TOKENS", 40000)
    monkeypatch.setattr(extract_service.settings, "EXTRACT_OUTPUT_RESERVE_TOKENS", 65536)
    job = _agent_job(_only_owner_schema())
    job["execution_spec"] = extract_service.build_execution_spec(_agentic_definition("source_page_routed"))
    _patch_env(monkeypatch, parse_row=_parse_row(_owner_source()), llm_responses=_owner_answers())
    await extract_service.handle_extract_job(job)

    messages = extract_service.invoke_llm.await_args.args[0]
    remaining = extract_service.remaining_context_tokens(
        extract_service._agent_prompt_text(messages),
        context_window=extract_service.settings.LLM_CONTEXT_WINDOW_TOKENS,
        max_output_tokens=0,
    )
    sent = _invoke_kwargs(0)["max_output_tokens"]
    assert sent == remaining
    assert sent >= extract_service.settings.LLM_MAX_OUTPUT_TOKENS
    assert sent < extract_service.settings.EXTRACT_OUTPUT_RESERVE_TOKENS


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy, cap", [
    ("full_document", 8000),
    ("agentic_source_page_routed", 65536),
])
async def test_output_cap_without_agentic_budget_is_unchanged(monkeypatch, strategy, cap):
    _full_window(monkeypatch)
    _agent_on(monkeypatch)
    _agentic_budget_on(monkeypatch)
    monkeypatch.setattr(extract_service.settings, "EXTRACT_OUTPUT_RESERVE_TOKENS", 65536)
    job = _agent_job(_only_owner_schema())
    job["execution_spec"] = extract_service.build_execution_spec(_agentic_definition(strategy))
    _patch_env(monkeypatch, parse_row=_parse_row(_owner_source()), llm_responses=_owner_answers())
    await extract_service.handle_extract_job(job)

    assert _invoke_kwargs(0)["max_output_tokens"] == cap


@pytest.mark.asyncio
async def test_per_page_pages_stay_outside_the_agentic_budget(monkeypatch):
    _full_window(monkeypatch)
    _agent_on(monkeypatch)
    _agentic_budget_on(monkeypatch)
    pages = [
        {"page_no": 1, "blocks": [
            {"id": "p1-b1", "type": "text", "text": "owner Alice", "reading_order": 1}]},
        {"page_no": 2, "blocks": [
            {"id": "p2-b1", "type": "text", "text": "owner Carol", "reading_order": 1}]},
    ]
    job = _task_job(_only_owner_schema())
    job["execution_spec"]["effective_params"]["target"] = "per_page"
    _patch_env(monkeypatch, parse_row=_parse_row({"pages": pages}), llm_responses=[
        _draft({"owner": "Alice"}, {"/owner": _proof("p1-b1", "owner Alice")}),
        _draft({"owner": "Carol"}, {"/owner": _proof("p2-b1", "owner Carol")}),
    ])
    await extract_service.handle_extract_job(job)
    data = extract_service.commit_extract_job.await_args.kwargs["extract_data"]
    engine = extract_service.commit_extract_job.await_args.kwargs["engine"]

    assert data == [{"owner": "Alice"}, {"owner": "Carol"}]
    assert extract_service.invoke_llm.await_count == 2
    for call in extract_service.invoke_llm.await_args_list:
        assert "tools" not in call.kwargs
        assert call.kwargs["json_mode"] is True
    assert "agentic_budget" not in engine["routing"]["context"]


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", ["full_document", "agentic_source_page_routed"])
async def test_agentic_budget_does_not_apply_to_other_strategies(monkeypatch, strategy):
    _full_window(monkeypatch)
    _agent_on(monkeypatch)
    _agentic_budget_on(monkeypatch)
    job = _agent_job(_only_owner_schema())
    job["execution_spec"] = extract_service.build_execution_spec(_agentic_definition(strategy))
    _patch_env(monkeypatch, parse_row=_parse_row(_owner_source()), llm_responses=_owner_answers())
    await extract_service.handle_extract_job(job)
    engine = extract_service.commit_extract_job.await_args.kwargs["engine"]

    context = engine["routing"]["context"]
    assert "agentic_budget" not in context
    assert "tools" not in _invoke_kwargs(0)
    if strategy == "agentic_source_page_routed":
        assert _invoke_kwargs(0)["thinking"] == "enabled"
