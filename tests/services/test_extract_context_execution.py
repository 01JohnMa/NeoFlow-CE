import json
import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from services import extract_service
from services.llm_invoke import LLMResult
from services.source_page_agent import PageAgentError
from services.source_page_index import SourcePage
from tests.services.test_extract_service import (
    _job, _llm_result, _parse_row, _patch_env, _committed_ok, _task_result,
)


@pytest.mark.parametrize("thinking,reserve", [("disabled", 8000), ("enabled", 20000), ("auto", 20000)])
def test_output_reserve_tracks_effective_thinking(monkeypatch, thinking, reserve):
    monkeypatch.setattr(extract_service.settings, "EXTRACT_THINKING", thinking)
    monkeypatch.setattr(extract_service.settings, "LLM_MAX_OUTPUT_TOKENS", 8000)
    monkeypatch.setattr(extract_service.settings, "EXTRACT_OUTPUT_RESERVE_TOKENS", 20000)
    assert extract_service.output_reserve_tokens() == reserve


def test_default_thinking_cap_is_deepseek_thinking_default(monkeypatch):
    # Reasoning counts against the cap: at the old 20000 an Agentic call on a 19k-token protocol
    # (successful runs used 15.4k–19.5k output tokens) truncated on node1 (2026-12-01).
    fields = type(extract_service.settings).model_fields
    for name in ("LLM_MAX_OUTPUT_TOKENS", "EXTRACT_OUTPUT_RESERVE_TOKENS"):
        monkeypatch.setattr(extract_service.settings, name, fields[name].default)
    assert extract_service.output_reserve_tokens("low") == 65536


def test_disabled_thinking_releases_reasoning_reserve(monkeypatch):
    monkeypatch.setattr(extract_service.settings, "EXTRACT_THINKING", "disabled")
    monkeypatch.setattr(extract_service.settings, "LLM_MAX_OUTPUT_TOKENS", 8000)
    monkeypatch.setattr(extract_service.settings, "EXTRACT_OUTPUT_RESERVE_TOKENS", 20000)
    schema = {"type": "object", "properties": {"付款日期": {"type": "string"}}}
    disabled_budget = extract_service._source_budget_tokens(schema, "per_doc")
    monkeypatch.setattr(extract_service.settings, "EXTRACT_THINKING", "enabled")
    assert disabled_budget - extract_service._source_budget_tokens(schema, "per_doc") == 12000


def test_context_policy_is_frozen_for_published_and_direct_jobs():
    definition = {"target": "per_doc", "data_schema": {
        "type": "object", "properties": {"订单编号": {"type": "string"}}}}
    snapshot = extract_service.build_execution_spec(definition)
    envelope = extract_service.published_parse_profile_spec("revision-1", snapshot)
    direct = extract_service.resolve_extract_spec({"execution_spec": snapshot})
    published = extract_service.resolve_extract_spec(
        {"execution_spec": envelope, "configuration_revision_id": "revision-1"},
        {"id": "revision-1", "definition": definition},
    )
    assert direct["context_policy"] == published["context_policy"] == "task-context-v2"
    unfrozen = extract_service.resolve_extract_spec({}, {"definition": definition})
    assert "context_policy" not in unfrozen


