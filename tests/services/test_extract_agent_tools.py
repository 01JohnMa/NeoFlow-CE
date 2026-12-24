"""第一遍工具循环测试：档位与开关、Normal 不带工具、整份不带工具、选页首轮、轮数上限/上下文已满/整轮重复后的对话内作答收尾、收尾带读块与片段块及放不下退回、对话内回答 JSON 前后带说明文字、修复接着原请求发、思考回传（端到端假 LLM/RPC）。"""

import json

import httpx
import pytest
from unittest.mock import AsyncMock

from services import context_queries, extract_service, extract_trace
from services.llm_invoke import LLMResult
from services.source_tools import (
    AGENT_ANSWER_NOW,
    AGENT_READ_SOURCE,
    AGENT_RULES_SELECTED,
    SOURCE_TOOLS_VERSION,
    TOOLS,
)
from tests.services.test_extract_service import (
    DOCUMENT_ID,
    JOB_ID,
    TENANT_ID,
    _committed_ok,
    _llm_result,
    _parse_row,
    _patch_env,
)
from tests.services.test_task_extraction_execution import (
    _draft,
    _full_window,
    _owner_schema,
    _owner_source,
    _proof,
    _task_job,
)


def _tool_call(call_id, name, arguments):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": arguments}}


def _tool_result(call_id, name, arguments, *, reasoning_content=None):
    return LLMResult(
        content="",
        finish_reason="tool_calls",
        model="fake-model",
        input_tokens=10,
        output_tokens=5,
        request_id="req-1",
        tool_calls=[_tool_call(call_id, name, arguments)],
        reasoning_content=reasoning_content,
    )


def _reasoning_result(content, reasoning_content):
    result = _llm_result(content)
    result.reasoning_content = reasoning_content
    return result


def _agent_on(monkeypatch):
    monkeypatch.setattr(extract_service.settings, "EXTRACT_AGENT_TOOLS", True)
    # These tests pin the pre-ADR-0045 Agentic loop (6 tool turns, whole source
    # without tools). ADR-0045 Agentic budget tests enable the budget explicitly.
    monkeypatch.setattr(extract_service.settings, "EXTRACT_AGENTIC_BUDGET_ENABLED", False)


def _agent_job(schema):
    """Agentic 档的 job：工具只给 source_page_routed / agentic_source_page_routed，Normal 不带工具。"""
    job = _task_job(schema)
    job["execution_spec"]["effective_params"]["extraction_strategy"] = "source_page_routed"
    return job


def _invoke_kwargs(index):
    return extract_service.invoke_llm.await_args_list[index].kwargs


def _agent_trace(engine):
    return engine["routing"]["context"]["agent"]


def _trace_capture(monkeypatch):
    """Capture the canonical extract_trace row instead of touching Supabase."""
    monkeypatch.setattr(extract_service.settings, "EXTRACT_TRACE_ENABLED", True)
    monkeypatch.setattr(extract_trace.result_service, "list_results", AsyncMock(return_value=[]))
    create_result = AsyncMock(return_value={"id": "trace-1"})
    monkeypatch.setattr(extract_trace.result_service, "create_result", create_result)
    return create_result


# 小窗口把第 2 页挤出首轮原文；页 2 带一个可读的值块和一个大填充块。
def _two_page_source(marker="", *, gamma=False):
    source = _owner_source()
    blocks = [
        {"id": "p2-b1", "type": "paragraph_title",
         "text": f"The value is Beta{marker}", "reading_order": 1},
        {"id": "p2-b2", "type": "text", "text": "z" * 150000, "reading_order": 2},
    ]
    if gamma:
        blocks.append({"id": "p2-b3", "type": "text", "text": "Gamma total 99", "reading_order": 3})
    source["pages"].append({"page_no": 2, "blocks": blocks})
    return source


def _small_window(monkeypatch):
    _full_window(monkeypatch)
    monkeypatch.setattr(extract_service.settings, "LLM_CONTEXT_WINDOW_TOKENS", 30000)
    monkeypatch.setattr(extract_service.settings, "LLM_MAX_OUTPUT_TOKENS", 256)
    planner = AsyncMock(return_value=({}, {"status": "completed", "input_tokens": 0, "output_tokens": 0}))
    monkeypatch.setattr(context_queries, "plan_context_queries", planner)
    return planner


def _owner_answers():
    return [_draft({"owner": "Alice"}, {"/owner": _proof("p1-b1", "Alice")})]


def _grep_rounds(count):
    return [_tool_result(f"call-g{index}", "grep", json.dumps({"pattern": f"zzz-{index}"}))
            for index in range(count)]


@pytest.mark.asyncio
async def test_switch_off_keeps_plain_first_pass(monkeypatch):
    _full_window(monkeypatch)
    monkeypatch.setattr(extract_service.settings, "EXTRACT_AGENT_TOOLS", False)
    _patch_env(monkeypatch, parse_row=_parse_row(_owner_source()), llm_responses=_owner_answers())
    await extract_service.handle_extract_job(_agent_job(_owner_schema("string")))
    payload, engine = _committed_ok()

    assert payload == {"owner": "Alice"}
    assert extract_service.invoke_llm.await_count == 1
    for call in extract_service.invoke_llm.await_args_list:
        assert "tools" not in call.kwargs
    assert "agent" not in engine["routing"]["context"]


@pytest.mark.asyncio
async def test_normal_strategy_runs_without_tools(monkeypatch):
    _small_window(monkeypatch)
    _agent_on(monkeypatch)
    _patch_env(monkeypatch, parse_row=_parse_row(_two_page_source()), llm_responses=_owner_answers())
    # 不设 extraction_strategy 就是 Normal（full_document）：首轮原文没给全也不带工具。
    await extract_service.handle_extract_job(_task_job(_owner_schema("string")))
    payload, engine = _committed_ok()

    assert payload == {"owner": "Alice"}
    assert extract_service.invoke_llm.await_count == 1
    for call in extract_service.invoke_llm.await_args_list:
        assert "tools" not in call.kwargs
    assert "agent" not in engine["routing"]["context"]
    assert engine["routing"]["context"]["coverage"] == "partial"


@pytest.mark.asyncio
async def test_agent_whole_document_runs_without_tools(monkeypatch):
    _full_window(monkeypatch)
    _agent_on(monkeypatch)
    _patch_env(monkeypatch, parse_row=_parse_row(_owner_source()), llm_responses=_owner_answers())
    await extract_service.handle_extract_job(_agent_job(_owner_schema("string")))
    payload, engine = _committed_ok()

    assert payload == {"owner": "Alice"}
    assert extract_service.invoke_llm.await_count == 1
    kwargs = _invoke_kwargs(0)
    assert "tools" not in kwargs
    assert kwargs["json_mode"] is True
    prompt = extract_service.invoke_llm.await_args_list[0].args[0][1]["content"]
    assert AGENT_RULES_SELECTED.split("\n")[0] not in prompt
    assert "agent" not in engine["routing"]["context"]


