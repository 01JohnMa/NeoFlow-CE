import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from services import context_queries, extract_service
from services.evidence import public_task_evidence
from tests.services.test_extract_service import (
    _committed_ok,
    _job,
    _llm_result,
    _parse_row,
    _patch_env,
)


def _task_job(schema):
    job = _job(schema=schema)
    job["execution_spec"]["effective_params"]["context_policy"] = "task-context-v2"
    return job


def _proof(block_id, quote, *, context=()):
    return {"state": "supported", "reason": None,
            "supports": [{"block_id": block_id, "quote": quote}], "context": list(context)}


def _no_support():
    return {"state": "no_support", "reason": None, "supports": [], "context": []}


def _draft(data, evidence):
    return _llm_result(json.dumps({"data": data, "evidence": evidence}, ensure_ascii=False))


def _cite(items):
    return _llm_result(json.dumps({"items": items}, ensure_ascii=False))


# A cite call that fails keeps the pre-cite reread flow intact in older reread tests.
_CITE_FAILED = _llm_result("not json")


def _full_window(monkeypatch):
    monkeypatch.setattr(extract_service.settings, "EXTRACT_THINKING", "disabled")
    monkeypatch.setattr(extract_service.settings, "LLM_CONTEXT_WINDOW_TOKENS", 128000)
    monkeypatch.setattr(extract_service.settings, "LLM_MAX_OUTPUT_TOKENS", 8000)


def _owner_source():
    return {"pages": [{"page_no": 1, "blocks": [
        {"id": "p1-b1", "type": "text", "text": "owner Alice", "reading_order": 1},
    ]}]}


def _owner_schema(unverified_type):
    return {"type": "object", "properties": {
        "owner": {"type": "string"}, "unverified": {"type": unverified_type},
    }, "required": ["owner"], "additionalProperties": False}


@pytest.mark.asyncio
async def test_short_job_commits_caller_data_and_compact_same_renderer_proof(monkeypatch):
    _full_window(monkeypatch)
    table = "Name\tStrength\nAlpha\t2 mg\nBeta\t5 mg"
    pages = [
        {"page_no": 1, "blocks": [
            {"id": "p1-b1", "type": "header", "text": "Company Acme", "reading_order": 1},
            {"id": "p1-b2", "type": "table", "table_html": table, "reading_order": 2},
        ]},
        {"page_no": 2, "blocks": [
            {"id": "p2-b1", "type": "header", "text": "Company Acme", "reading_order": 1},
            {"id": "p2-b2", "type": "text", "text": "End of report", "reading_order": 2},
        ]},
    ]
    schema = {"type": "object", "properties": {
        "__evidence__": {"type": "string"},
        "products": {"type": "array", "items": {"type": "object", "properties": {
            "name": {"type": "string"}, "strength": {"type": "string"},
        }, "required": ["name", "strength"], "additionalProperties": False}},
    }, "required": ["__evidence__", "products"], "additionalProperties": False}
    expected = {"__evidence__": "Acme", "products": [{"name": "Beta", "strength": "5 mg"}]}
    evidence = {
        "/__evidence__": _proof("p1-b1", "Company Acme"),
        "/products/0/name": _proof("p1-b2", "Beta"),
        "/products/0/strength": _proof("p1-b2", "Beta 5mg", context=[
            {"block_id": "p1-b2", "quote": "Name Strength"},
        ]),
    }
    _patch_env(monkeypatch, parse_row=_parse_row({"pages": pages}), llm_responses=[_draft(expected, evidence)])
    await extract_service.handle_extract_job(_task_job(schema))
    payload, engine = _committed_ok()

    assert payload == expected
    assert extract_service.invoke_llm.await_count == 1
    prompt = extract_service.invoke_llm.await_args_list[0].args[0][1]["content"]
    assert "## 原文导航" not in prompt
    source = prompt.split("## 原文\n", 1)[1]
    assert source.count("Company Acme") == 1
    assert "[p2-b1" not in source
    assert table in source
    proof = engine["evidence_by_path"]
    assert engine["evidence_by_path_format"] == "json_pointer_task_v1"
    assert proof["/__evidence__"]["supports"] == [{"page_no": 1, "block_id": "p1-b1", "start": 0, "end": 12}]
    row_start = table.index("Beta")
    assert proof["/products/0/strength"]["supports"] == [{"page_no": 1, "block_id": "p1-b2", "start": row_start, "end": len(table)}]
    assert proof["/products/0/strength"]["context"] == [{"page_no": 1, "block_id": "p1-b2", "start": 0, "end": 13}]
    assert "quote" not in json.dumps(proof)
    assert engine["routing"]["context"]["coverage"] == "full"
    assert engine["routing"]["context"]["reread"]["review_status"] == "skipped_no_issues"
    assert engine["routing"]["context"]["reread"]["fields"] == []
    assert engine["quality_input"]["selected_pages"] == [1, 2]
    runtime_engine = {key: value for key, value in engine.items() if key != "evidence_by_path"}
    assert len(json.dumps(runtime_engine, ensure_ascii=False).encode()) <= extract_service.ENGINE_MAX_BYTES


@pytest.mark.asyncio
async def test_wrong_reference_rereads_one_top_level_array_and_freezes_other_proof(monkeypatch):
    _full_window(monkeypatch)
    schema = {"type": "object", "properties": {
        "owner": {"type": "string"},
        "products": {"type": "array", "items": {"type": "object", "properties": {
            "name": {"type": "string"}, "strength": {"type": "string"},
        }, "required": ["name", "strength"], "additionalProperties": False}},
    }, "required": ["owner", "products"], "additionalProperties": False}
    source = _owner_source()
    source["pages"][0]["blocks"].append({"id": "p1-b2", "type": "table", "reading_order": 2,
                                          "table_html": "Product\tstrength\nBeta\t5 mg"})
    product = [{"name": "Beta", "strength": "5 mg"}]
    first = {"/owner": _proof("p1-b1", "Alice"),
             "/products/0/name": _proof("p1-b2", "Beta"),
             "/products/0/strength": _proof("p9-b9", "5 mg")}
    repair = {"/products/0/name": _proof("p1-b2", "Beta"),
              "/products/0/strength": _proof("p1-b2", "Beta 5mg"),
              "/owner": _proof("p1-b2", "Product")}
    _patch_env(monkeypatch, parse_row=_parse_row(source), llm_responses=[
        _draft({"owner": "Alice", "products": product}, first),
        _CITE_FAILED,
        _draft({"products": product}, repair),
    ])
    await extract_service.handle_extract_job(_task_job(schema))
    payload, engine = _committed_ok()

    assert payload == {"owner": "Alice", "products": product}
    assert extract_service.invoke_llm.await_count == 3
    prompt = extract_service.invoke_llm.await_args_list[2].args[0][1]["content"]
    repair_schema = json.loads(prompt.split("## Schema\n", 1)[1].split("\n\n## 抽取目标", 1)[0])
    assert set(repair_schema["properties"]) == {"products"}
    assert '"owner": "Alice"' in prompt
    draft = json.loads(prompt.split("待核对初稿\n", 1)[1].split("\n待核对疑点", 1)[0])
    assert draft["data"] == {"products": product}
    assert draft["evidence"]["/products/0/strength"] == first["/products/0/strength"]
    assert "/owner" not in draft["evidence"]
    assert engine["routing"]["context"]["reread"]["rounds"] == 1
    assert engine["routing"]["context"]["reread"]["fields"] == ["products"]
    assert engine["evidence_by_path"]["/owner"] == {
        "state": "supported", "reason": None,
        "supports": [{"page_no": 1, "block_id": "p1-b1", "start": 6, "end": 11}],
    }
    assert engine["evidence_by_path"]["/products/0/strength"]["supports"][0]["block_id"] == "p1-b2"
    assert [call["unit"] for call in engine["usage"]["calls"]] == ["doc", "evidence-cite", "task-reread"]


@pytest.mark.asyncio
async def test_reread_is_limited_by_the_window_not_a_fixed_cap(monkeypatch):
    _full_window(monkeypatch)
    schema = {"type": "object", "properties": {"owner": {"type": "string"}},
              "required": ["owner"], "additionalProperties": False}
    source = _owner_source()
    source["pages"].append({"page_no": 2, "blocks": [
        {"id": "p2-b1", "type": "text", "text": "padding text " * 12000, "reading_order": 1},
    ]})
    source["pages"].append({"page_no": 3, "blocks": [
        {"id": "p3-b1", "type": "text", "text": "Final page marker", "reading_order": 1},
    ]})
    assert extract_service.estimate_tokens(extract_service.render_document_source(source["pages"])) > 8000
    _patch_env(monkeypatch, parse_row=_parse_row(source), llm_responses=[
        _draft({"owner": "Alice"}, {"/owner": _proof("p9-b9", "Alice")}),
        _CITE_FAILED,
        _draft({"owner": "Alice"}, {"/owner": _proof("p1-b1", "Alice")}),
    ])
    await extract_service.handle_extract_job(_task_job(schema))
    _, engine = _committed_ok()

    assert extract_service.invoke_llm.await_count == 3
    prompt = extract_service.invoke_llm.await_args_list[2].args[0][1]["content"]
    assert "Final page marker" in prompt.split("## 原文\n", 1)[1]
    assert engine["routing"]["context"]["reread"]["selected_pages"] == [1, 2, 3]


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [False, True])
async def test_normal_job_distinguishes_no_support_from_unread_null(monkeypatch, partial):
    _full_window(monkeypatch)
    source = _owner_source()
    if partial:
        source["pages"].append({"page_no": 2, "blocks": [
            {"id": "p2-b1", "type": "paragraph_title", "text": "Other", "reading_order": 1},
            {"id": "p2-b2", "type": "text", "text": "z" * 100000, "reading_order": 2},
        ]})
        monkeypatch.setattr(extract_service.settings, "LLM_CONTEXT_WINDOW_TOKENS", 7000)
        monkeypatch.setattr(extract_service.settings, "LLM_MAX_OUTPUT_TOKENS", 256)
        monkeypatch.setattr(extract_service.settings, "EXTRACT_MIN_SOURCE_BUDGET_TOKENS", 0)
    planner = AsyncMock(return_value=({}, {"status": "completed", "input_tokens": 0, "output_tokens": 0}))
    monkeypatch.setattr(context_queries, "plan_context_queries", planner)
    responses = [_draft(
        {"owner": "Alice", "unverified": None},
        {"/owner": _proof("p1-b1", "Alice"), "/unverified": _no_support()},
    )]
    _patch_env(monkeypatch, parse_row=_parse_row(source), llm_responses=responses)
    await extract_service.handle_extract_job(_task_job(_owner_schema(["string", "null"])))
    payload, engine = _committed_ok()

    assert payload == {"owner": "Alice", "unverified": None}
    assert extract_service.invoke_llm.await_count == 1
    assert engine["evidence_by_path"]["/unverified"] == {
        "state": "unresolved" if partial else "no_support", "reason": "not_read" if partial else None,
    }
    context = engine["routing"]["context"]
    assert context["coverage"] == ("partial" if partial else "full")
    assert context["reread"]["rounds"] == 0
    if partial:
        planner.assert_awaited_once()
        assert context["reread"]["review_status"] == "skipped_no_issues"
        assert context["read_state"]["unverified"]["coverage"] == "not_read"
        assert engine["routing"]["selected_pages"] == [1]
    else:
        planner.assert_not_awaited()
        assert context["read_state"]["unverified"] == {"coverage": "full"}


