import asyncio
import copy
import json

import pytest

from config.settings import settings
from services.context_queries import (
    ContextQueryPlanError,
    MAX_QUERY_BYTES,
    build_context_query_messages,
    plan_context_queries,
)
from services.extract_context import TaskContextError, build_task_context
from services.extract_provenance import fingerprint
from services.llm_invoke import LLMResult


def source(page_count=1, text="项目名称：测试文件", width=1):
    return {"engine": {"source_document_hash": "source-hash"}, "pages": [
        {"page_no": number, "blocks": [
            {"id": f"p{number}-b1", "type": "paragraph_title", "text": f"章节 {number}", "source": "native-text"},
            {"id": f"p{number}-b2", "type": "text", "text": text * width, "source": "native-text"}]
        } for number in range(1, page_count + 1)]}


def schema():
    return {"description": "依据本文抽取", "properties": {
        "project_name": {"type": "string"},
        "amount": {"type": "number", "description": "含税金额"}}}


def test_outline_keeps_available_unknown_text_and_excludes_visual_placeholders():
    parsed = source(text="应付款项与到期日期")
    parsed["pages"][0]["blocks"][1]["source"] = "unknown"
    parsed["pages"][0]["blocks"].extend([
        {"id": "p1-b3", "type": "equation", "source": "unknown", "latex": r"x^{2}"},
        {"id": "p1-b4", "type": "equation", "source": "unknown", "text": "unread-visual"},
    ])
    parsed["engine"]["image_placeholders"] = ["p1-b4"]
    messages, _ = build_context_query_messages(parsed, schema())
    lead = json.loads(messages[1]["content"])["document_outline"][0]["lead"]
    assert "应付款项与到期日期" in lead
    assert r"x^{2}" in lead
    assert "unread-visual" not in lead


def response(content=None, **kwargs):
    values = {"content": content or '{"project_name":["项目名称","标题"],"amount":["含税金额"]}',
              "finish_reason": "stop", "model": "test-model", "input_tokens": 123,
              "output_tokens": 45, "request_id": "req-1", "reasoning_tokens": 0}
    return LLMResult(**{**values, **kwargs})


async def gate(stage):
    assert stage == "context_query_plan"


@pytest.mark.asyncio
async def test_one_batched_call_preserves_schema_and_records_actual_request():
    parsed, fields = source(), schema()
    before = copy.deepcopy((parsed, fields))
    sent = []
    events = []

    async def request_gate(stage):
        events.append(stage)

    async def invoke(messages, **options):
        events.append("invoke")
        sent.append((messages, options))
        return response()

    queries, record = await plan_context_queries(parsed, fields, invoke=invoke,
        request_gate=request_gate, max_output_tokens=2000, timeout=10)
    assert events == ["context_query_plan", "invoke"]
    assert len(sent) == 1
    assert queries["project_name"] == ["项目名称", "标题"]
    messages, options = sent[0]
    payload = json.loads(messages[1]["content"])
    assert payload["fields"][0]["path"] == "amount"
    assert {field["path"] for field in payload["fields"]} == {"project_name", "amount"}
    assert payload["document_outline"][0]["page"] == 1
    assert record["prompt_sha256"] == fingerprint(messages)
    assert record["settings_sha256"] == fingerprint(options)
    assert record["request_sha256"] == fingerprint({"messages": messages, "settings": options})
    assert record["source_document_hash"] == "source-hash"
    assert record["input_tokens"] == 123 and record["output_tokens"] == 45
    assert record["seconds"] >= 0 and record["status"] == "completed"
    assert record["invoked"] is True
    assert record["queries_sha256"] == fingerprint(queries)
    assert record["queries_bytes"] <= MAX_QUERY_BYTES
    assert "query_overrides" not in record
    assert "测试文件" not in json.dumps(record, ensure_ascii=False)
    assert (parsed, fields) == before


def test_long_outline_covers_every_page_within_its_share_of_the_window(monkeypatch):
    monkeypatch.setattr(settings, "LLM_CONTEXT_WINDOW_TOKENS", 128000)
    messages, record = build_context_query_messages(source(200, text="这是文档导航正文。", width=400), schema())
    assert record["outline_pages"] == list(range(1, 201))
    assert 0 < record["outline_lead_scale"] < 1
    assert record["outline_omitted_pages"] == []
    assert len(record["outline_truncated_pages"]) == 200
    assert record["outline_tokens"] <= record["outline_target_tokens"] == 12800
    payload = json.loads(messages[1]["content"])
    assert len(payload["document_outline"]) == 200
    assert payload["document_outline"][0]["lead"]
    assert "outline_truncated_pages" not in payload


def test_short_outline_keeps_full_leads(monkeypatch):
    monkeypatch.setattr(settings, "LLM_CONTEXT_WINDOW_TOKENS", 128000)
    _, record = build_context_query_messages(source(20, text="这是文档导航正文。", width=400), schema())
    assert record["outline_lead_scale"] == 1