@pytest.mark.asyncio
async def test_agent_selected_pages_grep_then_read_then_answer(monkeypatch):
    _small_window(monkeypatch)
    _agent_on(monkeypatch)
    source = _two_page_source()
    responses = [
        _tool_result("call-grep", "grep", '{"pattern": "Beta"}'),
        _tool_result("call-read", "read", '{"blocks": ["p2-b1"]}'),
        _draft(
            {"owner": "Alice", "later": "The value is Beta"},
            {"/owner": _proof("p1-b1", "Alice"), "/later": _proof("p2-b1", "The value is Beta")},
        ),
    ]
    _patch_env(monkeypatch, parse_row=_parse_row(source), llm_responses=responses)
    schema = {"type": "object", "properties": {
        "owner": {"type": "string"}, "later": {"type": "string", "x-neoflow-verbatim": True},
    }, "required": ["owner", "later"], "additionalProperties": False}
    await extract_service.handle_extract_job(_agent_job(schema))
    payload, engine = _committed_ok()

    assert payload == {"owner": "Alice", "later": "The value is Beta"}
    assert extract_service.invoke_llm.await_count == 3
    first = _invoke_kwargs(0)
    assert first["tools"] == TOOLS
    assert first["json_mode"] is False
    assert AGENT_RULES_SELECTED.split("\n")[0] in extract_service.invoke_llm.await_args_list[0].args[0][1]["content"]
    # The page the tools read is source from the first step after the answer on, verbatim alignment included.
    assert engine["verbatim"]["coverage"] == {"later": 1.0}
    later = engine["evidence_by_path"]["/later"]
    assert later["state"] == "supported"
    assert later["supports"][0]["block_id"] == "p2-b1"
    agent = _agent_trace(engine)
    assert agent["version"] == SOURCE_TOOLS_VERSION
    assert agent["read_pages"] == "2"
    assert agent["status"] == "answered"
    assert 2 in engine["routing"]["selected_pages"]
    messages = extract_service.invoke_llm.await_args_list[2].args[0]
    assert any(message.get("role") == "tool" for message in messages)
    logical_ids = [_invoke_kwargs(index)["logical_call_id"] for index in range(3)]
    assert len(set(logical_ids)) == 3


@pytest.mark.asyncio
async def test_agent_conversation_answer_cites_snippet_block(monkeypatch):
    _small_window(monkeypatch)
    _agent_on(monkeypatch)
    responses = [
        _tool_result("call-grep", "grep", '{"pattern": "Beta"}'),
        _draft(
            {"owner": "Alice", "later": "The value is Beta"},
            {"/owner": _proof("p1-b1", "Alice"), "/later": _proof("p2-b1", "The value is Beta")},
        ),
    ]
    _patch_env(monkeypatch, parse_row=_parse_row(_two_page_source()), llm_responses=responses)
    schema = {"type": "object", "properties": {
        "owner": {"type": "string"}, "later": {"type": "string", "x-neoflow-verbatim": True},
    }, "required": ["owner", "later"], "additionalProperties": False}
    await extract_service.handle_extract_job(_agent_job(schema))
    payload, engine = _committed_ok()

    assert payload == {"owner": "Alice", "later": "The value is Beta"}
    later = engine["evidence_by_path"]["/later"]
    assert later["state"] == "supported"
    assert later["supports"][0]["block_id"] == "p2-b1"
    agent = _agent_trace(engine)
    assert agent["read_blocks"] == 0
    assert agent["shown_blocks"] == 1
    assert 2 in engine["routing"]["selected_pages"]


@pytest.mark.asyncio
async def test_agent_answer_with_text_around_json_needs_no_repair(monkeypatch):
    _small_window(monkeypatch)
    _agent_on(monkeypatch)
    answer = {
        "data": {"owner": "Alice", "later": "The value is Beta"},
        "evidence": {"/owner": _proof("p1-b1", "Alice"), "/later": _proof("p2-b1", "The value is Beta")},
    }
    responses = [
        _tool_result("call-grep", "grep", '{"pattern": "Beta"}'),
        _llm_result("已读完相关原文，结果如下：\n```json\n"
                    + json.dumps(answer, ensure_ascii=False) + "\n```\n以上字段均有出处。"),
    ]
    _patch_env(monkeypatch, parse_row=_parse_row(_two_page_source()), llm_responses=responses)
    schema = {"type": "object", "properties": {
        "owner": {"type": "string"}, "later": {"type": "string", "x-neoflow-verbatim": True},
    }, "required": ["owner", "later"], "additionalProperties": False}
    await extract_service.handle_extract_job(_agent_job(schema))
    payload, engine = _committed_ok()

    assert payload == {"owner": "Alice", "later": "The value is Beta"}
    # 回答没开 JSON 模式：说明文字要就地剥掉，不触发第二次修复请求。
    assert extract_service.invoke_llm.await_count == 2
    agent = _agent_trace(engine)
    assert agent["status"] == "answered"
    assert agent.get("repair_reason") is None
    later = engine["evidence_by_path"]["/later"]
    assert later["state"] == "supported"
    assert later["supports"][0]["block_id"] == "p2-b1"


@pytest.mark.asyncio
async def test_agent_final_request_carries_snippet_blocks(monkeypatch):
    _small_window(monkeypatch)
    _agent_on(monkeypatch)
    turns = extract_service.AGENT_MAX_TOOL_TURNS
    responses = [
        _tool_result("call-grep", "grep", '{"pattern": "Beta"}'),
        *_grep_rounds(turns - 1),
        # 对话内作答请求里模型仍调用工具：不执行，改发收尾请求。
        _tool_result("call-rejected", "grep", '{"pattern": "zzz-rejected"}'),
        _draft(
            {"owner": "Alice", "later": "The value is Beta"},
            {"/owner": _proof("p1-b1", "Alice"), "/later": _proof("p2-b1", "The value is Beta")},
        ),
    ]
    _patch_env(monkeypatch, parse_row=_parse_row(_two_page_source()), llm_responses=responses)
    schema = {"type": "object", "properties": {
        "owner": {"type": "string"}, "later": {"type": "string", "x-neoflow-verbatim": True},
    }, "required": ["owner", "later"], "additionalProperties": False}
    await extract_service.handle_extract_job(_agent_job(schema))
    payload, engine = _committed_ok()

    assert payload == {"owner": "Alice", "later": "The value is Beta"}
    assert extract_service.invoke_llm.await_count == turns + 2
    final_kwargs = _invoke_kwargs(turns + 1)
    assert "tools" not in final_kwargs
    assert final_kwargs["json_mode"] is True
    messages = extract_service.invoke_llm.await_args_list[turns + 1].args[0]
    last = messages[-1]
    assert last["role"] == "user"
    assert AGENT_READ_SOURCE in last["content"]
    # 整块原文（大小写照原文）；grep 片段是折叠后的小写。
    assert "The value is Beta" in last["content"]
    later = engine["evidence_by_path"]["/later"]
    assert later["state"] == "supported"
    agent = _agent_trace(engine)
    assert agent["final"] == "with_read"
    assert agent["fallback"] == "tool_calls"
    assert agent["shown_blocks"] == 1


@pytest.mark.asyncio
async def test_agent_final_request_drops_snippets_before_read_blocks(monkeypatch):
    _small_window(monkeypatch)
    _agent_on(monkeypatch)
    real_fits = extract_service.fits_context

    def fits(text, *, context_window, max_output_tokens, margin_ratio=0.1):
        if AGENT_READ_SOURCE in text and "Gamma total 99" in text:
            return False
        return real_fits(
            text, context_window=context_window, max_output_tokens=max_output_tokens,
            margin_ratio=margin_ratio)

    monkeypatch.setattr(extract_service, "fits_context", fits)
    turns = extract_service.AGENT_MAX_TOOL_TURNS
    responses = [
        _tool_result("call-read", "read", '{"blocks": ["p2-b1"], "neighbors": 0}'),
        _tool_result("call-grep", "grep", '{"pattern": "Gamma"}'),
        *_grep_rounds(turns - 2),
        _tool_result("call-rejected", "grep", '{"pattern": "zzz-rejected"}'),
        _draft(
            {"owner": "Alice", "later": "The value is Beta"},
            {"/owner": _proof("p1-b1", "Alice"), "/later": _proof("p2-b1", "The value is Beta")},
        ),
    ]
    _patch_env(monkeypatch, parse_row=_parse_row(_two_page_source(gamma=True)), llm_responses=responses)
    schema = {"type": "object", "properties": {
        "owner": {"type": "string"}, "later": {"type": "string", "x-neoflow-verbatim": True},
    }, "required": ["owner", "later"], "additionalProperties": False}
    await extract_service.handle_extract_job(_agent_job(schema))
    payload, engine = _committed_ok()

    assert payload == {"owner": "Alice", "later": "The value is Beta"}
    assert extract_service.invoke_llm.await_count == turns + 2
    messages = extract_service.invoke_llm.await_args_list[turns + 1].args[0]
    last = messages[-1]
    assert last["role"] == "user"
    assert AGENT_READ_SOURCE in last["content"]
    assert "The value is Beta" in last["content"]
    assert "Gamma total 99" not in last["content"]
    assert _agent_trace(engine)["final"] == "without_snippets"