@pytest.mark.asyncio
async def test_context_policy_keeps_complete_fitting_mineru_source(monkeypatch):
    pages = []
    for number, title, text in [(1, "封面", "报告"), (2, "订单", "订单编号 ABC-123"),
                                (3, "说明", "UNRELATED"), (4, "附录", "OTHER")]:
        pages.append({"page_no": number, "blocks": [
            {"id": f"p{number}-b1", "type": "paragraph_title", "text": title, "reading_order": 1},
            {"id": f"p{number}-b2", "type": "text", "text": text, "reading_order": 2},
        ]})
    schema = {"type": "object", "properties": {"订单编号": {"type": "string"}},
              "required": ["订单编号"], "additionalProperties": False}
    _patch_env(monkeypatch, parse_row=_parse_row({"pages": pages}),
               llm_responses=[_task_result({"订单编号":"ABC-123"}, block_id="p2-b2")])
    job = _job(schema=schema)
    await extract_service.handle_extract_job(job)
    payload, engine = _committed_ok()
    assert payload == {"订单编号": "ABC-123"}
    # ADR-0036 门控先读文字层判断要不要启动页码智能体；文件读不到时退回整份解析。
    assert extract_service.read_source_pages.await_count == 1
    messages = extract_service.invoke_llm.await_args.args[0]
    assert "ABC-123" in messages[1]["content"]
    assert "UNRELATED" in messages[1]["content"]
    assert engine["routing"]["selected_pages"] == [1, 2, 3, 4]
    assert engine["quality_input"]["selected_pages"] == [1, 2, 3, 4]
    actual_source = messages[1]["content"].split("## 原文\n", 1)[1]
    assert engine["routing"]["context"]["actual_source_sha256"] == extract_service.fingerprint([actual_source])
    assert engine["prompt_version"] == "v10+task-evidence-v3"


def test_oversized_context_reason_indices_remain_an_explicit_metadata_failure():
    schema = {"type": "object", "properties": {
        f"field_{number}": {"type": "string"} for number in range(14000)
    }}
    context = {
        "field_count": 14000,
        "unresolved_field_indices_format": "sorted_field_query_paths_1based_ranges_v1",
        "unresolved_field_indices": {
            "no_lexical_match": ",".join(str(number) for number in range(1, 14000, 2)),
        },
    }
    original = json.dumps(context, sort_keys=True)
    with pytest.raises(extract_service.ExtractFailure) as error:
        extract_service.build_engine(
            {"target": "per_doc", "data_schema": schema, "schema_source": "data_schema"},
            calls=[], attempts=1, routing={"context": context},
        )
    assert error.value.reason == "engine_metadata_too_large"
    assert json.dumps(context, sort_keys=True) == original
    assert extract_service.ENGINE_MAX_BYTES == 16384


@pytest.mark.asyncio
async def test_field_local_repair_freezes_successful_values(monkeypatch):
    schema = {"type": "object", "properties": {
        "amount.value": {"type": "number"}, "owner": {"type": "string"}},
        "required": ["amount.value", "owner"], "additionalProperties": False}
    parse_data = {"pages": [{"page_no": 1, "blocks": [
        {"id": "p1-b1", "type": "text", "text": "owner Alice amount.value 42", "reading_order": 1}
    ]}]}
    _patch_env(monkeypatch, parse_row=_parse_row(parse_data), llm_responses=[
        _task_result({"amount.value":"wrong","owner":"Alice"}),
        _task_result({"amount.value":42}),
    ])
    job = _job(schema=schema)
    await extract_service.handle_extract_job(job)
    payload, _ = _committed_ok()
    assert payload == {"amount.value": 42, "owner": "Alice"}
    second_prompt = extract_service.invoke_llm.await_args_list[1].args[0][1]["content"]
    repair_schema = json.loads(second_prompt.split("## Schema\n", 1)[1].split("\n\n## 抽取目标", 1)[0])
    assert set(repair_schema["properties"]) == {"amount.value"}
    assert "Alice" in second_prompt


