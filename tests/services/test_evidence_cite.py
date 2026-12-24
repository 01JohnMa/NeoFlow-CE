"""Unit tests for the evidence-citation step between verification and the targeted reread."""
import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from services import evidence_cite
from services.evidence import verify_task_evidence
from services.evidence_cite import (
    MAX_OUTPUT_TOKENS,
    _cite_group,
    _plan_batches,
    build_cite_items,
    cite_task_evidence,
)
from services.extract_service import ExtractFailure
from services.llm_invoke import LLMResult


def _response(content='{"items": []}'):
    return LLMResult(content=content, finish_reason="stop", model="test-model",
                     input_tokens=10, output_tokens=5, request_id="req-1")


def _gate():
    gate = AsyncMock()

    async def allow(stage):
        assert stage == "evidence_cite"

    gate.side_effect = allow
    return gate


@pytest.mark.parametrize(("path", "group"), [
    ("/requirements/3/text", "/requirements/3"),
    ("/requirements/3/nature", "/requirements/3"),
    ("/tags/0", "/tags/0"),
    ("/months/value", "/months"),
    ("/months/unit", "/months"),
    ("/a/b/2/c", "/a/b/2"),
])
def test_cite_group_is_the_prefix_through_the_last_array_index_or_the_top_field(path, group):
    assert _cite_group(path) == group


def _months_setup():
    schema = {"type": "object", "properties": {
        "months": {"type": "object", "description": "研究周期", "properties": {
            "value": {"type": "number"}, "unit": {"type": "string"}}}}}
    payload = {"months": {"value": 18, "unit": "月"}}
    issues = [{"path": "/months/value", "reason": "insufficient", "refs": []},
              {"path": "/months/unit", "reason": "insufficient", "refs": []}]
    return schema, payload, issues


def test_short_number_candidates_rank_description_related_blocks_first():
    schema, payload, issues = _months_setup()
    blocks = {
        "p1-b1": {"page_no": 1, "type": "text", "body": "第 18 页目录"},
        "p1-b2": {"page_no": 1, "type": "text", "body": "共 18 家研究中心"},
        "p1-b3": {"page_no": 1, "type": "text", "body": "研究周期为 18 个月"},
    }
    items, grouped, paths = build_cite_items(schema, payload, {}, {}, issues, blocks)
    assert sorted(paths) == ["/months/unit", "/months/value"]
    assert list(grouped) == ["/months"]
    [item] = items
    assert item["value"] == {"value": 18, "unit": "月"}
    assert set(item["candidates"]) == {"p1-b1", "p1-b2", "p1-b3"}
    # All three blocks write the number, but the block matching the field description leads.
    assert item["candidates"][0] == "p1-b3"
    assert item["candidates"][1] == "p1-b2"
    assert "18" in item["excerpts"]["p1-b3"]


def test_excerpt_starts_near_a_short_value_and_near_the_best_line_otherwise():
    schema, payload, issues = _months_setup()
    marker = "研究周期为 18 个月"
    body = "无关" * 75 + marker + "后续" * 100
    blocks = {"p1-b1": {"page_no": 1, "type": "text", "body": body}}
    items, _, _ = build_cite_items(schema, payload, {}, {}, issues, blocks)
    excerpt = items[0]["excerpts"]["p1-b1"]
    assert len(excerpt) <= 300 and marker in excerpt

    schema = {"type": "object", "properties": {
        "period": {"type": "string", "description": "研究周期"}}}
    payload = {"period": "为期十八个月整"}
    issues = [{"path": "/period", "reason": "insufficient", "refs": []}]
    lines = "无关内容" * 80 + "\n" + marker
    blocks = {"p1-b1": {"page_no": 1, "type": "text", "body": lines}}
    items, _, _ = build_cite_items(schema, payload, {}, {}, issues, blocks)
    excerpt = items[0]["excerpts"]["p1-b1"]
    assert excerpt.startswith(marker)