@pytest.mark.asyncio
async def test_agent_json_repair_sees_read_source(monkeypatch):
    _small_window(monkeypatch)
    _agent_on(monkeypatch)
    responses = [
        _tool_result("call-grep", "grep", '{"pattern": "Beta"}'),
        _tool_result("call-read", "read", '{"blocks": ["p2-b1"]}'),
        _llm_result("not json"),
        _draft(
            {"owner": "Alice", "later": "The value is Beta"},
            {"/owner": _proof("p1-b1", "Alice"), "/later": _proof("p2-b1", "The value is Beta")},
        ),
    ]
    _patch_env(monkeypatch, parse_row=_parse_row(_two_page_source()), llm_responses=responses)
    schema = {"type": "object", "properties": {
        "owner": {"type": "string"}, "later": {"type": "string", "x-neoflow-verbatim": True},
    }, "required": ["owner", "later"], "additionalProperties": False}
    await extract_service.handle_extract_job(_agent_job(schema))
    payload, engine = _committed_ok()

    assert payload == {"owner": "Alice", "later": "The value is Beta"}
    assert extract_service.invoke_llm.await_count == 4
    repair_kwargs = _invoke_kwargs(3)
    assert repair_kwargs["tools"] == TOOLS
    assert repair_kwargs["json_mode"] is False
    repair_messages = extract_service.invoke_llm.await_args_list[3].args[0]
    answered = extract_service.invoke_llm.await_args_list[2].args[0]
    assert repair_messages[:len(answered)] == answered
    assert repair_messages[len(answered)] == {"role": "assistant", "content": "not json"}
    assert "上一次输出未通过校验" in repair_messages[-1]["content"]
    assert any("The value is Beta" in (message.get("content") or "")
               for message in repair_messages if message.get("role") == "tool")
    later = engine["evidence_by_path"]["/later"]
    assert later["state"] == "supported"
    assert later["supports"][0]["block_id"] == "p2-b1"
    agent = _agent_trace(engine)
    assert agent["repair"] == "conversation"
    assert agent["repair_fallback"] is None
    assert agent["repair_reason"]["kind"] == "json"


@pytest.mark.asyncio
async def test_agent_repair_replays_the_answer_reasoning(monkeypatch):
    _small_window(monkeypatch)
    _agent_on(monkeypatch)
    responses = [
        _tool_result("call-grep", "grep", '{"pattern": "Beta"}'),
        _tool_result("call-read", "read", '{"blocks": ["p2-b1"]}', reasoning_content="R2"),
        _reasoning_result("not json", "R3"),
        _draft(
            {"owner": "Alice", "later": "The value is Beta"},
            {"/owner": _proof("p1-b1", "Alice"), "/later": _proof("p2-b1", "The value is Beta")},
        ),
    ]
    _patch_env(monkeypatch, parse_row=_parse_row(_two_page_source()), llm_responses=responses)
    schema = {"type": "object", "properties": {
        "owner": {"type": "string"}, "later": {"type": "string", "x-neoflow-verbatim": True},
    }, "required": ["owner", "later"], "additionalProperties": False}
    await extract_service.handle_extract_job(_agent_job(schema))
    payload, _engine = _committed_ok()

    assert payload == {"owner": "Alice", "later": "The value is Beta"}
    assert extract_service.invoke_llm.await_count == 4
    # 带 tools、接着原对话发的修复：被修那次回答的 reasoning_content 原样回传。
    assert _invoke_kwargs(3)["tools"] == TOOLS
    repair_messages = extract_service.invoke_llm.await_args_list[3].args[0]
    assert repair_messages[-2] == {
        "role": "assistant", "content": "not json", "reasoning_content": "R3"}
    assert "上一次输出未通过校验" in repair_messages[-1]["content"]


@pytest.mark.asyncio
async def test_agent_repair_tool_calls_fall_back_to_restart(monkeypatch):
    _small_window(monkeypatch)
    _agent_on(monkeypatch)
    responses = [
        _tool_result("call-grep", "grep", '{"pattern": "Beta"}'),
        _tool_result("call-read", "read", '{"blocks": ["p2-b1"]}'),
        _llm_result("not json"),
        # 带工具的修复请求里模型仍调用工具：这个 grep 不执行，改发从首轮重来的修复。
        _tool_result("call-repair", "grep", '{"pattern": "zzz-repair"}'),
        _draft(
            {"owner": "Alice", "later": "The value is Beta"},
            {"/owner": _proof("p1-b1", "Alice"), "/later": _proof("p2-b1", "The value is Beta")},
        ),
    ]
    _patch_env(monkeypatch, parse_row=_parse_row(_two_page_source()), llm_responses=responses)
    schema = {"type": "object", "properties": {
        "owner": {"type": "string"}, "later": {"type": "string", "x-neoflow-verbatim": True},
    }, "required": ["owner", "later"], "additionalProperties": False}
    await extract_service.handle_extract_job(_agent_job(schema))
    payload, engine = _committed_ok()

    assert payload == {"owner": "Alice", "later": "The value is Beta"}
    assert extract_service.invoke_llm.await_count == 5
    assert _invoke_kwargs(3)["tools"] == TOOLS
    restart_kwargs = _invoke_kwargs(4)
    assert "tools" not in restart_kwargs
    assert restart_kwargs["json_mode"] is True
    messages = extract_service.invoke_llm.await_args_list[4].args[0]
    contents = [message.get("content") or "" for message in messages]
    assert any(AGENT_READ_SOURCE in content and "The value is Beta" in content for content in contents)
    agent = _agent_trace(engine)
    assert agent["repair"] == "with_read"
    assert agent["repair_fallback"] == "tool_calls"
    assert agent["tools"] == {"grep": 1, "read": 1}


@pytest.mark.asyncio
async def test_agent_field_repair_sees_read_source(monkeypatch):
    _small_window(monkeypatch)
    _agent_on(monkeypatch)
    responses = [
        _tool_result("call-grep", "grep", '{"pattern": "Beta"}'),
        _tool_result("call-read", "read", '{"blocks": ["p2-b1"]}'),
        # later 是字符串、schema 要整数：触发带修复计划的字段修复。
        _draft(
            {"owner": "Alice", "later": "The value is Beta"},
            {"/owner": _proof("p1-b1", "Alice"), "/later": _proof("p2-b1", "The value is Beta")},
        ),
        _draft({"later": 42}, {"/later": _proof("p2-b1", "The value is Beta")}),
    ]
    _patch_env(monkeypatch, parse_row=_parse_row(_two_page_source()), llm_responses=responses)
    schema = {"type": "object", "properties": {
        "owner": {"type": "string"}, "later": {"type": "integer"},
    }, "required": ["owner", "later"], "additionalProperties": False}
    await extract_service.handle_extract_job(_agent_job(schema))
    payload, engine = _committed_ok()

    assert payload == {"owner": "Alice", "later": 42}
    assert extract_service.invoke_llm.await_count == 4
    repair_messages = extract_service.invoke_llm.await_args_list[3].args[0]
    contents = [message.get("content") or "" for message in repair_messages]
    assert any(AGENT_READ_SOURCE in content for content in contents)
    assert any("The value is Beta" in content for content in contents)
    agent = _agent_trace(engine)
    assert agent["repair"] == "with_read"
    assert agent["repair_reason"]["kind"] == "schema"