@pytest.mark.asyncio
async def test_large_fitting_document_keeps_all_pages_without_planning(monkeypatch):
    from services import context_queries

    monkeypatch.setattr(extract_service.settings, "EXTRACT_THINKING", "disabled")
    monkeypatch.setattr(extract_service.settings, "LLM_CONTEXT_WINDOW_TOKENS", 128000)
    monkeypatch.setattr(extract_service.settings, "LLM_MAX_OUTPUT_TOKENS", 8000)
    planner = AsyncMock(return_value=({}, {"input_tokens": 0, "output_tokens": 0}))
    monkeypatch.setattr(context_queries, "plan_context_queries", planner)
    pages = [
        {"page_no": 1, "blocks": [
            {"id": "p1-b1", "type": "paragraph_title", "text": "delivery", "reading_order": 1},
            {"id": "p1-b2", "type": "text", "text": "中" * 25000, "reading_order": 2},
        ]},
        {"page_no": 2, "blocks": [
            {"id": "p2-b1", "type": "paragraph_title", "text": "Other facts", "reading_order": 1},
            {"id": "p2-b2", "type": "text", "text": "There are about 15 locations.", "reading_order": 2},
        ]},
        {"page_no": 3, "blocks": [
            {"id": "p3-b1", "type": "paragraph_title", "text": "Conditions", "reading_order": 1},
            {"id": "p3-b2", "type": "text", "text": "Final mandatory condition.", "reading_order": 2},
        ]},
    ]
    spec = {"target": "per_doc", "data_schema": {"type": "object", "properties": {
        "delivery": {"type": "string"}, "location_count": {"type": "number"},
    }}}
    calls = []
    units, selected, trace = await extract_service.select_task_context_for_execution(
        spec, {"pages": pages}, request_gate=AsyncMock(), deadline=None, calls=calls,
    )
    planner.assert_not_awaited()
    assert calls == []
    assert selected["pages"] == pages
    assert trace["mode"] == "whole"
    assert trace["semantic_planning"] is False
    assert "15 locations" in units[0]["source"]
    assert "Final mandatory condition" in units[0]["source"]


def _over_budget_pages(count=200, target_page=150):
    # 每页 230 组「无关正文」：按 2026-12-03 重校准后的 estimate_tokens 仍超出 128k 窗口的原文预算。
    pages = [{"page_no": number, "blocks": [
        {"id": f"p{number}-b1", "type": "paragraph_title", "text": f"章节 {number}", "reading_order": 1},
        {"id": f"p{number}-b2", "type": "text", "text": "无关正文" * 230, "reading_order": 2},
    ]} for number in range(1, count + 1)]
    pages[target_page - 1]["blocks"][1]["text"] = "主要疗效指标为总生存期。"
    return pages


def _over_budget_settings(monkeypatch):
    monkeypatch.setattr(extract_service.settings, "EXTRACT_THINKING", "disabled")
    monkeypatch.setattr(extract_service.settings, "LLM_CONTEXT_WINDOW_TOKENS", 128000)
    monkeypatch.setattr(extract_service.settings, "LLM_MAX_OUTPUT_TOKENS", 8000)


@pytest.mark.asyncio
async def test_over_budget_document_uses_planned_terms_to_reach_late_page(monkeypatch):
    _over_budget_settings(monkeypatch)
    invoke = AsyncMock(return_value=_llm_result('{"primary_endpoint":["主要疗效指标"]}'))
    monkeypatch.setattr(extract_service, "invoke_llm", invoke)
    spec = {"target": "per_doc", "data_schema": {"type": "object", "properties": {
        "primary_endpoint": {"type": "string"}}}}
    calls = []
    units, _, trace = await extract_service.select_task_context_for_execution(
        spec, {"pages": _over_budget_pages()}, request_gate=AsyncMock(), deadline=None, calls=calls,
    )
    invoke.assert_awaited_once()
    outline = json.loads(invoke.await_args.args[0][1]["content"])["document_outline"]
    assert [row["page"] for row in outline] == list(range(1, 201))
    assert [call["status"] for call in calls] == ["completed"]
    assert trace["semantic_planning"] is True and "planning_failure" not in trace
    assert 150 in trace["selected_pages"]
    assert "总生存期" in units[0]["source"]


@pytest.mark.asyncio
async def test_rejected_plan_input_keeps_lexical_selection_without_a_billed_call(monkeypatch):
    from services import context_queries

    _over_budget_settings(monkeypatch)
    monkeypatch.setattr(context_queries, "plan_context_queries", AsyncMock(side_effect=(
        context_queries.ContextQueryPlanError("query_plan_input_too_large", {"invoked": False}))))
    spec = {"target": "per_doc", "data_schema": {"type": "object", "properties": {
        "主要疗效指标": {"type": "string"}}}}
    calls = []
    units, _, trace = await extract_service.select_task_context_for_execution(
        spec, {"pages": _over_budget_pages()}, request_gate=AsyncMock(), deadline=None, calls=calls,
    )
    assert calls == []
    assert trace["planning_failure"] == "query_plan_input_too_large"
    assert trace["semantic_planning"] is False
    assert 150 in trace["selected_pages"]
    assert "总生存期" in units[0]["source"]