def test_excerpt_of_a_long_table_shows_the_row_matching_the_field_not_the_first_hit():
    schema = {"type": "object", "properties": {
        "slugs": {"type": "string", "description": "NET BARRELS for identifiable slugs credited to leases"}}}
    payload = {"slugs": "0"}
    issues = [{"path": "/slugs", "reason": "insufficient", "refs": []}]
    target = "9. Liquid hydrocarbons received as identifiable slugs credited to leases | 0"
    rows = ["3. Water received from producing properties | 17022",
            *(f"{number}. Unrelated reporting line with some longer printed wording | 0" for number in range(4, 9)),
            target, "10. Remaining amount allocated back to properties | 0"]
    body = "\n".join(rows)
    assert body.index(target) > 300
    blocks = {"p1-b1": {"page_no": 1, "type": "table", "body": body}}
    items, _, _ = build_cite_items(schema, payload, {}, {}, issues, blocks)
    excerpt = items[0]["excerpts"]["p1-b1"]
    assert len(excerpt) <= 300 and target in excerpt


async def _run_cite(schema, payload, blocks, draft, invoke, gate=None, timeout=600):
    evidence, issues = verify_task_evidence(schema, payload, draft, blocks, coverage="full")
    calls = []
    result = await cite_task_evidence(
        schema, payload, evidence, draft, issues, blocks, invoke=invoke,
        request_gate=gate or _gate(), timeout=timeout, calls=calls,
        coverage="full",
    )
    return result, calls


@pytest.mark.asyncio
async def test_one_answer_writes_supports_to_both_leaves_of_the_member_and_verifies_pages():
    schema = {"type": "object", "properties": {"requirements": {"type": "array", "items": {
        "type": "object", "properties": {"text": {"type": "string"}, "nature": {"type": "string"}}}}}}
    payload = {"requirements": [{"text": "既往曾使用同类药物", "nature": "软性"}]}
    blocks = {"p1-b1": {"page_no": 1, "type": "text", "body": "既往接受过同类药物治疗（排除标准）"}}
    sent = []

    async def invoke(messages, **options):
        sent.append((messages, options))
        return _response(json.dumps({"items": [{"id": 1, "blocks": ["p1-b1"]}]}))

    result, calls = await _run_cite(schema, payload, blocks, {}, invoke)
    assert result["asked_unresolved"] == set()
    assert result["trace"] == {
        "version": "evidence-cite-v1", "groups": 1, "batches": 1, "groups_cited": 1,
        "groups_asked_no_source": 0, "groups_unasked": 0, "groups_over_cap": 0,
        "discarded_blocks": 0, "status": "completed"}
    for path in ("/requirements/0/text", "/requirements/0/nature"):
        entry = result["evidence"][path]
        assert entry["state"] == "supported" and entry["reason"] is None
        assert entry["supports"][0]["block_id"] == "p1-b1"
        assert entry["supports"][0]["page_no"] == 1
    assert len(calls) == 1
    assert calls[0]["unit"] == "evidence-cite" and calls[0]["status"] == "completed"
    assert calls[0]["prompt_sha256"] == evidence_cite.fingerprint(sent[0][0])
    assert sent[0][1]["json_mode"] is True and sent[0][1]["temperature"] == 0.0
    assert sent[0][1]["thinking"] == "disabled"
    assert sent[0][1]["max_output_tokens"] == MAX_OUTPUT_TOKENS
    assert json.loads(sent[0][0][1]["content"]) == {"items": [{
        "id": 1, "field": "requirements", "description": "nature text",
        "value": payload["requirements"][0],
        "candidates": {"p1-b1": "既往接受过同类药物治疗（排除标准）"}}]}