def test_headings_stay_for_every_page_when_they_exceed_the_share_but_fit_the_window(monkeypatch):
    monkeypatch.setattr(settings, "LLM_CONTEXT_WINDOW_TOKENS", 32000)
    messages, record = build_context_query_messages(source(400, text="这是文档导航正文。", width=400), schema())
    assert record["outline_tokens"] > record["outline_target_tokens"]
    assert record["outline_pages"] == list(range(1, 401))
    assert record["outline_lead_scale"] == 0
    assert record["outline_omitted_pages"] == []
    assert record["estimated_input_tokens"] <= 32000 * 0.9 - 4096
    outline = json.loads(messages[1]["content"])["document_outline"]
    assert outline[0]["headings"] == ["章节 1"] and outline[0]["lead"] == ""


def test_last_resort_keeps_leading_headings_and_records_omitted_pages(monkeypatch):
    monkeypatch.setattr(settings, "LLM_CONTEXT_WINDOW_TOKENS", 12000)
    messages, record = build_context_query_messages(source(1000, text="这是文档导航正文。", width=400), schema())
    assert record["outline_lead_scale"] == 0
    assert record["outline_pages"] == list(range(1, len(record["outline_pages"]) + 1))
    assert record["outline_omitted_pages"] == list(range(len(record["outline_pages"]) + 1, 1001))
    assert json.loads(messages[1]["content"])["document_outline"][0]["lead"] == ""


def test_prompt_that_cannot_fit_the_window_fails_before_invocation(monkeypatch):
    monkeypatch.setattr(settings, "LLM_CONTEXT_WINDOW_TOKENS", 32000)
    fields = schema()
    fields["description"] = "很长的要求" * 10000
    with pytest.raises(ContextQueryPlanError, match="query_plan_input_too_large") as caught:
        build_context_query_messages(source(), fields)
    assert caught.value.call_record["invoked"] is False
    assert caught.value.call_record["status"] == "input_rejected"


@pytest.mark.asyncio
async def test_query_json_bytes_are_bounded_before_returning_results():
    fields = {"properties": {f"field_{index}": {"type": "string"} for index in range(30)}}
    output = {key: ["长" * 80] for key in fields["properties"]}

    async def invoke(messages, **options):
        return response(json.dumps(output, ensure_ascii=False))

    with pytest.raises(ContextQueryPlanError, match="query_plan_output_too_large") as caught:
        await plan_context_queries(source(), fields, invoke=invoke, request_gate=gate,
                                   max_output_tokens=4000, timeout=10)
    assert caught.value.call_record["status"] == "response_rejected"
    assert caught.value.call_record["input_tokens"] == 123


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [
    '{"invented":["关键词"]}', '{"amount":[]}', '{"amount":[""]}',
    json.dumps({"amount": ["x" * 81]}), '{"amount":"字段值"}',
    '[]', 'null', '{"amount":["a\\nb"]}', '{"amount":[null]}',
    '{"amount":["a","b","c","d",null]}',
    json.dumps({"amount": ["a", "b", "c", "d", "x" * 81]}),
    '{"amount":["one"],"amount":["two"]}', 'not json',
])
async def test_invalid_model_queries_retain_billable_call_evidence(content):
    async def invoke(messages, **options):
        return response(content)

    with pytest.raises(ContextQueryPlanError) as caught:
        await plan_context_queries(source(), schema(), invoke=invoke, request_gate=gate,
                                   max_output_tokens=2000, timeout=10)
    record = caught.value.call_record
    assert record["input_tokens"] == 123 and record["output_tokens"] == 45
    assert record["status"] == "response_rejected"
    assert record["seconds"] >= 0


@pytest.mark.asyncio
async def test_real_six_term_plan_is_normalized_with_auditable_truncation():
    raw = {"trial_phase": ["试验分期", "I期", "II期", "III期", "IV期", "BE"]}
    fields = {"properties": {"trial_phase": {"type": "string"}}}

    async def invoke(messages, **options):
        return response(json.dumps(raw, ensure_ascii=False))

    queries, record = await plan_context_queries(source(), fields, invoke=invoke,
        request_gate=gate, max_output_tokens=2000, timeout=10)
    assert queries == {"trial_phase": ["试验分期", "I期", "II期", "III期"]}
    assert record["truncated_query_fields"] == ["trial_phase"]
    assert record["raw_queries_sha256"] == fingerprint(raw)
    assert record["queries_sha256"] == fingerprint(queries)
    assert record["status"] == "completed"