@pytest.mark.asyncio
async def test_failed_plan_does_not_fail_the_job_and_stays_visible(monkeypatch):
    _over_budget_settings(monkeypatch)
    schema = {"type": "object", "additionalProperties": False, "properties": {
        "主要疗效指标": {"type": "string"}}}
    proof = {"state": "supported", "reason": None, "context": [],
             "supports": [{"block_id": "p150-b2", "quote": "总生存期"}]}
    _patch_env(monkeypatch, parse_row=_parse_row({"pages": _over_budget_pages()}), llm_responses=[
        _llm_result("not json"),
        _llm_result(json.dumps({"data": {"主要疗效指标": "总生存期"},
                                "evidence": {"/主要疗效指标": proof}}, ensure_ascii=False)),
    ])
    job = _job(schema=schema)
    job["execution_spec"]["effective_params"]["context_policy"] = "task-context-v2"
    await extract_service.handle_extract_job(job)
    call = extract_service.commit_extract_job.await_args
    assert call.args[3] == "ok"
    assert call.kwargs["extract_data"] == {"主要疗效指标": "总生存期"}
    engine = call.kwargs["engine"]
    assert engine["routing"]["context"]["planning_failure"] == "query_plan_invalid_json"
    assert engine["usage"]["calls"][0]["status"] == "response_rejected"
    assert engine["usage"]["calls"][0]["unit"] == "context-plan"


@pytest.mark.asyncio
async def test_database_expired_commit_retains_deadline_diagnostic(monkeypatch):
    monkeypatch.setattr(extract_service, "_submit_success", AsyncMock(return_value="expired"))
    with pytest.raises(extract_service.ExtractFailure) as error:
        await extract_service._commit_success("job", "worker", 1, {"value": 1}, {})
    assert error.value.reason == "deadline_exceeded"
    assert error.value.message == "commit"


@pytest.mark.asyncio
@pytest.mark.parametrize("expires_during_wait", [False, True])
async def test_busy_provider_retry_waits_within_job_deadline(monkeypatch, expires_during_wait):
    class BusyProviderError(Exception):
        status_code = 503

    model = AsyncMock(side_effect=[BusyProviderError("busy"), _task_result({"value": 1})])
    consume = AsyncMock(return_value={"allowed": True, "requests_used": 1})
    monkeypatch.setattr(extract_service, "invoke_llm", model)
    monkeypatch.setattr(extract_service, "consume_extract_request", consume)
    waits = []
    if not expires_during_wait:
        async def record_wait(awaitable, deadline, stage):
            waits.append(stage)
            awaitable.close()
        monkeypatch.setattr(extract_service, "_within_extract_deadline", record_wait)
    deadline = datetime.now(timezone.utc) + timedelta(seconds=0.05 if expires_during_wait else 60)
    schema = {"type": "object", "properties": {"value": {"type": "integer"}}}
    source = {"pages": [{"page_no": 1, "blocks": [
        {"id": "p1-b1", "type": "text", "text": "value 1", "reading_order": 1}]}]}
    request = extract_service._run_unit(
        unit=extract_service._task_unit(source, {"mode": "whole"}, schema, label="document"),
        target="per_doc", schema=schema,
        job_id="job", worker_id="worker", attempts=1, lost=asyncio.Event(),
        calls=[], usage={"requests": 0}, deadline=deadline,
    )
    if expires_during_wait:
        with pytest.raises(extract_service.ExtractFailure) as error:
            await request
        assert error.value.reason == "deadline_exceeded"
        assert model.await_count == consume.await_count == 1
    else:
        payload, _ = await request
        assert payload == {"value": 1}
        assert waits == ["transport_retry"]
        assert model.await_count == consume.await_count == 2