@pytest.mark.asyncio
async def test_agent_repair_falls_back_when_read_source_does_not_fit(monkeypatch):
    _small_window(monkeypatch)
    _agent_on(monkeypatch)
    real_fits = extract_service.fits_context

    def fits(text, *, context_window, max_output_tokens, margin_ratio=0.1):
        # 带工具历史的接续修复放不下；带读到的原文的从首轮重来的修复也放不下。
        if "上一次输出未通过校验" in text and "「Beta」命中" in text:
            return False
        if AGENT_READ_SOURCE in text:
            return False
        return real_fits(
            text, context_window=context_window, max_output_tokens=max_output_tokens,
            margin_ratio=margin_ratio)

    monkeypatch.setattr(extract_service, "fits_context", fits)
    responses = [
        _tool_result("call-grep", "grep", '{"pattern": "Beta"}'),
        _tool_result("call-read", "read", '{"blocks": ["p2-b1"]}'),
        _llm_result("not json"),
        _draft(
            {"owner": "Alice", "later": "The value is Beta"},
            {"/owner": _proof("p1-b1", "Alice"), "/later": _proof("p2-b1", "The value is Beta")},
        ),
    ]
    _patch_env(monkeypatch, parse_row=_parse_row(_two_page_source()), llm_responses=responses)
    schema = {"type": "object", "properties": {
        "owner": {"type": "string"}, "later": {"type": "string", "x-neoflow-verbatim": True},
    }, "required": ["owner", "later"], "additionalProperties": False}
    await extract_service.handle_extract_job(_agent_job(schema))
    payload, engine = _committed_ok()

    assert payload == {"owner": "Alice", "later": "The value is Beta"}
    assert extract_service.invoke_llm.await_count == 4
    repair_kwargs = _invoke_kwargs(3)
    assert "tools" not in repair_kwargs
    assert repair_kwargs["json_mode"] is True
    repair_messages = extract_service.invoke_llm.await_args_list[3].args[0]
    contents = [message.get("content") or "" for message in repair_messages]
    assert not any(AGENT_READ_SOURCE in content for content in contents)
    # 退回的修复仍是修复：首轮消息后带上一次的输出和修复说明。
    first_turn = extract_service.invoke_llm.await_args_list[0].args[0]
    assert repair_messages[:len(first_turn)] == first_turn
    assert repair_messages[len(first_turn)] == {"role": "assistant", "content": "not json"}
    assert "上一次输出未通过校验" in repair_messages[-1]["content"]
    agent = _agent_trace(engine)
    assert agent["repair"] == "without_read"
    assert agent["repair_fallback"] == "no_room"


@pytest.mark.asyncio
async def test_agent_turn_limit_stops_tools_and_commits(monkeypatch):
    _small_window(monkeypatch)
    _agent_on(monkeypatch)
    turns = extract_service.AGENT_MAX_TOOL_TURNS
    responses = [*_grep_rounds(turns), *_owner_answers()]
    _patch_env(monkeypatch, parse_row=_parse_row(_two_page_source()), llm_responses=responses)
    await extract_service.handle_extract_job(_agent_job(_owner_schema("string")))
    payload, engine = _committed_ok()

    assert payload == {"owner": "Alice"}
    assert extract_service.invoke_llm.await_count == turns + 1
    final_kwargs = _invoke_kwargs(turns)
    assert final_kwargs["tools"] == TOOLS
    assert final_kwargs["json_mode"] is False
    assert final_kwargs["logical_call_id"].endswith(f":turn{turns}")
    messages = extract_service.invoke_llm.await_args_list[turns].args[0]
    before = extract_service.invoke_llm.await_args_list[turns - 1].args[0]
    assert messages[:len(before)] == before
    assert any(message.get("role") == "tool" for message in messages)
    assert messages[-1] == {"role": "user", "content": AGENT_ANSWER_NOW}
    agent = _agent_trace(engine)
    assert agent["status"] == "turn_limit"
    assert agent["final"] == "conversation"
    assert agent["fallback"] is None
    assert agent["tool_turns"] == turns
    assert agent["tools"] == {"grep": turns}


@pytest.mark.asyncio
async def test_agent_context_full_drops_unreturned_read(monkeypatch):
    _small_window(monkeypatch)
    _agent_on(monkeypatch)
    source = _two_page_source(marker=" MARKER")
    real_fits = extract_service.fits_context

    def fits(text, *, context_window, max_output_tokens, margin_ratio=0.1):
        return "MARKER" not in text and real_fits(
            text, context_window=context_window, max_output_tokens=max_output_tokens,
            margin_ratio=margin_ratio)

    monkeypatch.setattr(extract_service, "fits_context", fits)
    responses = [
        _tool_result("call-read", "read", '{"blocks": ["p2-b1"]}'),
        *_owner_answers(),
    ]
    _patch_env(monkeypatch, parse_row=_parse_row(source), llm_responses=responses)
    await extract_service.handle_extract_job(_agent_job(_owner_schema("string")))
    payload, engine = _committed_ok()

    assert payload == {"owner": "Alice"}
    assert extract_service.invoke_llm.await_count == 2
    second_kwargs = _invoke_kwargs(1)
    assert second_kwargs["tools"] == TOOLS
    assert second_kwargs["json_mode"] is False
    messages = extract_service.invoke_llm.await_args_list[1].args[0]
    first_messages = extract_service.invoke_llm.await_args_list[0].args[0]
    assert messages == [*first_messages, {"role": "user", "content": AGENT_ANSWER_NOW}]
    agent = _agent_trace(engine)
    assert agent["status"] == "context_full"
    assert agent["final"] == "conversation"
    assert agent["read_blocks"] == 0
    assert 2 not in engine["routing"]["selected_pages"]


@pytest.mark.asyncio
async def test_agent_context_full_forgets_unreturned_snippets(monkeypatch):
    _small_window(monkeypatch)
    _agent_on(monkeypatch)
    real_fits = extract_service.fits_context

    def fits(text, *, context_window, max_output_tokens, margin_ratio=0.1):
        # grep 结果首行带模式：这一轮的结果放不下。
        return "「Beta」命中" not in text and real_fits(
            text, context_window=context_window, max_output_tokens=max_output_tokens,
            margin_ratio=margin_ratio)

    monkeypatch.setattr(extract_service, "fits_context", fits)
    responses = [
        _tool_result("call-grep", "grep", '{"pattern": "Beta"}'),
        *_owner_answers(),
    ]
    _patch_env(monkeypatch, parse_row=_parse_row(_two_page_source()), llm_responses=responses)
    await extract_service.handle_extract_job(_agent_job(_owner_schema("string")))
    payload, engine = _committed_ok()

    assert payload == {"owner": "Alice"}
    assert extract_service.invoke_llm.await_count == 2
    agent = _agent_trace(engine)
    assert agent["status"] == "context_full"
    assert agent["shown_blocks"] == 0
    assert 2 not in engine["routing"]["selected_pages"]


@pytest.mark.asyncio
async def test_agent_turn_limit_answers_with_read_blocks(monkeypatch):
    _small_window(monkeypatch)
    _agent_on(monkeypatch)
    turns = extract_service.AGENT_MAX_TOOL_TURNS
    responses = [
        _tool_result("call-read", "read", '{"blocks": ["p2-b1"]}'),
        *_grep_rounds(turns - 1),
        _draft(
            {"owner": "Alice", "later": "The value is Beta"},
            {"/owner": _proof("p1-b1", "Alice"), "/later": _proof("p2-b1", "The value is Beta")},
        ),
    ]
    _patch_env(monkeypatch, parse_row=_parse_row(_two_page_source()), llm_responses=responses)
    schema = {"type": "object", "properties": {
        "owner": {"type": "string"}, "later": {"type": "string", "x-neoflow-verbatim": True},
    }, "required": ["owner", "later"], "additionalProperties": False}
    await extract_service.handle_extract_job(_agent_job(schema))
    payload, engine = _committed_ok()

    assert payload == {"owner": "Alice", "later": "The value is Beta"}
    assert extract_service.invoke_llm.await_count == turns + 1
    final_kwargs = _invoke_kwargs(turns)
    assert final_kwargs["tools"] == TOOLS
    messages = extract_service.invoke_llm.await_args_list[turns].args[0]
    assert messages[-1] == {"role": "user", "content": AGENT_ANSWER_NOW}
    assert any("The value is Beta" in (message.get("content") or "")
               for message in messages if message.get("role") == "tool")
    later = engine["evidence_by_path"]["/later"]
    assert later["state"] == "supported"
    assert later["supports"][0]["block_id"] == "p2-b1"
    agent = _agent_trace(engine)
    assert agent["status"] == "turn_limit"
    assert agent["final"] == "conversation"