@pytest.mark.asyncio
async def test_out_of_candidate_block_is_discarded_and_the_value_stays_without_a_source():
    schema = {"type": "object", "properties": {
        "note": {"type": "string", "description": "备注要点"}}}
    payload = {"note": "无依据值"}
    blocks = {
        "p1-b1": {"page_no": 1, "type": "text", "body": "note 备注与要点说明"},
        "p1-b2": {"page_no": 1, "type": "text", "body": "完全无关的正文"},
    }

    async def invoke(messages, **options):
        return _response(json.dumps({"items": [{"id": 1, "blocks": ["p1-b2"]}]}))

    result, calls = await _run_cite(schema, payload, blocks, {}, invoke)
    assert result["asked_unresolved"] == {"/note"}
    assert result["evidence"]["/note"]["state"] == "unresolved"
    assert result["trace"]["discarded_blocks"] == 1
    assert result["trace"]["groups_cited"] == 0
    assert result["trace"]["groups_asked_no_source"] == 1
    assert calls[0]["discarded_blocks"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [
    '{"items": []}',
    '{"items": [{"id": 999, "blocks": ["p1-b1"]}]}',
])
async def test_empty_or_missing_answer_counts_asked_without_source(content):
    schema = {"type": "object", "properties": {"note": {"type": "string"}}}
    payload = {"note": "无依据值"}
    blocks = {"p1-b1": {"page_no": 1, "type": "text", "body": "note 备注说明"}}

    async def invoke(messages, **options):
        return _response(content)

    result, _ = await _run_cite(schema, payload, blocks, {}, invoke)
    assert result["asked_unresolved"] == {"/note"}
    assert result["trace"]["groups_asked_no_source"] == 1
    assert result["trace"]["groups_cited"] == 0
    assert result["trace"]["status"] == "completed"
    assert result["evidence"]["/note"]["state"] == "unresolved"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["invalid_json", "request_error"])
async def test_invalid_json_and_request_failure_leave_groups_unasked(failure):
    schema = {"type": "object", "properties": {"note": {"type": "string"}}}
    payload = {"note": "无依据值"}
    blocks = {"p1-b1": {"page_no": 1, "type": "text", "body": "note 备注说明"}}

    async def invoke(messages, **options):
        if failure == "request_error":
            raise RuntimeError("secret-api-key=real-secret")
        return _response("not json")

    result, calls = await _run_cite(schema, payload, blocks, {}, invoke)
    assert result["asked_unresolved"] == set()
    assert result["trace"]["status"] == "failed"
    assert result["trace"]["groups_unasked"] == 1
    assert result["trace"]["groups_asked_no_source"] == 0
    assert result["issues"] == [{"path": "/note", "reason": "insufficient", "refs": []}]
    assert len(calls) == 1
    assert calls[0]["status"] == ("request_failed" if failure == "request_error" else "response_rejected")
    assert "real-secret" not in json.dumps(calls)


@pytest.mark.asyncio
async def test_gate_failure_and_cancellation_keep_their_control_flow():
    schema = {"type": "object", "properties": {"note": {"type": "string"}}}
    payload = {"note": "无依据值"}
    blocks = {"p1-b1": {"page_no": 1, "type": "text", "body": "note 备注说明"}}
    evidence, issues = verify_task_evidence(schema, payload, {}, blocks, coverage="full")

    async def reject(stage):
        raise ExtractFailure("claim_lost", "evidence_cite")

    async def invoke(*args, **kwargs):
        pytest.fail("the model must not be called after a gate failure")

    with pytest.raises(ExtractFailure) as caught:
        await cite_task_evidence(schema, payload, evidence, {}, issues, blocks, invoke=invoke,
                                 request_gate=reject, timeout=600, calls=[], coverage="full")
    assert caught.value.reason == "claim_lost"

    async def cancel(*args, **kwargs):
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError) as caught:
        await cite_task_evidence(schema, payload, evidence, {}, issues, blocks, invoke=cancel,
                                 request_gate=_gate(), timeout=600, calls=[], coverage="full")
    assert caught.value.call_record["status"] == "cancelled"