def _agent_choice(pages):
    """One page-agent reply: a bare choose tool call naming the given pages."""
    return LLMResult(
        content="",
        finish_reason="tool_calls",
        model="fake-model",
        input_tokens=10,
        output_tokens=5,
        request_id="req-agent",
        tool_calls=[{
            "id": "call-choose",
            "type": "function",
            "function": {"name": "choose",
                         "arguments": json.dumps({"pages": {"目标字段": pages}}, ensure_ascii=False)},
        }],
    )


def _big_text_pages(count=200):
    return [SourcePage(page_no=number, modality="text",
                       text="无关正文" * 230 + "页" * number)
            for number in range(1, count + 1)]


def _recording_parse(monkeypatch):
    """Record the params of every real parse attempt without changing behavior."""
    real_parse = extract_service._parse_for_extract
    seen = []

    async def recording_parse(file_path, params, request_gate, deadline, stage):
        seen.append(dict(params))
        return await real_parse(file_path, params, request_gate, deadline, stage)

    monkeypatch.setattr(extract_service, "_parse_for_extract", recording_parse)
    return seen


def _value_page():
    return {"pages": [{"page_no": 1, "blocks": [
        {"id": "p1-b1", "type": "text", "text": "目标字段数值", "reading_order": 1}]}]}


@pytest.mark.asyncio
async def test_oversized_pdf_parses_only_agent_chosen_pages(monkeypatch):
    _over_budget_settings(monkeypatch)
    parse_pages = [
        {"page_no": number, "blocks": [
            {"id": f"p{number}-b1", "type": "text",
             "text": "目标字段数值" if number == 4 else "无关内容", "reading_order": 1},
        ]}
        for number in (3, 4, 5)
    ]
    schema = {"type": "object", "properties": {
        "目标字段": {"type": "string"}, "缺失字段": {"type": ["string", "null"]}},
        "required": ["目标字段"], "additionalProperties": False}
    _patch_env(monkeypatch, parse_row=_parse_row({
        "pages": parse_pages,
        "engine": {"source_routing": {"mode": "fill"}},
    }), llm_responses=[
        _agent_choice("4"),
        _task_result({"目标字段": "数值", "缺失字段": None}, block_id="p4-b1"),
    ])
    monkeypatch.setattr(extract_service, "read_source_pages",
                        AsyncMock(return_value=_big_text_pages()))
    seen = _recording_parse(monkeypatch)
    job = _job(schema=schema)
    job["execution_spec"]["effective_params"]["cite_sources"] = False
    await extract_service.handle_extract_job(job)
    payload, engine = _committed_ok()
    assert payload == {"目标字段": "数值", "缺失字段": None}
    assert [params.get("page_ranges") for params in seen] == ["1-5"]
    assert engine["routing"]["mode"] == "fill"
    # 智能体的用量和抽取的用量一起计入任务。
    assert [call["unit"] for call in engine["usage"]["calls"]] == ["page-agent", "doc"]
    agent_trace = engine["routing"]["page_agent"]
    assert agent_trace["status"] == "completed"
    assert agent_trace["chosen_pages"] == "4"
    assert agent_trace["parsed_pages"] == "1-5"
    # 只解析了智能体选的页：即使选中的块都读过，空字段也不能说成全文已读。
    assert engine["routing"]["context"]["coverage"] == "partial"
    read_state = engine["routing"]["context"]["read_state"]
    assert read_state["缺失字段"]["coverage"] != "full"
    assert read_state["目标字段"]["coverage"] != "full"