@pytest.mark.asyncio
async def test_agent_answer_request_tool_calls_fall_back_to_final_request(monkeypatch):
    _small_window(monkeypatch)
    _agent_on(monkeypatch)
    turns = extract_service.AGENT_MAX_TOOL_TURNS
    responses = [
        _tool_result("call-read", "read", '{"blocks": ["p2-b1"]}'),
        *_grep_rounds(turns - 1),
        # 对话内作答请求里模型仍调用工具：这个 grep 不执行，改发收尾请求。
        _tool_result("call-rejected", "grep", '{"pattern": "zzz-rejected"}'),
        _draft(
            {"owner": "Alice", "later": "The value is Beta"},
            {"/owner": _proof("p1-b1", "Alice"), "/later": _proof("p2-b1", "The value is Beta")},
        ),
    ]
    _patch_env(monkeypatch, parse_row=_parse_row(_two_page_source()), llm_responses=responses)
    schema = {"type": "object", "properties": {
        "owner": {"type": "string"}, "later": {"type": "string", "x-neoflow-verbatim": True},
    }, "required": ["owner", "later"], "additionalProperties": False}
    await extract_service.handle_extract_job(_agent_job(schema))
    payload, engine = _committed_ok()

    assert payload == {"owner": "Alice", "later": "The value is Beta"}
    assert extract_service.invoke_llm.await_count == turns + 2
    answer_kwargs = _invoke_kwargs(turns)
    assert answer_kwargs["tools"] == TOOLS
    final_kwargs = _invoke_kwargs(turns + 1)
    assert "tools" not in final_kwargs
    assert final_kwargs["json_mode"] is True
    messages = extract_service.invoke_llm.await_args_list[turns + 1].args[0]
    first_messages = extract_service.invoke_llm.await_args_list[0].args[0]
    assert messages[:len(first_messages)] == first_messages
    last = messages[-1]
    assert last["role"] == "user"
    assert AGENT_READ_SOURCE in last["content"]
    assert "The value is Beta" in last["content"]
    assert AGENT_ANSWER_NOW in last["content"]
    later = engine["evidence_by_path"]["/later"]
    assert later["state"] == "supported"
    assert later["supports"][0]["block_id"] == "p2-b1"
    agent = _agent_trace(engine)
    assert agent["tool_turns"] == turns
    assert agent["tools"] == {"read": 1, "grep": turns - 1}
    assert agent["final"] == "with_read"
    assert agent["fallback"] == "tool_calls"


@pytest.mark.asyncio
async def test_agent_final_request_falls_back_when_read_blocks_do_not_fit(monkeypatch):
    _small_window(monkeypatch)
    _agent_on(monkeypatch)
    real_fits = extract_service.fits_context

    def fits(text, *, context_window, max_output_tokens, margin_ratio=0.1):
        if AGENT_READ_SOURCE in text:
            return False
        return real_fits(
            text, context_window=context_window, max_output_tokens=max_output_tokens,
            margin_ratio=margin_ratio)

    monkeypatch.setattr(extract_service, "fits_context", fits)
    turns = extract_service.AGENT_MAX_TOOL_TURNS
    responses = [
        _tool_result("call-read", "read", '{"blocks": ["p2-b1"]}'),
        *_grep_rounds(turns - 1),
        # 对话内作答请求里模型仍调用工具；收尾请求带读到的块放不下，只发作答指令。
        _tool_result("call-rejected", "grep", '{"pattern": "zzz-rejected"}'),
        _draft(
            {"owner": "Alice", "later": "The value is Beta"},
            {"/owner": _proof("p1-b1", "Alice"), "/later": _proof("p2-b1", "The value is Beta")},
        ),
    ]
    _patch_env(monkeypatch, parse_row=_parse_row(_two_page_source()), llm_responses=responses)
    schema = {"type": "object", "properties": {
        "owner": {"type": "string"}, "later": {"type": "string", "x-neoflow-verbatim": True},
    }, "required": ["owner", "later"], "additionalProperties": False}
    await extract_service.handle_extract_job(_agent_job(schema))
    payload, engine = _committed_ok()

    assert payload == {"owner": "Alice", "later": "The value is Beta"}
    messages = extract_service.invoke_llm.await_args_list[-1].args[0]
    assert messages[-1] == {"role": "user", "content": AGENT_ANSWER_NOW}
    assert not any(AGENT_READ_SOURCE in (message.get("content") or "") for message in messages)
    agent = _agent_trace(engine)
    assert agent["status"] == "turn_limit"
    assert agent["final"] == "without_read"
    assert agent["fallback"] == "tool_calls"


@pytest.mark.asyncio
# 同一个调用，参数写法不同（多空格的字符串、已解析的对象）：规范化后相同，整轮重复不执行。
@pytest.mark.parametrize("repeated", ['{ "blocks" : ["p2-b1"] }', {"blocks": ["p2-b1"]}])
async def test_agent_repeat_reply_ends_loop_without_running(monkeypatch, repeated):
    _small_window(monkeypatch)
    _agent_on(monkeypatch)
    responses = [
        _tool_result("call-read-1", "read", '{"blocks": ["p2-b1"]}'),
        _tool_result("call-read-2", "read", repeated),
        _draft(
            {"owner": "Alice", "later": "The value is Beta"},
            {"/owner": _proof("p1-b1", "Alice"), "/later": _proof("p2-b1", "The value is Beta")},
        ),
    ]
    _patch_env(monkeypatch, parse_row=_parse_row(_two_page_source()), llm_responses=responses)
    schema = {"type": "object", "properties": {
        "owner": {"type": "string"}, "later": {"type": "string", "x-neoflow-verbatim": True},
    }, "required": ["owner", "later"], "additionalProperties": False}
    await extract_service.handle_extract_job(_agent_job(schema))
    payload, engine = _committed_ok()

    assert payload == {"owner": "Alice", "later": "The value is Beta"}
    assert extract_service.invoke_llm.await_count == 3
    third_kwargs = _invoke_kwargs(2)
    assert third_kwargs["tools"] == TOOLS
    assert third_kwargs["json_mode"] is False
    messages = extract_service.invoke_llm.await_args_list[2].args[0]
    second = extract_service.invoke_llm.await_args_list[1].args[0]
    assert messages == [*second, {"role": "user", "content": AGENT_ANSWER_NOW}]
    later = engine["evidence_by_path"]["/later"]
    assert later["state"] == "supported"
    assert later["supports"][0]["block_id"] == "p2-b1"
    agent = _agent_trace(engine)
    assert agent["tools"] == {"read": 1}
    assert agent["tool_turns"] == 1
    assert agent["status"] == "repeat"
    assert agent["final"] == "conversation"


@pytest.mark.asyncio
async def test_agent_reply_with_a_new_call_still_runs(monkeypatch):
    _small_window(monkeypatch)
    _agent_on(monkeypatch)
    both = LLMResult(
        content="", finish_reason="tool_calls", model="fake-model", input_tokens=10, output_tokens=5,
        request_id="req-1", tool_calls=[
            _tool_call("call-read-again", "read", '{ "blocks" : ["p2-b1"] }'),
            _tool_call("call-grep", "grep", '{"pattern": "Beta"}'),
        ],
    )
    responses = [
        _tool_result("call-read", "read", '{"blocks": ["p2-b1"]}'),
        both,
        _draft(
            {"owner": "Alice", "later": "The value is Beta"},
            {"/owner": _proof("p1-b1", "Alice"), "/later": _proof("p2-b1", "The value is Beta")},
        ),
    ]
    _patch_env(monkeypatch, parse_row=_parse_row(_two_page_source()), llm_responses=responses)
    schema = {"type": "object", "properties": {
        "owner": {"type": "string"}, "later": {"type": "string", "x-neoflow-verbatim": True},
    }, "required": ["owner", "later"], "additionalProperties": False}
    await extract_service.handle_extract_job(_agent_job(schema))
    payload, engine = _committed_ok()

    # 有一个新调用（grep），整条回复照常执行：重复的 read 也再执行一遍。
    assert payload == {"owner": "Alice", "later": "The value is Beta"}
    assert extract_service.invoke_llm.await_count == 3
    agent = _agent_trace(engine)
    assert agent["tool_turns"] == 2
    assert agent["tools"] == {"read": 2, "grep": 1}
    assert agent["status"] == "answered"