@pytest.mark.asyncio
async def test_unrelated_quote_numbers_do_not_trigger_reread(monkeypatch):
    _full_window(monkeypatch)
    source = {"pages": [{"page_no": 1, "blocks": [
        {"id": "p1-b1", "type": "text", "text": "Product Widget, batch 12", "reading_order": 1},
    ]}]}
    schema = {"type": "object", "properties": {"product": {"type": "string"}},
              "required": ["product"], "additionalProperties": False}
    _patch_env(monkeypatch, parse_row=_parse_row(source), llm_responses=[
        _draft({"product": "Widget"}, {"/product": _proof("p1-b1", "Widget, batch 12")}),
    ])

    await extract_service.handle_extract_job(_task_job(schema))
    payload, engine = _committed_ok()

    assert payload == {"product": "Widget"}
    assert extract_service.invoke_llm.await_count == 1
    assert engine["routing"]["context"]["reread"]["review_status"] == "skipped_no_issues"


@pytest.mark.asyncio
async def test_unchanged_reviewed_value_keeps_its_verified_source_when_new_quote_fails(monkeypatch):
    _full_window(monkeypatch)
    source = {"pages": [{"page_no": 1, "blocks": [
        {"id": "p1-b1", "type": "text", "text": "Product Widget, batch 12", "reading_order": 1},
    ]}]}
    schema = {"type": "object", "properties": {"product": {"type": "object", "properties": {
        "name": {"type": "string"}, "batch": {"type": "string"},
    }, "additionalProperties": False}}, "additionalProperties": False}
    value = {"product": {"name": "Widget", "batch": "12"}}
    _patch_env(monkeypatch, parse_row=_parse_row(source), llm_responses=[
        _draft(value, {"/product/name": _proof("p1-b1", "Widget, batch 12"),
                       "/product/batch": _proof("p9-b9", "12")}),
        _CITE_FAILED,
        _draft(value, {"/product/name": _proof("p9-b9", "Widget"),
                       "/product/batch": _proof("p1-b1", "12")}),
    ])

    await extract_service.handle_extract_job(_task_job(schema))
    payload, engine = _committed_ok()

    assert payload == value
    assert extract_service.invoke_llm.await_count == 3
    assert engine["routing"]["context"]["reread"]["preserved_proof_count"] == 1
    assert engine["evidence_by_path"]["/product/name"] == {
        "state": "supported", "reason": None,
        "supports": [{"page_no": 1, "block_id": "p1-b1", "start": 8, "end": 24}],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["conflict", "ambiguous"])
async def test_verbatim_normalization_preserves_reread_conflict(monkeypatch, reason):
    _full_window(monkeypatch)
    source = {"pages": [{"page_no": 1, "blocks": [
        {"id": "p1-b1", "type": "text", "text": "Product Widget, batch 12", "reading_order": 1},
    ]}]}
    schema = {"type": "object", "properties": {
        "product": {"type": "string", "x-neoflow-verbatim": True},
    }, "additionalProperties": False}
    disputed = {**_proof("p1-b1", "Widget, batch 12"), "state": "unresolved", "reason": reason}
    _patch_env(monkeypatch, parse_row=_parse_row(source), llm_responses=[
        _draft({"product": "Widget"}, {"/product": _proof("p9-b9", "Widget")}),
        _CITE_FAILED,
        _draft({"product": "Widget."}, {"/product": disputed}),
    ])

    await extract_service.handle_extract_job(_task_job(schema))
    payload, engine = _committed_ok()

    assert payload == {}
    assert engine["evidence_by_path"]["/product"]["reason"] == reason
    assert "preserved_proof_count" not in engine["routing"]["context"]["reread"]


@pytest.mark.asyncio
@pytest.mark.parametrize("nullable", [False, True])
async def test_still_unsupported_value_is_omitted_or_null_with_its_reason(monkeypatch, nullable):
    _full_window(monkeypatch)
    source = _owner_source()
    source["pages"][0]["blocks"][0]["text"] += " unverified 未注明"
    first = {"/owner": _proof("p1-b1", "Alice"), "/unverified": _proof("p9-b9", "invented")}
    repair = {"/unverified": _proof("p9-b9", "invented")}
    _patch_env(monkeypatch, parse_row=_parse_row(source), llm_responses=[
        _draft({"owner": "Alice", "unverified": "invented"}, first),
        _CITE_FAILED,
        _draft({"unverified": "invented"}, repair),
    ])
    schema = _owner_schema(["string", "null"] if nullable else "string")
    await extract_service.handle_extract_job(_task_job(schema))
    payload, engine = _committed_ok()

    assert payload == ({"owner": "Alice", "unverified": None} if nullable else {"owner": "Alice"})
    assert extract_service.invoke_llm.await_count == 3
    assert engine["routing"]["context"]["reread"]["rounds"] == 1
    assert engine["evidence_by_path"]["/unverified"] == {"state": "unresolved", "reason": "insufficient"}


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["claim_lost", "deadline_exceeded"])
async def test_reread_window_loss_fails_the_job_without_a_success_commit(monkeypatch, failure):
    _full_window(monkeypatch)
    source = _owner_source()
    source["pages"][0]["blocks"][0]["text"] += " unverified 未注明"
    _patch_env(monkeypatch, parse_row=_parse_row(source), llm_responses=[_draft(
        {"owner": "Alice", "unverified": "invented"},
        {"/owner": _proof("p1-b1", "Alice"), "/unverified": _proof("p9-b9", "invented")},
    )])
    control = {"expired": False}
    original_heartbeat = extract_service._heartbeat_until
    original_remaining = extract_service._remaining_seconds

    def heartbeat(stop, lost, **kwargs):
        control["lost"] = lost
        return original_heartbeat(stop, lost, **kwargs)

    async def consume(*args):
        if extract_service.invoke_llm.await_count == 1:
            if failure == "claim_lost":
                control["lost"].set()
            else:
                control["expired"] = True
        return {"allowed": True, "requests_used": None}

    monkeypatch.setattr(extract_service, "_heartbeat_until", heartbeat)
    monkeypatch.setattr(extract_service, "_remaining_seconds", lambda deadline: 0 if control["expired"] else original_remaining(deadline))
    monkeypatch.setattr(extract_service, "consume_extract_request", AsyncMock(side_effect=consume))
    result = await extract_service.handle_extract_job(_task_job(_owner_schema(["string", "null"])))

    assert result is None
    assert extract_service.invoke_llm.await_count == 1
    commits = extract_service.commit_extract_job.await_args_list
    assert len(commits) == 1
    assert commits[0].args[3] == "failed"
    assert failure in commits[0].kwargs["error"]
    assert "extract_data" not in commits[0].kwargs


@pytest.mark.asyncio
async def test_review_explicit_null_clears_only_the_returned_optional_field(monkeypatch):
    _full_window(monkeypatch)
    source = _owner_source()
    source["pages"][0]["blocks"][0]["text"] += " contact 未注明"
    schema = {"type": "object", "properties": {
        "owner": {"type": "string"}, "contact": {"type": "string"},
    }, "required": ["owner"], "additionalProperties": False}
    _patch_env(monkeypatch, parse_row=_parse_row(source), llm_responses=[
        _draft({"owner": "Alice", "contact": "Alice"}, {
            "/owner": _proof("p1-b1", "Alice"), "/contact": _proof("p9-b9", "Alice"),
        }),
        _CITE_FAILED,
        _draft({"contact": None}, {"/contact": _no_support()}),
    ])

    await extract_service.handle_extract_job(_task_job(schema))
    payload, engine = _committed_ok()

    assert payload == {"owner": "Alice"}
    assert engine["evidence_by_path"]["/contact"] == {"state": "unresolved", "reason": "insufficient"}
    assert engine["routing"]["context"]["reread"]["preserved_values"] == ["contact"]
    assert engine["evidence_by_path"]["/owner"]["state"] == "supported"


@pytest.mark.asyncio
async def test_review_cannot_clear_a_required_nonnullable_field_and_return_the_old_value(monkeypatch):
    _full_window(monkeypatch)
    schema = {"type": "object", "properties": {"owner": {"type": "string"}},
              "required": ["owner"], "additionalProperties": False}
    _patch_env(monkeypatch, parse_row=_parse_row(_owner_source()), llm_responses=[
        _draft({"owner": "Alice"}, {"/owner": _proof("p9-b9", "Alice")}),
        _CITE_FAILED,
        _draft({"owner": None}, {"/owner": _no_support()}),
    ])

    await extract_service.handle_extract_job(_task_job(schema))

    call = extract_service.commit_extract_job.await_args
    assert call.args[3] == "failed"
    assert "final_validation_failed" in call.kwargs["error"]


@pytest.mark.asyncio
async def test_absent_optional_product_attributes_preserve_supported_products(monkeypatch):
    _full_window(monkeypatch)
    source = {"pages": [{"page_no": 1, "blocks": [
        {"id": "p1-b1", "type": "table", "text": "Drug A 40mg/ml and 20mg/ml", "reading_order": 1},
    ]}]}
    schema = {"type": "object", "properties": {"products": {"type": "array", "items": {
        "type": "object", "properties": {"name": {"type": "string"}, "strength": {"type": "string"},
                                            "manufacturer": {"type": "string"}},
        "additionalProperties": False,
    }}}, "additionalProperties": False}
    products = [{"name": "Drug A", "strength": "40mg/ml"}, {"name": "Drug A", "strength": "20mg/ml"}]
    proof = {f"/products/{i}/{key}": _proof("p1-b1", value)
             for i, product in enumerate(products) for key, value in product.items()}
    _patch_env(monkeypatch, parse_row=_parse_row(source), llm_responses=[_draft({"products": products}, proof)])

    await extract_service.handle_extract_job(_task_job(schema))
    payload, engine = _committed_ok()

    assert payload == {"products": products}
    assert extract_service.invoke_llm.await_count == 1
    assert engine["evidence_by_path"]["/products/1/strength"]["state"] == "supported"
    # 缺失的可选属性没有模型来源：程序补 no_support（读全时即确认原文无依据）
    assert engine["evidence_by_path"]["/products/1/manufacturer"] == {
        "state": "no_support", "reason": None}