@pytest.mark.asyncio
async def test_query_deduplication_precedes_term_limit():
    raw = {"amount": ["总额", "金额", "总额", "金额", "总额", "合计"]}

    async def invoke(messages, **options):
        return response(json.dumps(raw, ensure_ascii=False))

    queries, record = await plan_context_queries(source(), schema(), invoke=invoke,
        request_gate=gate, max_output_tokens=2000, timeout=10)
    assert queries == {"amount": ["总额", "金额", "合计"]}
    assert record["truncated_query_fields"] == []


@pytest.mark.asyncio
async def test_empty_query_object_is_valid_no_expansion_result():
    async def invoke(messages, **options):
        return response("{}")

    queries, record = await plan_context_queries(source(), schema(), invoke=invoke,
        request_gate=gate, max_output_tokens=2000, timeout=10)
    assert queries == {}
    assert record["planned_fields"] == 0
    assert record["status"] == "completed"
    assert record["input_tokens"] == 123
    assert record["raw_queries_sha256"] == fingerprint({})


@pytest.mark.asyncio
@pytest.mark.parametrize("attributes,reason", [
    ({"finish_reason": "length"}, "query_plan_incomplete"),
    ({"finish_reason": None}, "query_plan_incomplete"),
    ({"refusal": "cannot process"}, "query_plan_refused"),
    ({"content_invalid": True}, "query_plan_invalid_content"),
])
async def test_non_success_completions_are_explicit(attributes, reason):
    async def invoke(messages, **options):
        return response(**attributes)

    with pytest.raises(ContextQueryPlanError, match=reason) as caught:
        await plan_context_queries(source(), schema(), invoke=invoke, request_gate=gate,
                                   max_output_tokens=2000, timeout=10)
    assert caught.value.call_record["invoked"] is True


@pytest.mark.asyncio
async def test_gate_failure_is_preserved_and_never_calls_model():
    error = RuntimeError("claim_lost")

    async def reject(stage):
        raise error

    async def invoke(*args, **kwargs):
        pytest.fail("request gate must run first")

    with pytest.raises(RuntimeError) as caught:
        await plan_context_queries(source(), schema(), invoke=invoke, request_gate=reject,
                                   max_output_tokens=2000, timeout=10)
    assert caught.value is error


@pytest.mark.asyncio
async def test_transport_failure_redacts_error_and_records_unknown_usage():
    async def invoke(*args, **kwargs):
        raise RuntimeError("secret-api-key=real-secret")

    with pytest.raises(ContextQueryPlanError) as caught:
        await plan_context_queries(source(), schema(), invoke=invoke, request_gate=gate,
                                   max_output_tokens=2000, timeout=10)
    record = caught.value.call_record
    assert record["status"] == "request_failed"
    assert record["input_tokens"] is None and record["output_tokens"] is None
    assert "real-secret" not in str(caught.value) + json.dumps(record)


@pytest.mark.asyncio
async def test_timeout_is_bounded_and_cancel_preserves_control_flow():
    async def slow(*args, **kwargs):
        await asyncio.sleep(10)

    with pytest.raises(ContextQueryPlanError, match="query_plan_request_failed") as caught:
        await plan_context_queries(source(), schema(), invoke=slow, request_gate=gate,
                                   max_output_tokens=2000, timeout=0.001)
    assert caught.value.call_record["failure_type"] == "TimeoutError"

    async def cancel(*args, **kwargs):
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError) as caught:
        await plan_context_queries(source(), schema(), invoke=cancel, request_gate=gate,
                                   max_output_tokens=2000, timeout=10)
    assert caught.value.call_record["status"] == "cancelled"


def test_query_overrides_extend_candidates_with_or_phrases_and_preserve_schema():
    parsed = source(4, text="无关正文")
    parsed["pages"][2]["blocks"][1]["text"] = "主要疗效指标如下"
    fields = {"properties": {"primary_endpoint": {"type": "string"}}}
    before = copy.deepcopy(fields)

    def render(page):
        return "\n".join(f"[{block['id']}] {block['text']}" for block in page['blocks'])

    _, baseline = build_task_context(parsed, fields, budget_tokens=1000,
                                    render_page=render, estimate_tokens=len)
    _, candidate = build_task_context(parsed, fields, budget_tokens=1000,
        render_page=render, estimate_tokens=len, query_overrides={"primary_endpoint": ["主要疗效指标", "主要终点"]})
    assert baseline["field_candidates"]["primary_endpoint"]["pages"] == []
    assert candidate["field_candidates"]["primary_endpoint"]["pages"] == [3]
    assert candidate["query_overrides"]["primary_endpoint"] == ["主要疗效指标", "主要终点"]
    assert "主要终点" in candidate["field_queries"]["primary_endpoint"]
    assert fields == before
    with pytest.raises(TaskContextError, match="query_plan_unknown_field"):
        build_task_context(parsed, fields, budget_tokens=1000, render_page=render,
                           estimate_tokens=len, query_overrides={"unknown": ["值"]})