@pytest.mark.asyncio
async def test_agent_answer_request_without_room_goes_to_final_request(monkeypatch):
    _small_window(monkeypatch)
    _agent_on(monkeypatch)
    real_fits = extract_service.fits_context

    def fits(text, *, context_window, max_output_tokens, margin_ratio=0.1):
        # grep 结果首行带模式：带工具历史的对话里作答放不下。
        if AGENT_ANSWER_NOW in text and "zzz-" in text:
            return False
        return real_fits(
            text, context_window=context_window, max_output_tokens=max_output_tokens,
            margin_ratio=margin_ratio)

    monkeypatch.setattr(extract_service, "fits_context", fits)
    turns = extract_service.AGENT_MAX_TOOL_TURNS
    responses = [*_grep_rounds(turns), *_owner_answers()]
    _patch_env(monkeypatch, parse_row=_parse_row(_two_page_source()), llm_responses=responses)
    await extract_service.handle_extract_job(_agent_job(_owner_schema("string")))
    payload, engine = _committed_ok()

    assert payload == {"owner": "Alice"}
    assert extract_service.invoke_llm.await_count == turns + 1
    final_kwargs = _invoke_kwargs(turns)
    assert "tools" not in final_kwargs
    assert final_kwargs["json_mode"] is True
    messages = extract_service.invoke_llm.await_args_list[turns].args[0]
    assert messages[-1] == {"role": "user", "content": AGENT_ANSWER_NOW}
    agent = _agent_trace(engine)
    assert agent["final"] == "nothing_read"
    assert agent["fallback"] == "no_room"


@pytest.mark.asyncio
async def test_agent_repair_after_final_request_continues_it(monkeypatch):
    _small_window(monkeypatch)
    _agent_on(monkeypatch)
    turns = extract_service.AGENT_MAX_TOOL_TURNS
    responses = [
        *_grep_rounds(turns),
        _tool_result("call-rejected", "grep", '{"pattern": "zzz-rejected"}'),
        _llm_result("not json"),
        *_owner_answers(),
    ]
    _patch_env(monkeypatch, parse_row=_parse_row(_two_page_source()), llm_responses=responses)
    await extract_service.handle_extract_job(_agent_job(_owner_schema("string")))
    payload, engine = _committed_ok()

    assert payload == {"owner": "Alice"}
    assert extract_service.invoke_llm.await_count == turns + 3
    final_request = extract_service.invoke_llm.await_args_list[turns + 1].args[0]
    repair_messages = extract_service.invoke_llm.await_args_list[turns + 2].args[0]
    assert repair_messages[:len(final_request)] == final_request
    assert repair_messages[len(final_request)] == {"role": "assistant", "content": "not json"}
    assert "上一次输出未通过校验" in repair_messages[-1]["content"]
    repair_kwargs = _invoke_kwargs(turns + 2)
    assert "tools" not in repair_kwargs
    assert repair_kwargs["json_mode"] is True
    agent = _agent_trace(engine)
    assert agent["repair"] == "final_request"
    assert agent["repair_reason"]["kind"] == "json"


@pytest.mark.asyncio
async def test_agent_tools_stay_on_with_thinking_and_replay_reasoning(monkeypatch):
    _small_window(monkeypatch)
    monkeypatch.setattr(extract_service.settings, "EXTRACT_THINKING", "enabled")
    monkeypatch.setattr(extract_service.settings, "EXTRACT_OUTPUT_RESERVE_TOKENS", 256)
    _agent_on(monkeypatch)
    responses = [
        _tool_result("call-grep", "grep", '{"pattern": "Beta"}', reasoning_content="R1"),
        *_owner_answers(),
    ]
    _patch_env(monkeypatch, parse_row=_parse_row(_two_page_source()), llm_responses=responses)
    await extract_service.handle_extract_job(_agent_job(_owner_schema("string")))
    payload, _engine = _committed_ok()

    assert payload == {"owner": "Alice"}
    assert extract_service.invoke_llm.await_count == 2
    assert _invoke_kwargs(0)["tools"] == TOOLS
    second = extract_service.invoke_llm.await_args_list[1].args[0]
    assistant = [message for message in second
                 if message.get("role") == "assistant" and message.get("tool_calls")][0]
    assert assistant["reasoning_content"] == "R1"


@pytest.mark.asyncio
async def test_agent_tool_turn_without_reasoning_omits_the_key(monkeypatch):
    _small_window(monkeypatch)
    _agent_on(monkeypatch)
    responses = [
        _tool_result("call-grep", "grep", '{"pattern": "Beta"}'),
        *_owner_answers(),
    ]
    _patch_env(monkeypatch, parse_row=_parse_row(_two_page_source()), llm_responses=responses)
    await extract_service.handle_extract_job(_agent_job(_owner_schema("string")))
    payload, _engine = _committed_ok()

    assert payload == {"owner": "Alice"}
    second = extract_service.invoke_llm.await_args_list[1].args[0]
    assistant = [message for message in second
                 if message.get("role") == "assistant" and message.get("tool_calls")][0]
    assert "reasoning_content" not in assistant


@pytest.mark.asyncio
async def test_agent_parallel_calls_in_one_reply_count_as_one_turn(monkeypatch):
    _small_window(monkeypatch)
    _agent_on(monkeypatch)
    both = LLMResult(
        content="", finish_reason="tool_calls", model="fake-model", input_tokens=10, output_tokens=5,
        request_id="req-1", tool_calls=[
            _tool_call("call-grep", "grep", '{"pattern": "Beta"}'),
            _tool_call("call-search", "search", '{"queries": ["value Beta"]}'),
        ],
    )
    responses = [
        both,
        _tool_result("call-read", "read", '{"blocks": ["p2-b1"]}'),
        _draft(
            {"owner": "Alice", "later": "The value is Beta"},
            {"/owner": _proof("p1-b1", "Alice"), "/later": _proof("p2-b1", "The value is Beta")},
        ),
    ]
    _patch_env(monkeypatch, parse_row=_parse_row(_two_page_source()), llm_responses=responses)
    schema = {"type": "object", "properties": {
        "owner": {"type": "string"}, "later": {"type": "string", "x-neoflow-verbatim": True},
    }, "required": ["owner", "later"], "additionalProperties": False}
    await extract_service.handle_extract_job(_agent_job(schema))
    payload, engine = _committed_ok()

    assert payload == {"owner": "Alice", "later": "The value is Beta"}
    assert extract_service.invoke_llm.await_count == 3
    second = extract_service.invoke_llm.await_args_list[1].args[0]
    assert [message["tool_call_id"] for message in second if message.get("role") == "tool"] == [
        "call-grep", "call-search"]
    agent = _agent_trace(engine)
    assert agent["tool_turns"] == 2
    assert agent["tools"] == {"grep": 1, "search": 1, "read": 1}
    assert agent["status"] == "answered"
    assert agent["repair"] is None