@pytest.mark.asyncio
@pytest.mark.parametrize(("description", "expected"), [
    ("计划结束日期", "2031-12"),
    ("计划结束日期；输出 YYYY-MM-DD。原文只有年-月时取该月最后一天。", "2031-12-31"),
])
async def test_filled_day_keeps_source_precision_without_another_call_unless_the_field_sets_a_rule(
        monkeypatch, description, expected):
    _full_window(monkeypatch)
    text = "owner Alice。预计在 2031年 12 月末例受试者完成末次访视。"
    source = {"pages": [{"page_no": 31, "blocks": [{"id": "p31-b5", "type": "text", "text": text, "reading_order": 1}]}]}
    schema = {"type": "object", "properties": {
        "owner": {"type": "string"},
        "end_date": {"type": "string", "format": "date", "description": description},
    }, "required": ["owner"], "additionalProperties": False}
    # 默认引用形态：只给块编号，平台按值定位；截成年月后重新定位到「2031年 12 月」
    block_only = {"state": "supported", "reason": None, "supports": [{"block_id": "p31-b5"}], "context": []}
    evidence = {"/owner": _proof("p31-b5", "owner Alice"), "/end_date": block_only}
    _patch_env(monkeypatch, parse_row=_parse_row(source), llm_responses=[
        _draft({"owner": "Alice", "end_date": "2031-12-31"}, evidence),
    ])
    await extract_service.handle_extract_job(_task_job(schema))
    payload, engine = _committed_ok()

    assert extract_service.invoke_llm.await_count == 1
    assert payload == {"owner": "Alice", "end_date": expected}
    assert engine["evidence_by_path"]["/end_date"]["state"] == "supported"
    context = engine["routing"]["context"]
    if expected == "2031-12":
        assert context["date_precision_from_source"] == ["/end_date"]
        [support] = engine["evidence_by_path"]["/end_date"]["supports"]
        assert "granularity" not in support and text[support["start"]:support["end"]] == "2031年 12 月"
    else:
        assert "date_precision_from_source" not in context


@pytest.mark.asyncio
async def test_month_precision_dates_from_the_model_pass_final_validation(monkeypatch):
    _full_window(monkeypatch)
    text = "owner Alice。预计在 2031年 12 月末例受试者完成末次访视。"
    source = {"pages": [{"page_no": 31, "blocks": [{"id": "p31-b5", "type": "text", "text": text, "reading_order": 1}]}]}
    schema = {"type": "object", "properties": {
        "owner": {"type": "string"},
        "end_date": {"type": "string", "format": "date", "description": "计划结束日期"},
    }, "required": ["owner"], "additionalProperties": False}
    evidence = {"/owner": _proof("p31-b5", "owner Alice"), "/end_date": _proof("p31-b5", "预计在 2031年 12 月")}
    _patch_env(monkeypatch, parse_row=_parse_row(source), llm_responses=[
        _draft({"owner": "Alice", "end_date": "2031-12"}, evidence),
    ])
    await extract_service.handle_extract_job(_task_job(schema))
    payload, engine = _committed_ok()

    assert extract_service.invoke_llm.await_count == 1
    assert payload == {"owner": "Alice", "end_date": "2031-12"}
    assert engine["evidence_by_path"]["/end_date"]["state"] == "supported"
    assert "date_precision_from_source" not in engine["routing"]["context"]


@pytest.mark.asyncio
async def test_per_page_runs_each_page_as_a_one_page_document(monkeypatch):
    _full_window(monkeypatch)
    schema = {"type": "object", "properties": {"owner": {"type": "string"}}, "additionalProperties": False}
    pages = [
        {"page_no": 1, "blocks": [{"id": "p1-b1", "type": "text", "text": "owner Alice", "reading_order": 1}]},
        {"page_no": 2, "blocks": []},
        {"page_no": 3, "blocks": [{"id": "p3-b1", "type": "text", "text": "owner Carol", "reading_order": 1}]},
    ]
    job = _task_job(schema)
    job["execution_spec"]["effective_params"]["target"] = "per_page"
    _patch_env(monkeypatch, parse_row=_parse_row({"pages": pages}), llm_responses=[
        _draft({"owner": "Alice"}, {"/owner": _proof("p1-b1", "owner Alice")}),
        _draft({"owner": "Carol"}, {"/owner": _proof("p3-b1", "owner Carol")}),
    ])

    await extract_service.handle_extract_job(job)

    data, engine = _committed_ok()
    # 空白页不调用模型，仍按页序占一个实例。
    assert data == [{"owner": "Alice"}, {}, {"owner": "Carol"}]
    assert extract_service.invoke_llm.await_count == 2
    call_ids = [call.kwargs["logical_call_id"] for call in extract_service.invoke_llm.await_args_list]
    assert len(set(call_ids)) == 2 and "p1-doc" in call_ids[0] and "p3-doc" in call_ids[1]
    assert engine["target"] == "per_page" and engine["evidence_by_path_format"] == "json_pointer_task_v1"
    proof = engine["evidence_by_path"]
    assert proof["/0/owner"]["supports"][0]["block_id"] == "p1-b1"
    assert proof["/1/owner"] == {"state": "unresolved", "reason": "insufficient"}
    assert proof["/2/owner"]["supports"][0]["block_id"] == "p3-b1"
    assert engine["routing"]["mode"] == "per_page"
    assert engine["routing"]["selected_pages"] == [1, 2, 3]
    assert engine["routing"]["context"]["blank_pages"] == "2"
    assert engine["quality_input"]["selected_pages"] == [1, 2, 3]


_LIST_SCHEMA = {"type": "object", "additionalProperties": False, "properties": {
    "name": {"type": "string"},
    "requirements": {"type": "array", "items": {"type": "string"}},
}}
_LIST_SOURCE = {"pages": [{"page_no": 1, "blocks": [
    {"id": "p1-b1", "type": "text", "text": "项目名称：示例研究", "reading_order": 1},
    {"id": "p1-b2", "type": "text", "text": "入选标准：年龄≥18岁。排除标准：既往接受过同类药物治疗。", "reading_order": 2},
]}]}
_REQUIREMENTS = ["年龄≥18岁", "既往接受过同类药物治疗"]


def _list_draft(cited_blocks):
    return _draft({"name": "示例研究", "requirements": _REQUIREMENTS}, {
        "/name": _proof("p1-b1", "示例研究"),
        **{f"/requirements/{index}": _proof(block, value)
           for index, (block, value) in enumerate(zip(cited_blocks, _REQUIREMENTS))},
    })


def _located_requirements():
    return {f"/requirements/{index}": _proof("p1-b2", value) for index, value in enumerate(_REQUIREMENTS)}


def _prompt(index):
    return extract_service.invoke_llm.await_args_list[index].args[0][1]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("cited_blocks", "kept", "removed"), [
    (["p9-b9", "p9-b9"], [], 2),
    (["p1-b2", "p9-b9"], ["年龄≥18岁"], 1),
])
async def test_reread_omitting_the_suspected_array_is_asked_again_then_reported_unresolved(
    monkeypatch, cited_blocks, kept, removed):
    """A reread that leaves out a suspected array is no verdict: ask once more, then report what was removed."""
    _full_window(monkeypatch)
    _patch_env(monkeypatch, parse_row=_parse_row(_LIST_SOURCE), llm_responses=[
        _list_draft(cited_blocks), _CITE_FAILED, _draft({}, {}), _draft({}, {}),
    ])

    await extract_service.handle_extract_job(_task_job(_LIST_SCHEMA))

    payload, engine = _committed_ok()
    assert payload == {"name": "示例研究", "requirements": kept}
    assert extract_service.invoke_llm.await_count == 4
    assert "不得省略" in _prompt(2)
    asked = json.loads(_prompt(3).split("待修问题\n", 1)[1].split("\n\n## 原文", 1)[0])
    assert [item["json_path"] for item in asked] == ["$.requirements"]
    reread = engine["routing"]["context"]["reread"]
    assert reread["suspected_fields"] == ["requirements"]
    assert reread["review_status"] == "not_completed"
    assert reread["stop_reason"] == "review_incomplete"
    assert reread["omitted_fields"] == ["requirements"]
    assert reread["suspect_causes"] == {"requirements": {"reference_not_found": removed}}
    assert engine["evidence_by_path"]["/requirements"] == {
        "state": "unresolved", "reason": "insufficient", "removed_members": removed}


@pytest.mark.asyncio
async def test_reread_that_omits_then_returns_the_array_with_sources_keeps_every_member(monkeypatch):
    _full_window(monkeypatch)
    _patch_env(monkeypatch, parse_row=_parse_row(_LIST_SOURCE), llm_responses=[
        _list_draft(["p9-b9", "p9-b9"]), _CITE_FAILED, _draft({}, {}),
        _draft({"requirements": _REQUIREMENTS}, _located_requirements()),
    ])

    await extract_service.handle_extract_job(_task_job(_LIST_SCHEMA))

    payload, engine = _committed_ok()
    assert payload == {"name": "示例研究", "requirements": _REQUIREMENTS}
    assert extract_service.invoke_llm.await_count == 4
    assert engine["evidence_by_path"]["/requirements/1"]["supports"][0]["block_id"] == "p1-b2"
    assert "/requirements" not in engine["evidence_by_path"]
    reread = engine["routing"]["context"]["reread"]
    assert reread["review_status"] == "completed" and reread["fields"] == ["requirements"]


@pytest.mark.asyncio
async def test_reread_that_drops_a_suspected_field_in_the_repair_keeps_the_other_repair_and_reports_it(monkeypatch):
    """Round one answers one suspected field wrongly and skips the other; round two fixes only the skipped one."""
    _full_window(monkeypatch)
    schema = {"type": "object", "additionalProperties": False, "properties": {
        "requirements": {"type": "array", "items": {"type": "string"}},
        "sites": {"type": "array", "items": {"type": "string"}},
    }}
    source = {"pages": [{"page_no": 1, "blocks": [
        {"id": "p1-b1", "type": "text", "text": " ".join(_REQUIREMENTS) + " Sites: Beijing and Shanghai.", "reading_order": 1},
    ]}]}
    draft = {"requirements": _REQUIREMENTS, "sites": ["Beijing", "Shanghai"]}
    uncited = {**{f"/requirements/{index}": _proof("p9-b9", value) for index, value in enumerate(_REQUIREMENTS)},
               "/sites/0": _proof("p9-b9", "Beijing"), "/sites/1": _proof("p9-b9", "Shanghai")}
    _patch_env(monkeypatch, parse_row=_parse_row(source), llm_responses=[
        _draft(draft, uncited),
        _CITE_FAILED,
        _draft({"requirements": "不是数组"}, {}),
        _draft({"sites": ["Beijing", "Shanghai"]},
               {"/sites/0": _proof("p1-b1", "Beijing"), "/sites/1": _proof("p1-b1", "Shanghai")}),
    ])

    await extract_service.handle_extract_job(_task_job(schema))
    payload, engine = _committed_ok()

    assert extract_service.invoke_llm.await_count == 4
    assert payload == {"requirements": [], "sites": ["Beijing", "Shanghai"]}
    reread = engine["routing"]["context"]["reread"]
    assert reread["review_status"] == "not_completed" and reread["stop_reason"] == "review_incomplete"
    assert reread["fields"] == ["sites"] and reread["omitted_fields"] == ["requirements"]
    assert engine["evidence_by_path"]["/requirements"] == {
        "state": "unresolved", "reason": "insufficient", "removed_members": 2}
    assert "/sites" not in engine["evidence_by_path"]