def _item(index):
    return {"id": index, "group": f"/f{index}", "members": [f"/f{index}"],
            "field": f"f{index}", "description": "", "value": "v",
            "candidates": ["p1-b1"], "excerpts": {"p1-b1": "x"}}


def test_plan_batches_splits_over_30_groups_and_caps_at_four_batches():
    batches, over_cap = _plan_batches([_item(index) for index in range(31)], MAX_OUTPUT_TOKENS)
    assert [len(batch) for batch in batches] == [30, 1] and over_cap == []
    batches, over_cap = _plan_batches([_item(index) for index in range(121)], MAX_OUTPUT_TOKENS)
    assert [len(batch) for batch in batches] == [30, 30, 30, 30]
    assert [item["id"] for item in over_cap] == [120]


def test_batch_over_the_context_window_splits_in_half_within_the_cap(monkeypatch):
    monkeypatch.setattr(evidence_cite.settings, "LLM_CONTEXT_WINDOW_TOKENS", 12000)

    def fits(prompt, *, context_window, max_output_tokens, margin_ratio=0.1):
        return len(prompt) <= context_window - max_output_tokens - int(context_window * margin_ratio)

    monkeypatch.setattr(evidence_cite, "fits_context", fits)
    items = [{**_item(index), "description": "长" * 600} for index in range(31)]
    batches, over_cap = _plan_batches(items, MAX_OUTPUT_TOKENS)
    assert len(batches) == 4
    assert [len(batch) for batch in batches] == [7, 8, 7, 8]
    assert [item["id"] for item in over_cap] == [30]


@pytest.mark.asyncio
async def test_more_than_30_groups_are_split_into_parallel_batches_with_one_record_each():
    schema = {"type": "object", "properties": {
        f"f{index}": {"type": "string"} for index in range(31)}}
    payload = {f"f{index}": f"v{index}" for index in range(31)}
    blocks = {"p1-b1": {"page_no": 1, "type": "text",
                        "body": " ".join(f"f{index} v{index}" for index in range(31))}}
    evidence, issues = verify_task_evidence(schema, payload, {}, blocks, coverage="full")

    async def invoke(messages, **options):
        sent = json.loads(messages[1]["content"])
        ids = [item["id"] for item in sent["items"]]
        return _response(json.dumps({"items": [{"id": item_id, "blocks": ["p1-b1"]}
                                               for item_id in ids]}))

    gate = AsyncMock()
    calls = []
    result = await cite_task_evidence(schema, payload, evidence, {}, issues, blocks, invoke=invoke,
                                      request_gate=gate, timeout=600, calls=calls,
                                      coverage="full")
    assert gate.await_count == 2
    assert len(calls) == 2 and [call["unit"] for call in calls] == ["evidence-cite", "evidence-cite"]
    assert result["trace"]["batches"] == 2 and result["trace"]["groups_cited"] == 31
    assert result["trace"]["status"] == "completed"
    assert all(entry["state"] == "supported" for entry in result["evidence"].values())
    assert sum(call["group_count"] for call in calls) == 31


@pytest.mark.asyncio
async def test_trace_and_calls_never_carry_values_or_source_text():
    schema = {"type": "object", "properties": {
        "note": {"type": "string", "description": "备注要点"}}}
    payload = {"note": "无依据值"}
    blocks = {"p1-b1": {"page_no": 1, "type": "text", "body": "note 备注说明，原文正文片段"}}

    async def invoke(messages, **options):
        return _response('{"items": [{"id": 1, "blocks": ["p1-b1"]}]}')

    result, calls = await _run_cite(schema, payload, blocks, {}, invoke)
    serialized = json.dumps(result["trace"], ensure_ascii=False) + json.dumps(calls, ensure_ascii=False)
    assert "无依据值" not in serialized
    assert "原文正文片段" not in serialized
    assert "p1-b1" not in json.dumps(result["trace"], ensure_ascii=False)