@pytest.mark.asyncio
async def test_agent_unit_does_not_send_a_thinking_budget(monkeypatch):
    _small_window(monkeypatch)
    # 限长预算要占 4096 token 的输出预留：窗口放大到刚够放首页、仍放不下 15 万字符的第 2 页。
    monkeypatch.setattr(extract_service.settings, "LLM_CONTEXT_WINDOW_TOKENS", 40000)
    monkeypatch.setattr(extract_service.settings, "LLM_MODEL_ID", "Qwen/Qwen3.8-27B")
    monkeypatch.setattr(extract_service.settings, "EXTRACT_THINKING_BUDGET_TOKENS", 4096)
    monkeypatch.setattr(extract_service.settings, "EXTRACT_THINKING", "enabled")
    _agent_on(monkeypatch)
    responses = [
        _tool_result("call-grep", "grep", '{"pattern": "Beta"}'),
        *_owner_answers(),
    ]
    _patch_env(monkeypatch, parse_row=_parse_row(_two_page_source()), llm_responses=responses)
    await extract_service.handle_extract_job(_agent_job(_owner_schema("string")))
    payload, _engine = _committed_ok()

    # 工具优先：带 workspace 的 unit 全部请求都不传限长思考，第一次请求带 tools。
    assert payload == {"owner": "Alice"}
    assert _invoke_kwargs(0)["tools"] == TOOLS
    for call in extract_service.invoke_llm.await_args_list:
        assert "thinking_budget" not in call.kwargs


@pytest.mark.asyncio
async def test_agent_per_page_pages_run_without_tools(monkeypatch):
    _full_window(monkeypatch)
    _agent_on(monkeypatch)
    schema = {"type": "object", "properties": {"owner": {"type": "string"}}, "additionalProperties": False}
    pages = [
        {"page_no": 1, "blocks": [{"id": "p1-b1", "type": "text", "text": "owner Alice", "reading_order": 1}]},
        {"page_no": 2, "blocks": [{"id": "p2-b1", "type": "text", "text": "owner Carol", "reading_order": 1}]},
    ]
    job = _task_job(schema)
    job["execution_spec"]["effective_params"]["target"] = "per_page"
    _patch_env(monkeypatch, parse_row=_parse_row({"pages": pages}), llm_responses=[
        _draft({"owner": "Alice"}, {"/owner": _proof("p1-b1", "owner Alice")}),
        _draft({"owner": "Carol"}, {"/owner": _proof("p2-b1", "owner Carol")}),
    ])
    await extract_service.handle_extract_job(job)
    data, _engine = _committed_ok()

    # Each page is a whole one-page document: there is no unseen source for the tools to reach.
    assert data == [{"owner": "Alice"}, {"owner": "Carol"}]
    assert extract_service.invoke_llm.await_count == 2
    for call in extract_service.invoke_llm.await_args_list:
        assert "tools" not in call.kwargs
        assert call.kwargs["json_mode"] is True


@pytest.mark.asyncio
async def test_agent_trace_records_each_model_call_and_tool_metadata(monkeypatch):
    _small_window(monkeypatch)
    _agent_on(monkeypatch)
    create_result = _trace_capture(monkeypatch)
    responses = [
        _tool_result("call-grep", "grep", '{"pattern": "Beta"}'),
        _tool_result("call-read", "read", '{"blocks": ["p2-b1"]}'),
        _draft(
            {"owner": "Alice", "later": "The value is Beta"},
            {"/owner": _proof("p1-b1", "Alice"), "/later": _proof("p2-b1", "The value is Beta")},
        ),
    ]
    _patch_env(monkeypatch, parse_row=_parse_row(_two_page_source()), llm_responses=responses)
    schema = {"type": "object", "properties": {
        "owner": {"type": "string"}, "later": {"type": "string", "x-neoflow-verbatim": True},
    }, "required": ["owner", "later"], "additionalProperties": False}
    await extract_service.handle_extract_job(_agent_job(schema))
    payload, _engine = _committed_ok()

    assert payload == {"owner": "Alice", "later": "The value is Beta"}
    create_result.assert_awaited_once()
    row = create_result.await_args.args[0]
    assert (row["tenant_id"], row["job_id"], row["document_id"], row["sample_key"]) == (
        TENANT_ID, JOB_ID, DOCUMENT_ID, "extract_trace")
    trace = row["data"]
    assert trace["version"] == extract_trace.EXTRACT_TRACE_VERSION
    assert trace["scope"] == "agent-tool-loops"
    assert trace["attempt"] == 1
    assert trace["call_count"] == 3
    calls = trace["calls"]
    assert [call["seq"] for call in calls] == [1, 2, 3]
    assert [call["turn"] for call in calls] == [0, 1, 2]
    assert [call["finish_reason"] for call in calls] == ["tool_calls", "tool_calls", "stop"]
    assert all(call["input_tokens"] == 10 and call["output_tokens"] == 5 for call in calls)
    assert all(call["duration_ms"] >= 0 for call in calls)
    assert all(call["prompt_estimated_tokens"] > 0 for call in calls)
    assert all(call["context_window_tokens"] == 30000 for call in calls)
    assert all(call["output_token_limit"] == 256 for call in calls)
    assert all(call["with_tools"] for call in calls)
    assert [call["outcome"] for call in calls[:2]] == ["tool_calls", "tool_calls"]
    first_tool = calls[0]["tool_calls"][0]
    assert first_tool["name"] == "grep"
    assert first_tool["arguments"] == {"pattern": "Beta"}
    assert first_tool["status"] == "ok"
    assert first_tool["delivered"] is True
    assert first_tool["returned_blocks"][0]["id"] == "p2-b1"
    assert first_tool["new_block_ids"] == ["p2-b1"]
    assert first_tool["hit_read"] is False
    read_tool = calls[1]["tool_calls"][0]
    assert read_tool["name"] == "read" and read_tool["delivered"] is True
    assert trace["context"]["agent"]["status"] == "answered"


@pytest.mark.asyncio
async def test_agent_trace_marks_context_full_tool_result_not_delivered(monkeypatch):
    _small_window(monkeypatch)
    _agent_on(monkeypatch)
    create_result = _trace_capture(monkeypatch)
    real_fits = extract_service.fits_context

    def fits(text, *, context_window, max_output_tokens, margin_ratio=0.1):
        return "MARKER" not in text and real_fits(
            text, context_window=context_window, max_output_tokens=max_output_tokens,
            margin_ratio=margin_ratio)

    monkeypatch.setattr(extract_service, "fits_context", fits)
    responses = [
        _tool_result("call-read", "read", '{"blocks": ["p2-b1"]}'),
        *_owner_answers(),
    ]
    _patch_env(monkeypatch, parse_row=_parse_row(_two_page_source(marker=" MARKER")),
               llm_responses=responses)
    await extract_service.handle_extract_job(_agent_job(_owner_schema("string")))
    payload, _engine = _committed_ok()

    assert payload == {"owner": "Alice"}
    trace = create_result.await_args.args[0]["data"]
    first = trace["calls"][0]
    assert first["outcome"] == "context_full"
    assert first["tool_calls"][0]["delivered"] is False
    assert first["tool_calls"][0]["new_block_ids"] == ["p2-b1"]


@pytest.mark.asyncio
async def test_store_extract_trace_skips_a_duplicate_attempt(monkeypatch):
    monkeypatch.setattr(extract_trace.settings, "EXTRACT_TRACE_ENABLED", True)
    monkeypatch.setattr(extract_trace.result_service, "list_results",
                        AsyncMock(return_value=[{"data": {"attempt": 1}}]))
    create_result = AsyncMock()
    monkeypatch.setattr(extract_trace.result_service, "create_result", create_result)

    stored = await extract_trace.store_extract_trace(
        job_id=JOB_ID, tenant_id=TENANT_ID, document_id=DOCUMENT_ID, attempt=1,
        context_trace={}, call_trace=[{"seq": 1}],
    )
    assert stored is False
    create_result.assert_not_awaited()


@pytest.mark.asyncio
async def test_store_extract_trace_swallows_a_write_failure(monkeypatch):
    monkeypatch.setattr(extract_trace.settings, "EXTRACT_TRACE_ENABLED", True)
    monkeypatch.setattr(extract_trace.result_service, "list_results", AsyncMock(return_value=[]))
    monkeypatch.setattr(extract_trace.result_service, "create_result",
                        AsyncMock(side_effect=RuntimeError("trace db down")))

    stored = await extract_trace.store_extract_trace(
        job_id=JOB_ID, tenant_id=TENANT_ID, document_id=DOCUMENT_ID, attempt=1,
        context_trace={}, call_trace=[{"seq": 1}],
    )
    assert stored is False