@pytest.mark.asyncio
async def test_reread_returning_the_suspected_array_with_sources_keeps_every_member(monkeypatch):
    _full_window(monkeypatch)
    _patch_env(monkeypatch, parse_row=_parse_row(_LIST_SOURCE), llm_responses=[
        _list_draft(["p9-b9", "p9-b9"]), _CITE_FAILED,
        _draft({"requirements": _REQUIREMENTS}, _located_requirements()),
    ])

    await extract_service.handle_extract_job(_task_job(_LIST_SCHEMA))

    payload, engine = _committed_ok()
    assert payload == {"name": "示例研究", "requirements": _REQUIREMENTS}
    assert extract_service.invoke_llm.await_count == 3
    assert "/requirements" not in engine["evidence_by_path"]
    assert "preserved_values" not in engine["routing"]["context"]["reread"]


@pytest.mark.asyncio
async def test_reread_returning_null_does_not_turn_a_first_pass_array_into_absent_from_the_source(monkeypatch):
    _full_window(monkeypatch)
    _patch_env(monkeypatch, parse_row=_parse_row(_LIST_SOURCE), llm_responses=[
        _list_draft(["p9-b9", "p9-b9"]), _CITE_FAILED,
        _draft({"requirements": None}, {"/requirements": _no_support()}),
    ])

    await extract_service.handle_extract_job(_task_job(_LIST_SCHEMA))

    payload, engine = _committed_ok()
    assert payload == {"name": "示例研究", "requirements": []}
    assert extract_service.invoke_llm.await_count == 3
    # The first pass produced a value, so an empty reread answer is no verdict that the source lacks it:
    # the draft goes through the normal source check and its removal is reported as unresolved.
    assert engine["routing"]["context"]["reread"]["preserved_values"] == ["requirements"]
    assert engine["evidence_by_path"]["/requirements"] == {
        "state": "unresolved", "reason": "insufficient", "removed_members": 2}


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ['{"items": []}', '{"items": [{"id": 999, "blocks": ["p1-b2"]}]}'])
async def test_empty_or_missing_cite_answer_clears_array_members_without_reread(monkeypatch, answer):
    """回答空数组、漏答某个 id：不触发补读，值被清空，数组成员按 removed_members 计数。"""
    _full_window(monkeypatch)
    # 值不照抄原文，程序定位不到：选出处答不出后按无依据清空，不再补读
    invented = ["无依据要求甲", "无依据要求乙"]
    _patch_env(monkeypatch, parse_row=_parse_row(_LIST_SOURCE), llm_responses=[
        _draft({"name": "示例研究", "requirements": invented}, {"/name": _proof("p1-b1", "示例研究")}),
        _llm_result(answer),
    ])

    await extract_service.handle_extract_job(_task_job(_LIST_SCHEMA))

    payload, engine = _committed_ok()
    reread = engine["routing"]["context"]["reread"]
    assert payload == {"name": "示例研究", "requirements": []}
    assert extract_service.invoke_llm.await_count == 2
    assert reread["rounds"] == 0 and reread["review_status"] == "skipped_no_issues"
    assert reread["suspect_causes"] == {}
    assert engine["routing"]["context"]["cite"]["groups_asked_no_source"] == 2
    assert engine["evidence_by_path"]["/requirements"] == {
        "state": "unresolved", "reason": "insufficient", "removed_members": 2}
    assert engine["evidence_by_path"]["/name"]["state"] == "supported"


@pytest.mark.asyncio
async def test_empty_reread_answer_keeps_first_pass_members_that_have_a_verified_source(monkeypatch):
    _full_window(monkeypatch)
    _patch_env(monkeypatch, parse_row=_parse_row(_LIST_SOURCE), llm_responses=[
        _list_draft(["p1-b2", "p9-b9"]), _CITE_FAILED,
        _draft({"requirements": None}, {"/requirements": _no_support()}),
    ])

    await extract_service.handle_extract_job(_task_job(_LIST_SCHEMA))

    payload, engine = _committed_ok()
    assert payload == {"name": "示例研究", "requirements": [_REQUIREMENTS[0]]}
    assert engine["routing"]["context"]["reread"]["preserved_values"] == ["requirements"]
    assert engine["evidence_by_path"]["/requirements/0"]["state"] == "supported"
    assert engine["evidence_by_path"]["/requirements"] == {
        "state": "unresolved", "reason": "insufficient", "removed_members": 1}


@pytest.mark.asyncio
async def test_reread_dispute_with_an_empty_value_keeps_its_own_reason(monkeypatch):
    _full_window(monkeypatch)
    disputed = {"state": "unresolved", "reason": "conflict", "supports": [], "context": []}
    _patch_env(monkeypatch, parse_row=_parse_row(_LIST_SOURCE), llm_responses=[
        _list_draft(["p9-b9", "p9-b9"]), _CITE_FAILED,
        _draft({"requirements": None}, {"/requirements": disputed}),
    ])

    await extract_service.handle_extract_job(_task_job(_LIST_SCHEMA))

    payload, engine = _committed_ok()
    assert payload == {"name": "示例研究"}
    assert "preserved_values" not in engine["routing"]["context"]["reread"]
    assert engine["evidence_by_path"]["/requirements"]["reason"] == "conflict"


_SCREENING_SCHEMA = {"type": "object", "description": "只填原文有依据的值。", "additionalProperties": False, "properties": {
    "name": {"type": "string"},
    "target": {"type": "integer"},
    "months": {"type": "object", "additionalProperties": False, "properties": {
        "value": {"type": "number"}, "unit": {"type": "string", "enum": ["天", "周", "月", "年"]}}},
    "smoList": {"type": "array", "items": {"type": "string"}},
    "requirements": {"type": "array", "items": {"type": "string"}},
}}
_SCREENING_SOURCE = {"pages": [
    {"page_no": 1, "blocks": [{"id": "p1-b1", "type": "text", "text": "项目名称：示例研究。计划 18 个月内完成入组。", "reading_order": 1}]},
    {"page_no": 2, "blocks": [{"id": "p2-b1", "type": "text", "text": "入选标准：年龄≥18岁。排除标准：既往接受过同类药物治疗。", "reading_order": 1}]},
]}


@pytest.mark.asyncio
async def test_every_valued_leaf_and_array_member_carries_evidence_a_caller_can_read(monkeypatch):
    """A caller declaration with scalars, a nested object and string arrays: each value and member is traceable, each absent field has a state."""
    _full_window(monkeypatch)
    data = {"name": "示例研究", "target": None, "months": {"value": 18, "unit": "月"}, "smoList": None,
            "requirements": _REQUIREMENTS}
    evidence = {
        "/name": _proof("p1-b1", "示例研究"), "/target": _no_support(),
        "/months/value": _proof("p1-b1", "18 个月"), "/months/unit": _proof("p1-b1", "18 个月"),
        "/smoList": _no_support(),
        **{f"/requirements/{index}": _proof("p2-b1", value) for index, value in enumerate(_REQUIREMENTS)},
    }
    _patch_env(monkeypatch, parse_row=_parse_row(_SCREENING_SOURCE), llm_responses=[_draft(data, evidence)])

    await extract_service.handle_extract_job(_task_job(_SCREENING_SCHEMA))
    payload, engine = _committed_ok()
    blocks = extract_service.render_document_source_with_blocks(_SCREENING_SOURCE["pages"])[1]
    public = public_task_evidence(engine["evidence_by_path"], blocks)

    assert payload == {"name": "示例研究", "months": {"value": 18, "unit": "月"}, "requirements": _REQUIREMENTS}
    assert set(public) == {"/name", "/target", "/months/value", "/months/unit", "/smoList",
                           "/requirements/0", "/requirements/1"}
    for path in ("/name", "/months/value", "/months/unit", "/requirements/0", "/requirements/1"):
        assert public[path]["state"] == "supported" and public[path]["quotes"], path
        assert all(quote["text"] in blocks[quote["block_id"]]["body"] for quote in public[path]["quotes"]), path
    assert public["/requirements/1"]["pages"] == [2] and public["/requirements/1"]["quotes"] == [
        {"page_no": 2, "block_id": "p2-b1", "text": "既往接受过同类药物治疗", "bbox": None}]
    assert public["/target"] == {"state": "no_support", "reason": None, "pages": [], "quotes": []}
    assert public["/smoList"] == public["/target"]


_NATURE_SOURCE = {"pages": [{"page_no": 1, "blocks": [
    {"id": "p1-b1", "type": "text", "text": "项目名称：示例研究", "reading_order": 1},
    {"id": "p1-b2", "type": "text", "text": "年龄≥18岁（硬性，入选标准）", "reading_order": 2},
    {"id": "p1-b3", "type": "text", "text": "既往接受过同类药物治疗（可协商，排除标准）", "reading_order": 3},
    {"id": "p1-b4", "type": "text", "text": "签署知情同意书（流程性，方案第5章）", "reading_order": 4},
]}]}
_NATURE_MEMBERS = [
    {"text": "年龄≥18岁", "nature": "硬性", "source": "入选标准"},
    {"text": "既往接受过同类药物治疗", "nature": "可协商", "source": "排除标准"},
    {"text": "签署知情同意书", "nature": "流程性", "source": "方案第5章"},
]


def _nature_schema(member_required=("text", "nature", "source")):
    return {"type": "object", "additionalProperties": False, "required": ["name", "requirements"], "properties": {
        "name": {"type": "string"},
        "requirements": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": list(member_required), "properties": {
                "text": {"type": "string"},
                "nature": {"type": "string", "enum": ["硬性", "可协商", "流程性"]},
                "source": {"type": "string"},
            }}},
    }}


def _nature_draft(unresolved):
    """First pass or reread for all three members; `unresolved` maps a member index to the keys cited from an unread block."""
    evidence = {"/name": _proof("p1-b1", "示例研究")}
    for index, member in enumerate(_NATURE_MEMBERS):
        for key, value in member.items():
            block = "p9-b9" if key in unresolved.get(index, ()) else f"p1-b{index + 2}"
            evidence[f"/requirements/{index}/{key}"] = _proof(block, value)
    return _draft({"name": "示例研究", "requirements": _NATURE_MEMBERS}, evidence)


@pytest.mark.asyncio
@pytest.mark.parametrize(("unresolved", "kept"), [
    ({1: ("nature",)}, [0, 2]),
    ({1: ("nature", "source")}, [0, 2]),
    ({0: ("text",), 2: ("nature",)}, [1]),
])
async def test_unverifiable_required_member_property_removes_the_member_not_the_job(monkeypatch, unresolved, kept):
    _full_window(monkeypatch)
    _patch_env(monkeypatch, parse_row=_parse_row(_NATURE_SOURCE), llm_responses=[
        _nature_draft(unresolved), _CITE_FAILED, _nature_draft(unresolved),
    ])

    await extract_service.handle_extract_job(_task_job(_nature_schema()))

    payload, engine = _committed_ok()
    assert payload == {"name": "示例研究", "requirements": [_NATURE_MEMBERS[index] for index in kept]}
    evidence = engine["evidence_by_path"]
    assert evidence["/requirements"] == {
        "state": "unresolved", "reason": "insufficient", "removed_members": 3 - len(kept)}
    assert not any(path.startswith(f"/requirements/{len(kept)}") for path in evidence)
    for new_index, old_index in enumerate(kept):
        assert evidence[f"/requirements/{new_index}/text"]["supports"][0]["block_id"] == f"p1-b{old_index + 2}"