@pytest.mark.asyncio
async def test_page_agent_failure_falls_back_to_whole_parse(monkeypatch):
    _over_budget_settings(monkeypatch)
    schema = {"type": "object", "properties": {"目标字段": {"type": "string"}},
              "required": ["目标字段"], "additionalProperties": False}
    _patch_env(monkeypatch, parse_row=_parse_row(_value_page()),
               llm_responses=[_task_result({"目标字段": "数值"}, block_id="p1-b1")])
    monkeypatch.setattr(extract_service, "read_source_pages",
                        AsyncMock(return_value=_big_text_pages()))
    monkeypatch.setattr(extract_service, "choose_source_pages", AsyncMock(side_effect=PageAgentError(
        "no_pages_chosen", {"version": "source-page-agent-v1", "status": "failed",
                            "reason": "no_pages_chosen", "total_pages": 200,
                            "turns": 2, "searches": 1})))
    seen = _recording_parse(monkeypatch)
    await extract_service.handle_extract_job(_job(schema=schema))
    payload, engine = _committed_ok()
    assert payload == {"目标字段": "数值"}
    assert [params.get("page_ranges") for params in seen] == [None]
    agent_trace = engine["routing"]["page_agent"]
    assert agent_trace["status"] == "failed"
    assert agent_trace["reason"] == "no_pages_chosen"


@pytest.mark.asyncio
async def test_ranged_parse_failure_falls_back_to_whole_parse(monkeypatch):
    _over_budget_settings(monkeypatch)
    schema = {"type": "object", "properties": {"目标字段": {"type": "string"}},
              "required": ["目标字段"], "additionalProperties": False}
    _patch_env(monkeypatch, parse_row=_parse_row(_value_page()),
               llm_responses=[_agent_choice("4"),
                              _task_result({"目标字段": "数值"}, block_id="p1-b1")])
    monkeypatch.setattr(extract_service, "read_source_pages",
                        AsyncMock(return_value=_big_text_pages()))
    real_binding = extract_service.ensure_parse_binding
    binding_params = []

    async def flaky_binding(job, document, **kwargs):
        params = dict(kwargs.get("parse_params") or {})
        binding_params.append(params)
        if params.get("page_ranges"):
            raise extract_service.ExtractFailure("parse_result_unavailable", "fake mineru failure")
        return await real_binding(job, document, **kwargs)

    monkeypatch.setattr(extract_service, "ensure_parse_binding", flaky_binding)
    await extract_service.handle_extract_job(_job(schema=schema))
    payload, engine = _committed_ok()
    assert payload == {"目标字段": "数值"}
    assert [params.get("page_ranges") for params in binding_params] == ["1-5", None]
    agent_trace = engine["routing"]["page_agent"]
    assert agent_trace["status"] == "failed"
    assert agent_trace["reason"] == "parse_failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["fits", "user_page_ranges", "unreadable_text_layer"])
async def test_page_agent_stays_off_for_fitting_user_ranged_or_unreadable_documents(
    monkeypatch, case,
):
    _over_budget_settings(monkeypatch)
    schema = {"type": "object", "properties": {"目标字段": {"type": "string"}},
              "required": ["目标字段"], "additionalProperties": False}
    _patch_env(monkeypatch, parse_row=_parse_row(_value_page()),
               llm_responses=[_task_result({"目标字段": "数值"}, block_id="p1-b1")])
    chooser = AsyncMock()
    monkeypatch.setattr(extract_service, "choose_source_pages", chooser)
    if case == "fits":
        monkeypatch.setattr(extract_service, "read_source_pages",
                            AsyncMock(return_value=_big_text_pages(count=3)))
    elif case == "user_page_ranges":
        monkeypatch.setattr(extract_service, "read_source_pages",
                            AsyncMock(return_value=_big_text_pages()))
        # case "unreadable_text_layer" keeps _patch_env's raising read_source_pages.
    seen = _recording_parse(monkeypatch)
    job = _job(schema=schema)
    if case == "user_page_ranges":
        job["execution_spec"]["effective_params"]["parse"] = {"page_ranges": "2-3"}
    await extract_service.handle_extract_job(job)
    payload, engine = _committed_ok()
    assert payload == {"目标字段": "数值"}
    chooser.assert_not_awaited()
    assert "page_agent" not in engine["routing"]
    if case == "user_page_ranges":
        assert [params.get("page_ranges") for params in seen] == ["2-3"]