def _span_attr(span, key):
    for item in span["attributes"]:
        if item["key"] == key:
            return item["value"]
    return None


def _span_text(span, key):
    return (_span_attr(span, key) or {}).get("stringValue")


@pytest.mark.asyncio
async def test_otel_export_posts_span_tree_with_call_tool_metadata_and_no_source(monkeypatch):
    _small_window(monkeypatch)
    _agent_on(monkeypatch)
    _trace_capture(monkeypatch)
    monkeypatch.setattr(
        extract_trace.settings, "EXTRACT_TRACE_OTEL_ENDPOINT",
        "http://langfuse.test/api/public/otel/v1/traces",
    )
    monkeypatch.setattr(extract_trace.settings, "EXTRACT_TRACE_OTEL_PROJECT_ID", "project-1")
    monkeypatch.setattr(extract_trace.settings, "EXTRACT_TRACE_OTEL_SECRET_KEY", "sk-lf-test")
    sent = {}

    def handler(request):
        sent["url"] = str(request.url)
        sent["headers"] = dict(request.headers)
        sent["body"] = json.loads(request.content)
        return httpx.Response(200, json={"ok": True})

    def client(timeout):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=timeout)

    monkeypatch.setattr(extract_trace, "_otel_client", client)
    responses = [
        _tool_result("call-grep", "grep", '{"pattern": "Beta"}'),
        _tool_result("call-read", "read", '{"blocks": ["p2-b1"]}'),
        _draft(
            {"owner": "Alice", "later": "The value is Beta"},
            {"/owner": _proof("p1-b1", "Alice"), "/later": _proof("p2-b1", "The value is Beta")},
        ),
    ]
    _patch_env(monkeypatch, parse_row=_parse_row(_two_page_source(marker=" UNIQUE_SOURCE_PHRASE")),
               llm_responses=responses)
    schema = {"type": "object", "properties": {
        "owner": {"type": "string"}, "later": {"type": "string", "x-neoflow-verbatim": True},
    }, "required": ["owner", "later"], "additionalProperties": False}
    await extract_service.handle_extract_job(_agent_job(schema))
    _committed_ok()

    assert sent["url"] == "http://langfuse.test/api/public/otel/v1/traces"
    assert sent["headers"]["authorization"] == "Bearer sk-lf-test"
    assert sent["headers"]["langfuse-project-id"] == "project-1"
    assert sent["headers"]["x-langfuse-ingestion-version"] == "4"
    payload = sent["body"]
    spans = payload["resourceSpans"][0]["scopeSpans"][0]["spans"]
    assert [span["name"] for span in spans] == [
        "extract", "extract.call.1", "extract.tool.1.1.grep",
        "extract.call.2", "extract.tool.2.1.read", "extract.call.3",
    ]
    root, call1, grep, call2, read, call3 = spans
    assert "parentSpanId" not in root
    assert all(span["traceId"] == root["traceId"] for span in spans)
    assert len(root["traceId"]) == 32 and len({span["spanId"] for span in spans}) == 6
    assert call1["parentSpanId"] == root["spanId"] == call2["parentSpanId"] == call3["parentSpanId"]
    assert grep["parentSpanId"] == call1["spanId"]
    assert read["parentSpanId"] == call2["spanId"]
    assert _span_text(root, "langfuse.observation.type") == "agent"
    assert _span_text(call1, "langfuse.observation.type") == "generation"
    assert _span_text(grep, "langfuse.observation.type") == "tool"
    assert json.loads(_span_text(call1, "langfuse.observation.usage_details"))["input"] == 10
    assert json.loads(_span_text(call1, "langfuse.observation.usage_details"))["output"] == 5
    assert json.loads(_span_text(grep, "langfuse.observation.input")) == {"pattern": "Beta"}
    assert json.loads(_span_text(grep, "langfuse.observation.output"))["status"] == "ok"
    assert _span_text(call1, "langfuse.observation.metadata.prompt_sha256")
    assert _span_text(root, "langfuse.trace.name") == "neoflow.extract"
    assert _span_text(call1, "langfuse.session.id") == JOB_ID
    assert json.loads(_span_text(root, "langfuse.observation.metadata.read_state_counts"))
    assert "UNIQUE_SOURCE_PHRASE" not in json.dumps(payload, ensure_ascii=False)
    starts = [int(span["startTimeUnixNano"]) for span in spans]
    ends = [int(span["endTimeUnixNano"]) for span in spans]
    assert all(end > start for start, end in zip(starts, ends))
    assert int(root["startTimeUnixNano"]) <= min(starts[1:]) and int(root["endTimeUnixNano"]) >= max(ends[1:])


def test_otel_payload_agent_projection_drops_repair_reason_message():
    trace_data = {
        "job_id": JOB_ID,
        "attempt": 1,
        "version": extract_trace.EXTRACT_TRACE_VERSION,
        "scope": "agent-tool-loops",
        "recorded_at": "2026-12-16T03:00:00+00:00",
        "calls": [],
        "context": {"agent": {
            "status": "answered",
            "tool_turns": 1,
            "tools": {"grep": 1},
            "repair": None,
            "final": "answer",
            "fallback": None,
            "repair_fallback": None,
            "repair_reason": {"kind": "schema", "message": "SECRET_VALUE is not of type string"},
            "unpublished": "SECRET_VALUE",
        }},
    }

    payload = extract_trace.build_otel_payload(trace_data)
    root = payload["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
    output = json.loads(_span_text(root, "langfuse.observation.output"))
    metadata_agent = json.loads(_span_text(root, "langfuse.observation.metadata.agent"))

    assert "SECRET_VALUE" not in json.dumps(payload, ensure_ascii=False)
    assert output["status"] == "answered"
    assert output["repair_reason_kind"] == "schema"
    assert "repair_reason" not in output
    assert metadata_agent["repair_reason_kind"] == "schema"
    assert "unpublished" not in metadata_agent


@pytest.mark.asyncio
async def test_otel_export_needs_project_id_and_secret(monkeypatch):
    monkeypatch.setattr(extract_trace.settings, "EXTRACT_TRACE_ENABLED", True)
    monkeypatch.setattr(extract_trace.settings, "EXTRACT_TRACE_OTEL_ENDPOINT", "http://langfuse.test/otel")
    monkeypatch.setattr(extract_trace.settings, "EXTRACT_TRACE_OTEL_PROJECT_ID", "")
    monkeypatch.setattr(extract_trace.settings, "EXTRACT_TRACE_OTEL_SECRET_KEY", "sk-lf-test")
    monkeypatch.setattr(extract_trace, "_otel_client",
                        lambda timeout: (_ for _ in ()).throw(AssertionError("no request expected")))
    assert await extract_trace.export_extract_trace_otel({"job_id": JOB_ID, "attempt": 1}) is False


@pytest.mark.asyncio
async def test_otel_export_swallows_an_http_failure(monkeypatch):
    monkeypatch.setattr(extract_trace.settings, "EXTRACT_TRACE_ENABLED", True)
    monkeypatch.setattr(extract_trace.settings, "EXTRACT_TRACE_OTEL_ENDPOINT", "http://langfuse.test/otel")
    monkeypatch.setattr(extract_trace.settings, "EXTRACT_TRACE_OTEL_PROJECT_ID", "project-1")
    monkeypatch.setattr(extract_trace.settings, "EXTRACT_TRACE_OTEL_SECRET_KEY", "sk-lf-test")

    def handler(request):
        return httpx.Response(500, json={"error": "down"})

    def client(timeout):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=timeout)

    monkeypatch.setattr(extract_trace, "_otel_client", client)
    assert await extract_trace.export_extract_trace_otel({"job_id": JOB_ID, "attempt": 1}) is False