@pytest.mark.asyncio
async def test_unverifiable_optional_member_property_is_cleared_and_the_member_stays(monkeypatch):
    _full_window(monkeypatch)
    _patch_env(monkeypatch, parse_row=_parse_row(_NATURE_SOURCE), llm_responses=[
        _nature_draft({1: ("nature",)}), _CITE_FAILED, _nature_draft({1: ("nature",)}),
    ])

    await extract_service.handle_extract_job(_task_job(_nature_schema(("text", "source"))))

    payload, engine = _committed_ok()
    cleared = {key: value for key, value in _NATURE_MEMBERS[1].items() if key != "nature"}
    assert payload["requirements"] == [_NATURE_MEMBERS[0], cleared, _NATURE_MEMBERS[2]]
    assert engine["evidence_by_path"]["/requirements/1/nature"] == {"state": "unresolved", "reason": "insufficient"}
    assert "/requirements" not in engine["evidence_by_path"]


@pytest.mark.asyncio
async def test_unverifiable_required_top_level_field_still_fails_validation(monkeypatch):
    _full_window(monkeypatch)
    schema = {"type": "object", "properties": {"owner": {"type": "string"}},
              "required": ["owner"], "additionalProperties": False}
    unread = {"/owner": _proof("p9-b9", "Alice")}
    _patch_env(monkeypatch, parse_row=_parse_row(_owner_source()), llm_responses=[
        _draft({"owner": "Alice"}, unread), _CITE_FAILED, _draft({"owner": "Alice"}, unread),
    ])

    await extract_service.handle_extract_job(_task_job(schema))

    call = extract_service.commit_extract_job.await_args
    assert call.args[3] == "failed"
    assert "final_validation_failed" in call.kwargs["error"]


@pytest.mark.asyncio
async def test_verbatim_values_with_empty_evidence_are_located_without_a_reread(monkeypatch):
    """模型不再为照抄值写来源：evidence 为空时程序回原文定位，只调用一次模型。"""
    _full_window(monkeypatch)
    source = {"pages": [{"page_no": 1, "blocks": [
        {"id": "p1-b1", "type": "text", "text": "项目名称：示例研究。计划 18 个月内完成入组。", "reading_order": 1},
    ]}]}
    schema = {"type": "object", "properties": {
        "name": {"type": "string"}, "months": {"type": "integer"},
    }, "required": ["name", "months"], "additionalProperties": False}
    _patch_env(monkeypatch, parse_row=_parse_row(source), llm_responses=[
        _draft({"name": "示例研究", "months": 18}, {}),
    ])

    await extract_service.handle_extract_job(_task_job(schema))
    payload, engine = _committed_ok()

    assert payload == {"name": "示例研究", "months": 18}
    assert extract_service.invoke_llm.await_count == 1
    assert engine["routing"]["context"]["reread"]["rounds"] == 0
    assert engine["routing"]["context"]["reread"]["review_status"] == "skipped_no_issues"
    for path in ("/name", "/months"):
        assert engine["evidence_by_path"][path]["state"] == "supported", path
    blocks = extract_service.render_document_source_with_blocks(source["pages"])[1]
    public = public_task_evidence(engine["evidence_by_path"], blocks)
    assert public["/months"]["quotes"] == [{"page_no": 1, "block_id": "p1-b1", "text": "18", "bbox": None}]


@pytest.mark.asyncio
async def test_unlocated_value_is_cited_once_and_dropped_without_a_source(monkeypatch):
    """值不在原文里、模型也没写来源：选出处答不出后直接清空，不再触发补读。"""
    _full_window(monkeypatch)
    source = {"pages": [{"page_no": 1, "blocks": [
        {"id": "p1-b1", "type": "text", "text": "项目名称：示例研究。", "reading_order": 1},
    ]}]}
    schema = {"type": "object", "properties": {
        "name": {"type": "string"}, "note": {"type": "string"},
    }, "required": ["name"], "additionalProperties": False}
    _patch_env(monkeypatch, parse_row=_parse_row(source), llm_responses=[
        _draft({"name": "示例研究", "note": "无依据值"}, {}),
        _cite([{"id": 1, "blocks": []}]),
    ])

    await extract_service.handle_extract_job(_task_job(schema))
    payload, engine = _committed_ok()

    assert payload == {"name": "示例研究"}
    assert extract_service.invoke_llm.await_count == 2
    reread = engine["routing"]["context"]["reread"]
    assert reread["rounds"] == 0
    assert reread["review_status"] == "skipped_no_issues"
    assert reread["suspect_causes"] == {}
    assert engine["routing"]["context"]["cite"]["groups_asked_no_source"] == 1
    assert engine["evidence_by_path"]["/note"] == {"state": "unresolved", "reason": "insufficient"}
    assert engine["evidence_by_path"]["/name"]["state"] == "supported"


@pytest.mark.asyncio
async def test_long_list_job_runs_the_segmented_path_and_commits_all_records(monkeypatch):
    """长清单走分段路径的完整 Job：探测+带行号第一遍+并行分段，120 条记录齐全并正常交卷。"""
    from tests.services.test_long_lists import FakeModel, LIST_SCHEMA, _list_document

    _full_window(monkeypatch)
    pages = _list_document(3, 40)
    fake = FakeModel(probe_answer={"holdings": {"pages": [1, 2, 3], "one_row_per_record": True}},
                     schema=LIST_SCHEMA)
    _patch_env(monkeypatch, parse_row=_parse_row({"pages": pages}))
    monkeypatch.setattr(extract_service, "invoke_llm", fake)

    await extract_service.handle_extract_job(_task_job(LIST_SCHEMA))
    payload, engine = _committed_ok()

    assert len(payload["holdings"]) == 120
    assert payload["holdings"][0]["security_name"] == "证券001"
    assert payload["holdings"][119]["security_name"] == "证券120"
    context = engine["routing"]["context"]
    assert context["long_lists"]["status"] == "completed"
    assert context["long_lists"]["fields"]["holdings"]["records"] == 120
    assert context["long_lists"]["fields"]["holdings"]["parts"] == 6
    assert engine["routing"]["selected_pages"] == [1, 2, 3]
    units = [call["unit"] for call in engine["usage"]["calls"]]
    assert units.count("list-probe") == 1 and units.count("list-part") == 6
    assert engine["evidence_status"] == "verified_source_references"


@pytest.mark.asyncio
async def test_no_long_list_job_sends_the_unchanged_first_pass_and_skips_probing(monkeypatch):
    """像表格行不足 40：一次探测都不多，交卷与不加本功能一致。"""
    from tests.services.test_long_lists import FakeModel, LIST_SCHEMA, _list_document

    _full_window(monkeypatch)
    pages = _list_document(1, 2)
    fake = FakeModel(probe_answer=None, schema=LIST_SCHEMA)
    _patch_env(monkeypatch, parse_row=_parse_row({"pages": pages}))
    monkeypatch.setattr(extract_service, "invoke_llm", fake)

    await extract_service.handle_extract_job(_task_job(LIST_SCHEMA))
    payload, engine = _committed_ok()

    assert [record["security_name"] for record in payload["holdings"]] == ["证券001", "证券002"]
    assert len(fake.seen) == 1
    expected = extract_service.build_extract_messages(
        schema=LIST_SCHEMA, target="per_doc",
        source_text=extract_service.render_document_source_with_blocks(pages)[0],
        unit_label="整份文档", preserve_details=True, task_evidence=True,
        task_review=False, navigation=None)
    assert fake.seen[0][0] == expected
    assert engine["routing"]["context"]["long_lists"] == {
        "version": "long-lists-v1", "status": "skipped_few_rows", "row_like_lines": 3}
    assert [call["unit"] for call in engine["usage"]["calls"]] == ["doc"]


@pytest.mark.asyncio
async def test_trace_records_the_count_of_program_located_fields(monkeypatch):
    """第一遍由程序补上来源的有值叶字段数记入 trace，不进入对外 evidence。"""
    _full_window(monkeypatch)
    source = {"pages": [{"page_no": 1, "blocks": [
        {"id": "p1-b1", "type": "text", "text": "项目名称：示例研究。计划 18 个月内完成入组。", "reading_order": 1},
    ]}]}
    schema = {"type": "object", "properties": {
        "name": {"type": "string"}, "months": {"type": "integer"},
    }, "required": ["name", "months"], "additionalProperties": False}
    monkeypatch.setattr(extract_service, "invoke_llm", AsyncMock(return_value=_draft(
        {"name": "示例研究", "months": 18}, {})))
    monkeypatch.setattr(extract_service, "consume_extract_request",
                        AsyncMock(return_value={"allowed": True, "reason": None, "requests_used": None}))

    result = await extract_service.run_task_extraction(
        spec={"target": "per_doc", "data_schema": schema, "schema_source": "data_schema",
              "context_policy": "task-context-v2"},
        parse_data=source, job_id="job", worker_id="worker", attempts=1,
        lost=asyncio.Event(), usage={"requests": 0}, deadline=None,
        request_gate=AsyncMock(), calls=[],
    )

    trace = result["context_trace"]
    assert trace["located_by_program"] == 2
    assert trace["reread"]["rounds"] == 0
    assert result["evidence"]["/name"]["state"] == "supported"
    assert result["evidence"]["/months"]["state"] == "supported"
    assert "located_by_program" not in result["evidence"]


@pytest.mark.asyncio
async def test_member_source_key_backs_a_rewritten_value_without_cite_or_reread(monkeypatch):
    """成员带有效 __from__：照抄值仍由程序精确定位，归纳值用它作来源，只调用一次模型。"""
    _full_window(monkeypatch)
    body = "项目名称：示例研究。本试验计划入组 120 例受试者。"
    source = {"pages": [{"page_no": 1, "blocks": [
        {"id": "p1-b1", "type": "text", "text": body, "reading_order": 1},
    ]}]}
    schema = {"type": "object", "required": ["products"], "additionalProperties": False,
              "properties": {"products": {"type": "array", "items": {
                  "type": "object", "required": ["name", "enrollment"],
                  "additionalProperties": False,
                  "properties": {"name": {"type": "string"}, "enrollment": {"type": "string"}}}}}}
    draft = _draft({"products": [{"__from__": ["p1-b1"], "name": "示例研究",
                                  "enrollment": "目标入组 120 例"}]}, {})
    monkeypatch.setattr(extract_service, "invoke_llm", AsyncMock(return_value=draft))
    monkeypatch.setattr(extract_service, "consume_extract_request",
                        AsyncMock(return_value={"allowed": True, "reason": None, "requests_used": None}))

    result = await extract_service.run_task_extraction(
        spec={"target": "per_doc", "data_schema": schema, "schema_source": "data_schema",
              "context_policy": "task-context-v2"},
        parse_data=source, job_id="job", worker_id="worker", attempts=1,
        lost=asyncio.Event(), usage={"requests": 0}, deadline=None,
        request_gate=AsyncMock(), calls=[],
    )

    assert result["payload"] == {"products": [{"name": "示例研究", "enrollment": "目标入组 120 例"}]}
    assert extract_service.invoke_llm.await_count == 1
    trace = result["context_trace"]
    assert trace["located_by_program"] == 1
    assert trace["sourced_by_record"] == 1
    assert result["routing"]["context"]["cite"]["status"] == "skipped_no_values"
    assert result["routing"]["context"]["reread"]["rounds"] == 0
    assert result["routing"]["context"]["reread"]["review_status"] == "skipped_no_issues"
    proof = result["evidence"]
    [name_ref] = proof["/products/0/name"]["supports"]
    # The copied name is located to its own characters, not the whole block.
    assert name_ref["block_id"] == "p1-b1" and "granularity" not in name_ref
    assert 0 < name_ref["start"] and name_ref["end"] < len(body)
    [enrollment_ref] = proof["/products/0/enrollment"]["supports"]
    assert enrollment_ref["block_id"] == "p1-b1" and enrollment_ref["page_no"] == 1
    assert proof["/products/0/enrollment"]["state"] == "supported"
    serialized = json.dumps({"data": result["payload"], "evidence": proof}, ensure_ascii=False)
    assert "__from__" not in serialized and "from_record" not in serialized


