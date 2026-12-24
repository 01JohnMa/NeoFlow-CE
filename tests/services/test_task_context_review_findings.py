"""Regressions for task-context-v2 gaps found in code review."""
import json

import pytest

from services import extract_service
from services.context_queries import build_context_query_messages
from tests.services.test_extract_service import _job, _llm_result, _parse_row, _patch_env


def _proof(block_id, quote):
    return {"state": "supported", "reason": None,
            "supports": [{"block_id": block_id, "quote": quote}], "context": []}


def _draft(data, evidence):
    return _llm_result(json.dumps({"data": data, "evidence": evidence}, ensure_ascii=False))


async def _run_two_products(monkeypatch, strength_b_block):
    """Two correct products; only B.strength's evidence reference differs between callers."""
    monkeypatch.setattr(extract_service.settings, "EXTRACT_THINKING", "disabled")
    monkeypatch.setattr(extract_service.settings, "LLM_CONTEXT_WINDOW_TOKENS", 128000)
    monkeypatch.setattr(extract_service.settings, "LLM_MAX_OUTPUT_TOKENS", 8000)
    source = {"pages": [{"page_no": 1, "blocks": [
        {"id": "p1-b1", "type": "text", "text": "Drug A 40mg/ml. Drug B 20mg/ml.", "reading_order": 1}]}]}
    schema = {"type": "object", "additionalProperties": False, "properties": {"products": {
        "type": "array", "items": {"type": "object", "additionalProperties": False, "properties": {
            "name": {"type": "string"}, "strength": {"type": "string"}}}}}}
    products = [{"name": "Drug A", "strength": "40mg/ml"}, {"name": "Drug B", "strength": "20mg/ml"}]
    evidence = {"/products/0/name": _proof("p1-b1", "Drug A"),
                "/products/0/strength": _proof("p1-b1", "40mg/ml"),
                "/products/1/name": _proof("p1-b1", "Drug B"),
                "/products/1/strength": _proof(strength_b_block, "20mg/ml")}
    _patch_env(monkeypatch, parse_row=_parse_row(source), llm_responses=[
        _draft({"products": products}, evidence),
        _llm_result("not json"),  # citation call fails: the reread flow below is exercised as before
        _draft({}, {}),
        _draft({}, {}),
    ])
    job = _job(schema=schema)
    job["execution_spec"]["effective_params"]["context_policy"] = "task-context-v2"
    await extract_service.handle_extract_job(job)
    return extract_service.commit_extract_job.await_args


@pytest.mark.asyncio
async def test_control_valid_references_keep_both_products(monkeypatch):
    call = await _run_two_products(monkeypatch, strength_b_block="p1-b1")
    assert call.args[3] == "ok"
    assert [item["name"] for item in call.kwargs["extract_data"]["products"]] == ["Drug A", "Drug B"]


@pytest.mark.asyncio
async def test_one_bad_leaf_reference_clears_only_that_leaf(monkeypatch):
    call = await _run_two_products(monkeypatch, strength_b_block="p9-b9")
    assert call.args[3] == "ok"
    assert call.kwargs["extract_data"]["products"] == [
        {"name": "Drug A", "strength": "40mg/ml"}, {"name": "Drug B"}]
    evidence = call.kwargs["engine"]["evidence_by_path"]
    assert evidence["/products/1/strength"]["state"] == "unresolved"
    assert evidence["/products/1/name"]["state"] == "supported"
    assert evidence["/products/0/strength"]["state"] == "supported"
    # The reread left the suspected field out twice: asked again, then reported as not completed.
    assert extract_service.invoke_llm.await_count == 4
    reread = call.kwargs["engine"]["routing"]["context"]["reread"]
    assert reread["review_status"] == "not_completed" and reread["stop_reason"] == "review_incomplete"


@pytest.mark.asyncio
async def test_one_bad_list_member_reference_removes_only_that_member(monkeypatch):
    monkeypatch.setattr(extract_service.settings, "EXTRACT_THINKING", "disabled")
    monkeypatch.setattr(extract_service.settings, "LLM_CONTEXT_WINDOW_TOKENS", 128000)
    monkeypatch.setattr(extract_service.settings, "LLM_MAX_OUTPUT_TOKENS", 8000)
    source = {"pages": [{"page_no": 1, "blocks": [
        {"id": "p1-b1", "type": "text", "text": "Sites: Beijing and Shanghai.", "reading_order": 1}]}]}
    schema = {"type": "object", "additionalProperties": False, "properties": {
        "sites": {"type": "array", "items": {"type": "string"}}}}
    evidence = {"/sites/0": _proof("p1-b1", "Beijing"), "/sites/1": _proof("p9-b9", "Shanghai")}
    _patch_env(monkeypatch, parse_row=_parse_row(source), llm_responses=[
        _draft({"sites": ["Beijing", "Shanghai"]}, evidence),
        _llm_result("not json"),  # citation call fails: the reread flow below is exercised as before
        _draft({}, {}), _draft({}, {})])
    job = _job(schema=schema)
    job["execution_spec"]["effective_params"]["context_policy"] = "task-context-v2"
    await extract_service.handle_extract_job(job)
    call = extract_service.commit_extract_job.await_args
    assert call.args[3] == "ok"
    assert call.kwargs["extract_data"]["sites"] == ["Beijing"]
    stored = call.kwargs["engine"]["evidence_by_path"]
    assert stored["/sites/0"]["state"] == "supported"
    assert stored["/sites"] == {"state": "unresolved", "reason": "insufficient", "removed_members": 1}


def _long_source(pages, blocks_per_page=14):
    return {"engine": {}, "pages": [
        {"page_no": page, "blocks": [
            {"id": f"p{page}-b{block}", "type": "paragraph_title" if block == 1 and page % 5 == 1 else "text",
             "reading_order": block, "text": f"第{page}页第{block}段 研究药物 剂量 方案编号 适应症"}
            for block in range(1, blocks_per_page + 1)]}
        for page in range(1, pages + 1)]}


def _fields(count, description_length):
    return {"type": "object", "additionalProperties": False, "properties": {
        f"字段{index}": {"type": "string",
                       "description": ("请抽取该字段对应的值" * 40)[:description_length]}
        for index in range(count)}}


def test_planner_accepts_a_realistic_field_list_on_a_200_page_document(monkeypatch):
    monkeypatch.setattr(extract_service.settings, "LLM_CONTEXT_WINDOW_TOKENS", 128000)
    _, record = build_context_query_messages(_long_source(200), _fields(30, 100))
    assert record["outline_pages"] == list(range(1, 201))