@pytest.mark.asyncio
async def test_member_sources_survive_dropping_a_null_sibling(monkeypatch):
    """成员里的 null 字段归一化去掉后，其他字段在 __from__ 下的来源仍在。"""
    _full_window(monkeypatch)
    source = {"pages": [{"page_no": 1, "blocks": [
        {"id": "p1-b1", "type": "text", "text": "项目名称：示例研究。计划入组 120 例。",
         "reading_order": 1},
    ]}]}
    schema = {"type": "object", "required": ["products"], "additionalProperties": False,
              "properties": {"products": {"type": "array", "items": {
                  "type": "object", "required": ["name"], "additionalProperties": False,
                  "properties": {"name": {"type": "string"}, "note": {"type": "string"},
                                 "enrollment": {"type": "string"}}}}}}
    member = {"__from__": ["p1-b1"], "name": "示例研究", "note": None,
              "enrollment": "入组 120 例（计划）"}
    monkeypatch.setattr(extract_service, "invoke_llm",
                        AsyncMock(return_value=_draft({"products": [member]}, {})))
    monkeypatch.setattr(extract_service, "consume_extract_request",
                        AsyncMock(return_value={"allowed": True, "reason": None, "requests_used": None}))

    result = await extract_service.run_task_extraction(
        spec={"target": "per_doc", "data_schema": schema, "schema_source": "data_schema",
              "context_policy": "task-context-v2"},
        parse_data=source, job_id="job", worker_id="worker", attempts=1,
        lost=asyncio.Event(), usage={"requests": 0}, deadline=None,
        request_gate=AsyncMock(), calls=[],
    )

    assert result["payload"] == {"products": [{"name": "示例研究", "enrollment": "入组 120 例（计划）"}]}
    assert extract_service.invoke_llm.await_count == 1
    assert result["context_trace"]["sourced_by_record"] == 1
    proof = result["evidence"]
    assert proof["/products/0/name"]["state"] == "supported"
    assert proof["/products/0/enrollment"]["state"] == "supported"
    # A missing leaf keeps its no_support diagnostic but never a source record.
    assert proof.get("/products/0/note", {}).get("state") != "supported"


@pytest.mark.asyncio
async def test_member_source_key_backs_a_boolean_leaf(monkeypatch):
    """布尔值是判断得出的，程序不定位，用成员的 __from__ 作来源。"""
    _full_window(monkeypatch)
    source = {"pages": [{"page_no": 1, "blocks": [
        {"id": "p1-b1", "type": "text", "text": "项目名称：示例研究。该研究已启动。",
         "reading_order": 1},
    ]}]}
    schema = {"type": "object", "required": ["products"], "additionalProperties": False,
              "properties": {"products": {"type": "array", "items": {
                  "type": "object", "required": ["name", "active"], "additionalProperties": False,
                  "properties": {"name": {"type": "string"}, "active": {"type": "boolean"}}}}}}
    monkeypatch.setattr(extract_service, "invoke_llm", AsyncMock(return_value=_draft(
        {"products": [{"__from__": ["p1-b1"], "name": "示例研究", "active": True}]}, {})))
    monkeypatch.setattr(extract_service, "consume_extract_request",
                        AsyncMock(return_value={"allowed": True, "reason": None, "requests_used": None}))

    result = await extract_service.run_task_extraction(
        spec={"target": "per_doc", "data_schema": schema, "schema_source": "data_schema",
              "context_policy": "task-context-v2"},
        parse_data=source, job_id="job", worker_id="worker", attempts=1,
        lost=asyncio.Event(), usage={"requests": 0}, deadline=None,
        request_gate=AsyncMock(), calls=[],
    )

    assert result["payload"] == {"products": [{"name": "示例研究", "active": True}]}
    assert extract_service.invoke_llm.await_count == 1
    assert result["context_trace"]["sourced_by_record"] == 1
    assert result["evidence"]["/products/0/active"]["state"] == "supported"
    assert result["evidence"]["/products/0/active"]["supports"][0]["block_id"] == "p1-b1"
    assert result["routing"]["context"]["cite"]["status"] == "skipped_no_values"


@pytest.mark.asyncio
async def test_a_single_string_member_source_key_counts_as_one_block(monkeypatch):
    _full_window(monkeypatch)
    source = {"pages": [{"page_no": 1, "blocks": [
        {"id": "p1-b1", "type": "text", "text": "本试验计划入组 120 例受试者。", "reading_order": 1},
    ]}]}
    schema = {"type": "object", "required": ["products"], "additionalProperties": False,
              "properties": {"products": {"type": "array", "items": {
                  "type": "object", "required": ["enrollment"], "additionalProperties": False,
                  "properties": {"enrollment": {"type": "string"}}}}}}
    member = {"__from__": "p1-b1", "enrollment": "目标入组 120 例"}
    monkeypatch.setattr(extract_service, "invoke_llm",
                        AsyncMock(return_value=_draft({"products": [member]}, {})))
    monkeypatch.setattr(extract_service, "consume_extract_request",
                        AsyncMock(return_value={"allowed": True, "reason": None, "requests_used": None}))

    result = await extract_service.run_task_extraction(
        spec={"target": "per_doc", "data_schema": schema, "schema_source": "data_schema",
              "context_policy": "task-context-v2"},
        parse_data=source, job_id="job", worker_id="worker", attempts=1,
        lost=asyncio.Event(), usage={"requests": 0}, deadline=None,
        request_gate=AsyncMock(), calls=[],
    )

    assert result["payload"] == {"products": [{"enrollment": "目标入组 120 例"}]}
    assert extract_service.invoke_llm.await_count == 1
    assert result["context_trace"]["sourced_by_record"] == 1
    [support] = result["evidence"]["/products/0/enrollment"]["supports"]
    assert support["block_id"] == "p1-b1" and support["page_no"] == 1
    assert "__from__" not in json.dumps({"data": result["payload"], "evidence": result["evidence"]},
                                        ensure_ascii=False)


_ABSENT = object()


@pytest.mark.asyncio
@pytest.mark.parametrize("marker", [_ABSENT, None, [], ["p9-b9"], 7, {"block": "p1-b1"}])
async def test_missing_or_invalid_member_source_keys_go_to_cite_without_a_schema_error(monkeypatch, marker):
    _full_window(monkeypatch)
    source = {"pages": [{"page_no": 1, "blocks": [
        {"id": "p1-b1", "type": "text", "text": "项目名称：示例研究。", "reading_order": 1},
    ]}]}
    schema = {"type": "object", "required": ["products"], "additionalProperties": False,
              "properties": {"products": {"type": "array", "items": {
                  "type": "object", "required": ["name"], "additionalProperties": False,
                  "properties": {"name": {"type": "string"},
                                 "enrollment": {"type": "string"}}}}}}
    member = {"name": "示例研究", "enrollment": "目标入组 120 例"}
    if marker is not _ABSENT:
        member["__from__"] = marker
    _patch_env(monkeypatch, parse_row=_parse_row(source), llm_responses=[
        _draft({"products": [member]}, {}),
        _cite([{"id": 1, "blocks": []}]),
    ])

    await extract_service.handle_extract_job(_task_job(schema))
    payload, engine = _committed_ok()

    assert payload == {"products": [{"name": "示例研究"}]}
    assert extract_service.invoke_llm.await_count == 2
    cite = engine["routing"]["context"]["cite"]
    assert cite["groups_asked_no_source"] == 1
    reread = engine["routing"]["context"]["reread"]
    assert reread["rounds"] == 0 and reread["review_status"] == "skipped_no_issues"
    serialized = json.dumps({"data": payload, "evidence": engine["evidence_by_path"]},
                            ensure_ascii=False)
    assert "__from__" not in serialized and "from_record" not in serialized


@pytest.mark.asyncio
async def test_repaired_member_keeps_its_source_and_leaves_no_residual_key(monkeypatch):
    """第一次输出 schema 不合格走字段修复：修复轮的成员 schema 也带 __from__，修复后来源保留。"""
    _full_window(monkeypatch)
    source = {"pages": [{"page_no": 1, "blocks": [
        {"id": "p1-b1", "type": "text", "text": "项目名称：示例研究。", "reading_order": 1},
    ]}]}
    schema = {"type": "object", "required": ["products"], "additionalProperties": False,
              "properties": {"products": {"type": "array", "items": {
                  "type": "object", "required": ["name", "shares"], "additionalProperties": False,
                  "properties": {"name": {"type": "string"}, "shares": {"type": "integer"}}}}}}
    _patch_env(monkeypatch, parse_row=_parse_row(source), llm_responses=[
        _draft({"products": [{"__from__": ["p1-b1"], "name": "示例研究", "shares": "待定"}]}, {}),
        _draft({"products": [{"__from__": ["p1-b1"], "name": "示例研究", "shares": 20}]}, {}),
    ])

    await extract_service.handle_extract_job(_task_job(schema))
    payload, engine = _committed_ok()

    assert payload == {"products": [{"name": "示例研究", "shares": 20}]}
    assert extract_service.invoke_llm.await_count == 2
    repair_schema = json.loads(
        extract_service.invoke_llm.await_args_list[1].args[0][1]["content"]
        .split("## Schema\n", 1)[1].split("\n\n## 抽取目标", 1)[0])
    member = repair_schema["properties"]["products"]["items"]
    assert member["required"][0] == "__from__" and "__from__" in member["properties"]
    proof = engine["evidence_by_path"]
    assert proof["/products/0/name"]["state"] == "supported"
    assert proof["/products/0/shares"]["state"] == "supported"
    assert proof["/products/0/shares"]["supports"][0]["block_id"] == "p1-b1"
    serialized = json.dumps({"data": payload, "evidence": proof}, ensure_ascii=False)
    assert "__from__" not in serialized and "from_record" not in serialized


@pytest.mark.asyncio
async def test_model_written_leaf_evidence_wins_over_the_member_source_key(monkeypatch):
    _full_window(monkeypatch)
    source = {"pages": [{"page_no": 1, "blocks": [
        {"id": "p1-b1", "type": "text", "text": "项目名称：示例研究。", "reading_order": 1},
        {"id": "p1-b2", "type": "text", "text": "补充说明。", "reading_order": 2},
    ]}]}
    schema = {"type": "object", "required": ["products"], "additionalProperties": False,
              "properties": {"products": {"type": "array", "items": {
                  "type": "object", "required": ["name", "enrollment"], "additionalProperties": False,
                  "properties": {"name": {"type": "string"}, "enrollment": {"type": "string"}}}}}}
    evidence = {"/products/0/name": _proof("p1-b1", "示例研究")}
    draft = _draft({"products": [{"__from__": ["p1-b2"], "name": "示例研究",
                                  "enrollment": "补充值"}]}, evidence)
    monkeypatch.setattr(extract_service, "invoke_llm", AsyncMock(return_value=draft))
    monkeypatch.setattr(extract_service, "consume_extract_request",
                        AsyncMock(return_value={"allowed": True, "reason": None, "requests_used": None}))

    result = await extract_service.run_task_extraction(
        spec={"target": "per_doc", "data_schema": schema, "schema_source": "data_schema",
              "context_policy": "task-context-v2"},
        parse_data=source, job_id="job", worker_id="worker", attempts=1,
        lost=asyncio.Event(), usage={"requests": 0}, deadline=None,
        request_gate=AsyncMock(), calls=[],
    )

    assert extract_service.invoke_llm.await_count == 1
    proof = result["evidence"]
    assert proof["/products/0/name"]["supports"][0]["block_id"] == "p1-b1"
    assert proof["/products/0/enrollment"]["supports"][0]["block_id"] == "p1-b2"
    assert result["context_trace"]["sourced_by_record"] == 1


@pytest.mark.asyncio
async def test_one_segmented_list_and_one_plain_member_array_keep_their_sources(monkeypatch):
    """同一文档：一个清单走分段，另一个小对象数组照常带 __from__。"""
    from tests.services.test_long_lists import FakeModel, LIST_SCHEMA, _list_document, _row_lines

    _full_window(monkeypatch)
    schema = {**LIST_SCHEMA, "required": ["report_name", "holdings", "summary"],
              "properties": {**LIST_SCHEMA["properties"],
                             "summary": {"type": "array", "items": {
                                 "type": "object", "required": ["label"],
                                 "properties": {"label": {"type": "string"}}}}}}
    pages = _list_document(3, 40)

    def range_handler(fake, messages):
        source = messages[-1]["content"].split("## 原文\n", 1)[1]
        lines = _row_lines(source)
        return {"data": {"report_name": "资产组合报告",
                         "holdings": [[lines[0], lines[-1]]],
                         "summary": [{"__from__": ["p1-b1"], "label": "汇总"}]},
                "evidence": {}}

    fake = FakeModel(probe_answer={"holdings": {"pages": [1, 2, 3], "one_row_per_record": True}},
                     schema=schema, range_handler=range_handler)
    monkeypatch.setattr(extract_service, "invoke_llm", fake)
    monkeypatch.setattr(extract_service, "consume_extract_request",
                        AsyncMock(return_value={"allowed": True, "reason": None, "requests_used": None}))

    result = await extract_service.run_task_extraction(
        spec={"target": "per_doc", "data_schema": schema, "schema_source": "data_schema",
              "context_policy": "task-context-v2"},
        parse_data={"pages": pages}, job_id="job", worker_id="worker", attempts=1,
        lost=asyncio.Event(), usage={"requests": 0}, deadline=None,
        request_gate=AsyncMock(), calls=[],
    )

    assert len(result["payload"]["holdings"]) == 120
    assert result["payload"]["summary"] == [{"label": "汇总"}]
    assert result["context_trace"]["long_lists"]["status"] == "completed"
    assert result["context_trace"]["sourced_by_record"] == 1
    proof = result["evidence"]
    assert proof["/summary/0/label"]["state"] == "supported"
    assert proof["/summary/0/label"]["supports"][0]["block_id"] == "p1-b1"
    assert proof["/holdings/0/security_name"]["state"] == "supported"
    serialized = json.dumps({"data": result["payload"], "evidence": proof}, ensure_ascii=False)
    assert "__from__" not in serialized and "from_record" not in serialized


@pytest.mark.asyncio
async def test_cite_keeps_a_rewritten_value_with_one_extra_call_and_no_reread(monkeypatch):
    """值是对某一块的改写、程序定位不到：候选里有那一块，模型选中后值保留、页码正确、没有补读。"""
    _full_window(monkeypatch)
    pages = [
        {"page_no": 1, "blocks": [
            {"id": f"p1-b{index}", "type": "text",
             "text": "项目名称：示例研究" if index == 1 else f"无关正文第{index}段",
             "reading_order": index} for index in range(1, 21)]},
        {"page_no": 2, "blocks": [
            {"id": f"p2-b{index}", "type": "text",
             "text": "本试验计划入组 120 例受试者。" if index == 4 else f"背景资料第{index}段",
             "reading_order": index} for index in range(1, 21)]},
    ]
    schema = {"type": "object", "properties": {
        "name": {"type": "string"},
        "enrollment": {"type": "string", "description": "计划入组的受试者例数"},
    }, "required": ["name"], "additionalProperties": False}
    _patch_env(monkeypatch, parse_row=_parse_row({"pages": pages}), llm_responses=[
        _draft({"name": "示例研究", "enrollment": "目标入组 120 例"},
               {"/name": _proof("p1-b1", "示例研究")}),
        _cite([{"id": 1, "blocks": ["p2-b4"]}]),
    ])

    await extract_service.handle_extract_job(_task_job(schema))
    payload, engine = _committed_ok()

    assert payload == {"name": "示例研究", "enrollment": "目标入组 120 例"}
    assert extract_service.invoke_llm.await_count == 2
    [support] = engine["evidence_by_path"]["/enrollment"]["supports"]
    assert engine["evidence_by_path"]["/enrollment"]["state"] == "supported"
    assert support["page_no"] == 2 and support["block_id"] == "p2-b4"
    cite = engine["routing"]["context"]["cite"]
    assert cite["status"] == "completed" and cite["groups"] == 1 and cite["groups_cited"] == 1
    reread = engine["routing"]["context"]["reread"]
    assert reread["rounds"] == 0 and reread["review_status"] == "skipped_no_issues"
    assert reread["suspect_causes"] == {}
    assert [call["unit"] for call in engine["usage"]["calls"]] == ["doc", "evidence-cite"]


@pytest.mark.asyncio
async def test_cite_writes_one_answer_to_both_leaves_of_an_array_member(monkeypatch):
    """同一数组成员的两个叶子同组，一次回答写给两个路径。"""
    _full_window(monkeypatch)
    schema = {"type": "object", "properties": {
        "name": {"type": "string"},
        "requirements": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["text", "nature"],
            "properties": {"text": {"type": "string"}, "nature": {"type": "string"}}}},
    }, "required": ["name"], "additionalProperties": False}
    source = {"pages": [{"page_no": 1, "blocks": [
        {"id": "p1-b1", "type": "text", "text": "项目名称：示例研究", "reading_order": 1},
        {"id": "p1-b2", "type": "text", "text": "既往接受过同类药物治疗（排除标准）", "reading_order": 2},
    ]}]}
    member = {"text": "既往曾使用同类药物", "nature": "软性"}
    _patch_env(monkeypatch, parse_row=_parse_row(source), llm_responses=[
        _draft({"name": "示例研究", "requirements": [member]},
               {"/name": _proof("p1-b1", "示例研究")}),
        _cite([{"id": 1, "blocks": ["p1-b2"]}]),
    ])

    await extract_service.handle_extract_job(_task_job(schema))
    payload, engine = _committed_ok()

    assert payload == {"name": "示例研究", "requirements": [member]}
    assert extract_service.invoke_llm.await_count == 2
    for path in ("/requirements/0/text", "/requirements/0/nature"):
        entry = engine["evidence_by_path"][path]
        assert entry["state"] == "supported", path
        assert entry["supports"][0]["block_id"] == "p1-b2", path
    assert engine["routing"]["context"]["reread"]["rounds"] == 0
    assert engine["routing"]["context"]["cite"]["groups_cited"] == 1


@pytest.mark.asyncio
async def test_out_of_candidate_block_is_discarded_and_the_value_is_cleared_without_reread(monkeypatch):
    """模型选了候选外的块：丢弃并计数，该值按没有出处处理。"""
    _full_window(monkeypatch)
    schema = {"type": "object", "properties": {
        "name": {"type": "string"}, "note": {"type": "string", "description": "备注要点"},
    }, "required": ["name"], "additionalProperties": False}
    source = {"pages": [{"page_no": 1, "blocks": [
        {"id": "p1-b1", "type": "text", "text": "项目名称：示例研究", "reading_order": 1},
        {"id": "p1-b2", "type": "text", "text": "note 备注与要点说明", "reading_order": 2},
        {"id": "p1-b3", "type": "text", "text": "完全无关的正文", "reading_order": 3},
    ]}]}
    _patch_env(monkeypatch, parse_row=_parse_row(source), llm_responses=[
        _draft({"name": "示例研究", "note": "无依据值"},
               {"/name": _proof("p1-b1", "示例研究")}),
        _cite([{"id": 1, "blocks": ["p1-b3"]}]),
    ])

    await extract_service.handle_extract_job(_task_job(schema))
    payload, engine = _committed_ok()

    assert payload == {"name": "示例研究"}
    assert extract_service.invoke_llm.await_count == 2
    cite = engine["routing"]["context"]["cite"]
    assert cite["discarded_blocks"] == 1
    assert cite["groups_cited"] == 0 and cite["groups_asked_no_source"] == 1
    assert engine["routing"]["context"]["reread"]["rounds"] == 0
    assert engine["evidence_by_path"]["/note"] == {"state": "unresolved", "reason": "insufficient"}


@pytest.mark.asyncio
@pytest.mark.parametrize("cite_response", ["not json", RuntimeError("provider down")])
async def test_invalid_cite_output_and_request_failure_fall_back_to_the_existing_reread(
        monkeypatch, cite_response):
    """选出处调用失败（非 JSON、请求异常）：退回现在的补读，任务成功，cite.status 为 failed。"""
    _full_window(monkeypatch)
    source = _owner_source()
    source["pages"][0]["blocks"][0]["text"] += " unverified 未注明"
    _patch_env(monkeypatch, parse_row=_parse_row(source), llm_responses=[
        _draft({"owner": "Alice", "unverified": "invented"},
               {"/owner": _proof("p1-b1", "Alice"), "/unverified": _proof("p9-b9", "invented")}),
        cite_response if isinstance(cite_response, Exception) else _llm_result(cite_response),
        _draft({"unverified": "invented"}, {"/unverified": _proof("p9-b9", "invented")}),
    ])

    await extract_service.handle_extract_job(_task_job(_owner_schema(["string", "null"])))
    payload, engine = _committed_ok()

    assert payload == {"owner": "Alice", "unverified": None}
    assert extract_service.invoke_llm.await_count == 3
    assert engine["routing"]["context"]["reread"]["rounds"] == 1
    cite = engine["routing"]["context"]["cite"]
    assert cite["status"] == "failed" and cite["groups_unasked"] == 1
    assert engine["evidence_by_path"]["/unverified"] == {"state": "unresolved", "reason": "insufficient"}


@pytest.mark.asyncio
async def test_only_the_conflicting_field_enters_reread_when_another_field_lacks_a_source(monkeypatch):
    """同一任务里一个字段缺出处、另一个字段冲突：只有冲突的字段进补读。"""
    _full_window(monkeypatch)
    schema = {"type": "object", "properties": {
        "note": {"type": "string"}, "dispute": {"type": "string"},
    }, "additionalProperties": False}
    source = {"pages": [{"page_no": 1, "blocks": [
        {"id": "p1-b1", "type": "text", "text": "项目名称：示例研究", "reading_order": 1},
    ]}]}
    disputed = {"state": "unresolved", "reason": "conflict", "supports": [], "context": []}
    _patch_env(monkeypatch, parse_row=_parse_row(source), llm_responses=[
        _draft({"note": "无依据值", "dispute": "示例研究"}, {"/dispute": disputed}),
        _cite([{"id": 1, "blocks": []}]),
        _draft({"dispute": None}, {"/dispute": disputed}),
    ])

    await extract_service.handle_extract_job(_task_job(schema))
    payload, engine = _committed_ok()

    assert payload == {}
    assert extract_service.invoke_llm.await_count == 3
    reread = engine["routing"]["context"]["reread"]
    assert reread["suspected_fields"] == ["dispute"]
    assert reread["triggers"] == ["conflict"]
    assert reread["suspect_causes"] == {"dispute": {"model_unresolved": 1}}
    assert reread["rounds"] == 1
    assert engine["routing"]["context"]["cite"]["groups_asked_no_source"] == 1
    assert engine["evidence_by_path"]["/note"] == {"state": "unresolved", "reason": "insufficient"}
    assert engine["evidence_by_path"]["/dispute"]["reason"] == "conflict"


@pytest.mark.asyncio
async def test_no_missing_source_values_skip_cite_entirely(monkeypatch):
    """没有缺出处的值：一次调用都不多，cite.status 为 skipped_no_values。"""
    _full_window(monkeypatch)
    source = {"pages": [{"page_no": 1, "blocks": [
        {"id": "p1-b1", "type": "text", "text": "项目名称：示例研究", "reading_order": 1},
    ]}]}
    schema = {"type": "object", "properties": {"name": {"type": "string"}},
              "additionalProperties": False}
    _patch_env(monkeypatch, parse_row=_parse_row(source), llm_responses=[
        _draft({"name": "示例研究"}, {"/name": _proof("p1-b1", "示例研究")}),
    ])

    await extract_service.handle_extract_job(_task_job(schema))
    payload, engine = _committed_ok()

    assert payload == {"name": "示例研究"}
    assert extract_service.invoke_llm.await_count == 1
    assert engine["routing"]["context"]["cite"] == {
        "version": "evidence-cite-v1", "groups": 0, "batches": 0, "groups_cited": 0,
        "groups_asked_no_source": 0, "groups_unasked": 0, "groups_over_cap": 0,
        "discarded_blocks": 0, "status": "skipped_no_values"}
    assert [call["unit"] for call in engine["usage"]["calls"]] == ["doc"]


@pytest.mark.asyncio
@pytest.mark.parametrize("denial,succeeds", [("requests_exhausted", True), ("claim_lost", False)])
async def test_cite_gate_denial_separates_an_exhausted_quota_from_losing_control(monkeypatch, denial, succeeds):
    """额度用完只跳过选出处和补读；失去任务控制权时任务失败。"""
    _full_window(monkeypatch)
    source = _owner_source()
    source["pages"][0]["blocks"][0]["text"] += " unverified 未注明"
    _patch_env(monkeypatch, parse_row=_parse_row(source), llm_responses=[_draft(
        {"owner": "Alice", "unverified": "invented"},
        {"/owner": _proof("p1-b1", "Alice"), "/unverified": _proof("p9-b9", "invented")},
    )])

    async def consume(*args):
        # The draft is allowed; the citation gate is denied.
        return {"allowed": extract_service.invoke_llm.await_count < 1,
                "reason": denial, "requests_used": None}

    monkeypatch.setattr(extract_service, "consume_extract_request", AsyncMock(side_effect=consume))
    await extract_service.handle_extract_job(_task_job(_owner_schema(["string", "null"])))

    assert extract_service.invoke_llm.await_count == 1
    commits = extract_service.commit_extract_job.await_args_list
    if not succeeds:
        assert not any("extract_data" in commit.kwargs for commit in commits)
        return
    data, engine = _committed_ok()
    assert data.get("owner") == "Alice" and data.get("unverified") is None
    context = engine["routing"]["context"]
    assert context["cite"] == {"version": "evidence-cite-v1", "status": "failed",
                               "stop_reason": "budget_requests_exhausted"}
    assert context["reread"]["stop_reason"] == "budget_requests_exhausted"


@pytest.mark.asyncio
async def test_cite_trace_and_routing_carry_no_values_or_source_text(monkeypatch):
    """trace["cite"] 与 routing 里的 cite 只记录计数，不记录值和原文。"""
    _full_window(monkeypatch)
    source = {"pages": [{"page_no": 1, "blocks": [
        {"id": "p1-b1", "type": "text", "text": "项目名称：示例研究", "reading_order": 1},
        {"id": "p1-b2", "type": "text", "text": "本试验计划入组 120 例受试者。", "reading_order": 2},
    ]}]}
    schema = {"type": "object", "properties": {
        "name": {"type": "string"},
        "enrollment": {"type": "string", "description": "计划入组的受试者例数"},
    }, "required": ["name"], "additionalProperties": False}
    _patch_env(monkeypatch, parse_row=_parse_row(source), llm_responses=[
        _draft({"name": "示例研究", "enrollment": "目标入组 120 例"},
               {"/name": _proof("p1-b1", "示例研究")}),
        _cite([{"id": 1, "blocks": ["p1-b2"]}]),
    ])

    await extract_service.handle_extract_job(_task_job(schema))
    _, engine = _committed_ok()

    cite = engine["routing"]["context"]["cite"]
    serialized = json.dumps(cite, ensure_ascii=False)
    for fragment in ("目标入组", "计划入组", "受试者", "示例研究"):
        assert fragment not in serialized
    cite_call = next(call for call in engine["usage"]["calls"] if call["unit"] == "evidence-cite")
    assert "content" not in cite_call and "messages" not in cite_call


_SOURCES_OFF_SOURCE = {"pages": [{"page_no": 1, "blocks": [
    {"id": "p1-b1", "type": "text", "text": "项目名称：示例研究", "reading_order": 1},
    {"id": "p1-b2", "type": "text", "text": "研究设计概述：采用随机对照。", "reading_order": 2},
]}]}
_SOURCES_OFF_SCHEMA = {"type": "object", "properties": {
    "name": {"type": "string"},
    "summary": {"type": "string", "description": "研究设计概述"},
    "note": {"type": ["string", "null"]},
}, "required": ["name", "summary"], "additionalProperties": False}
_SOURCES_OFF_DATA = {"name": "示例研究", "summary": "随机对照研究", "note": None}


def _sources_off_job():
    job = _task_job(_SOURCES_OFF_SCHEMA)
    job["execution_spec"]["effective_params"]["cite_sources"] = False
    return job


@pytest.mark.asyncio
async def test_cite_sources_off_keeps_summarized_and_empty_values_without_citing(monkeypatch):
    """关闭出处：模型只回 data，归纳值和空值照常返回，只有一次调用，引擎不存证据。"""
    _full_window(monkeypatch)
    _patch_env(monkeypatch, parse_row=_parse_row(_SOURCES_OFF_SOURCE), llm_responses=[
        _llm_result(json.dumps({"data": _SOURCES_OFF_DATA}, ensure_ascii=False)),
    ])
    await extract_service.handle_extract_job(_sources_off_job())
    payload, engine = _committed_ok()

    assert payload == _SOURCES_OFF_DATA
    assert extract_service.invoke_llm.await_count == 1
    messages = extract_service.invoke_llm.await_args.args[0]
    prompt = json.dumps(messages, ensure_ascii=False)
    assert "__from__" not in prompt and "evidence" not in prompt and "来源" not in prompt
    assert engine["evidence_status"] == "not_requested"
    assert "evidence_by_path" not in engine
    assert engine["routing"]["context"]["cite"] == {
        "version": "evidence-cite-v1", "status": "skipped_not_requested"}
    assert [call["unit"] for call in engine["usage"]["calls"]] == ["doc"]


@pytest.mark.asyncio
async def test_cite_sources_on_asks_for_the_missing_source_with_one_extra_call(monkeypatch):
    """同一输入保持默认：缺出处的归纳值触发一次选出处。"""
    _full_window(monkeypatch)
    _patch_env(monkeypatch, parse_row=_parse_row(_SOURCES_OFF_SOURCE), llm_responses=[
        _draft(_SOURCES_OFF_DATA, {}),
        _cite([{"id": 1, "blocks": ["p1-b2"]}]),
    ])
    await extract_service.handle_extract_job(_task_job(_SOURCES_OFF_SCHEMA))
    payload, engine = _committed_ok()

    assert payload == _SOURCES_OFF_DATA
    assert extract_service.invoke_llm.await_count == 2
    assert [call["unit"] for call in engine["usage"]["calls"]] == ["doc", "evidence-cite"]
    assert engine["routing"]["context"]["cite"]["groups_cited"] == 1
    assert engine["evidence_by_path"]["/summary"]["state"] == "supported"


@pytest.mark.asyncio
async def test_cite_sources_off_keeps_the_source_precision_of_a_month_date(monkeypatch):
    """关闭出处时程序定位照常跑，只写到年月的日期仍按原文精度交付。"""
    _full_window(monkeypatch)
    text = "owner Alice。预计在 2031年 12 月末例受试者完成末次访视。"
    source = {"pages": [{"page_no": 31, "blocks": [
        {"id": "p31-b5", "type": "text", "text": text, "reading_order": 1}]}]}
    schema = {"type": "object", "properties": {
        "owner": {"type": "string"},
        "end_date": {"type": "string", "format": "date", "description": "计划结束日期"},
    }, "required": ["owner"], "additionalProperties": False}
    job = _task_job(schema)
    job["execution_spec"]["effective_params"]["cite_sources"] = False
    _patch_env(monkeypatch, parse_row=_parse_row(source), llm_responses=[
        _llm_result(json.dumps({"data": {"owner": "Alice", "end_date": "2031-12-31"}},
                               ensure_ascii=False)),
    ])
    await extract_service.handle_extract_job(job)
    payload, engine = _committed_ok()

    assert payload == {"owner": "Alice", "end_date": "2031-12"}
    assert extract_service.invoke_llm.await_count == 1
    assert engine["routing"]["context"]["date_precision_from_source"] == ["/end_date"]
    assert "evidence_by_path" not in engine
