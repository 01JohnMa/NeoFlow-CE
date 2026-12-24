"""逐字字段回块范围（x-neoflow-verbatim）走完整任务流程：模型按模型侧 schema 回 {start,end}，
平台切出正文替换，范围作为该字段的来源进入核验。"""

import asyncio
from unittest.mock import AsyncMock

import pytest

from services import extract_service
from tests.services.test_task_extraction_execution import _draft, _full_window, _proof


def _schema():
    return {"type": "object", "properties": {
        "owner": {"type": "string"},
        "criteria": {"type": "string", "description": "入选标准原文", "x-neoflow-verbatim": True},
    }, "required": ["owner"], "additionalProperties": False}


RANGE = {"start": "p3-b2", "start_text": "1. 年龄≥18 周岁", "end": "p3-b3", "end_text": "自愿签署知情同意书"}


def _source():
    return {"pages": [{"page_no": 3, "blocks": [
        {"id": "p3-b1", "type": "text", "text": "入选标准：", "reading_order": 1},
        {"id": "p3-b2", "type": "text", "text": "1. 年龄≥18 周岁", "reading_order": 2},
        {"id": "p3-b3", "type": "text", "text": "2. 自愿签署知情同意书", "reading_order": 3},
        {"id": "p3-b4", "type": "text", "text": "负责人：Alice", "reading_order": 4},
    ]}]}


async def _run(monkeypatch, response):
    _full_window(monkeypatch)
    monkeypatch.setattr(extract_service, "invoke_llm", AsyncMock(side_effect=response if isinstance(response, list) else [response]))
    monkeypatch.setattr(extract_service, "consume_extract_request",
                        AsyncMock(return_value={"allowed": True, "reason": None, "requests_used": None}))
    return await extract_service.run_task_extraction(
        spec={"target": "per_doc", "data_schema": _schema(), "schema_source": "data_schema",
              "context_policy": "task-context-v2"},
        parse_data=_source(), job_id="job", worker_id="worker", attempts=1,
        lost=asyncio.Event(), usage={"requests": 0}, deadline=None,
        request_gate=AsyncMock(), calls=[],
    )


def _prompt_seen(monkeypatch):
    return extract_service.invoke_llm.await_args_list[0].args[0]


@pytest.mark.asyncio
async def test_range_answer_becomes_the_sliced_text_with_the_range_as_its_source(monkeypatch):
    result = await _run(monkeypatch, _draft(
        {"owner": "Alice", "criteria": RANGE},
        {"/owner": _proof("p3-b4", "负责人：Alice"), "/criteria": _proof("p3-b1", "入选标准：")},
    ))
    assert result["payload"] == {"owner": "Alice", "criteria": "1. 年龄≥18 周岁\n2. 自愿签署知情同意书"}
    assert result["raw_payload"]["criteria"] == RANGE
    assert result["verbatim_stats"]["sliced"] == 1
    entry = result["evidence"]["/criteria"]
    assert entry["state"] == "supported" and entry["reason"] is None
    assert [ref["block_id"] for ref in entry["supports"]] == ["p3-b2", "p3-b3"]
    assert result["evidence"]["/owner"]["state"] == "supported"


@pytest.mark.asyncio
async def test_the_model_is_shown_a_block_range_not_a_string(monkeypatch):
    await _run(monkeypatch, _draft({"owner": "Alice", "criteria": None}, {"/owner": _proof("p3-b4", "x")}))
    user = _prompt_seen(monkeypatch)[-1]["content"]
    shown = user.split("## Schema\n", 1)[1].split("\n\n## 抽取目标", 1)[0]
    assert '"start"' in shown and '"end"' in shown and "不要抄写正文" in shown
    assert "x-neoflow-verbatim" not in shown


@pytest.mark.asyncio
async def test_start_and_end_records_are_folded_into_the_field(monkeypatch):
    result = await _run(monkeypatch, _draft(
        {"owner": "Alice", "criteria": RANGE},
        {"/owner": _proof("p3-b4", "负责人：Alice"),
         "/criteria/start": _proof("p3-b1", "入选标准："), "/criteria/end": _proof("p3-b3", "知情同意书")},
    ))
    assert set(result["evidence"]) == {"/owner", "/criteria"}
    assert [ref["block_id"] for ref in result["evidence"]["/criteria"]["supports"]] == ["p3-b2", "p3-b3"]


@pytest.mark.asyncio
async def test_a_text_answer_for_a_marked_field_is_aligned_to_the_source(monkeypatch):
    # The model ignored the range form: its text is kept (aligned to the source), its own record stays.
    result = await _run(monkeypatch, _draft(
        {"owner": "Alice", "criteria": "1. 年龄≥18周岁 2. 自愿签署知情同意书"},
        {"/owner": _proof("p3-b4", "负责人：Alice"), "/criteria": _proof("p3-b2", "年龄")},
    ))
    assert result["payload"]["criteria"] == "1. 年龄≥18周岁 2. 自愿签署知情同意书"
    assert result["verbatim_stats"]["sliced"] == 0 and result["verbatim_stats"]["snapped"] == 1
    assert result["evidence"]["/criteria"]["state"] == "supported"


@pytest.mark.asyncio
async def test_a_range_that_does_not_match_the_source_is_asked_again_as_text(monkeypatch):
    # A wrong range must not silently return part of the text: the field alone is copied out in a second call.
    wrong = {"start": "p3-b2", "start_text": "模型编的开头", "end": "p3-b3", "end_text": "知情同意书"}
    answers = [
        _draft({"owner": "Alice", "criteria": wrong}, {"/owner": _proof("p3-b4", "负责人：Alice")}),
        _draft({"criteria": "1. 年龄≥18 周岁\n2. 自愿签署知情同意书"}, {"/criteria": _proof("p3-b2", "年龄")}),
    ]
    result = await _run(monkeypatch, answers)
    assert result["payload"] == {"owner": "Alice", "criteria": "1. 年龄≥18 周岁\n2. 自愿签署知情同意书"}
    assert result["verbatim_stats"]["failed"] == [
        {"key": "criteria", "reason": "anchor_not_found", "recopied": True}]
    first, second = extract_service.invoke_llm.await_args_list
    shown = second.args[0][-1]["content"].split("## Schema\n", 1)[1].split("\n\n## 抽取目标", 1)[0]
    assert '"criteria"' in shown and '"owner"' not in shown and "start_text" not in shown
    assert "请直接写出该字段的完整原文" in second.args[0][-1]["content"]


@pytest.mark.asyncio
async def test_a_second_unusable_answer_leaves_the_field_out(monkeypatch):
    wrong = {"start": "p3-b2", "start_text": "模型编的开头", "end": "p3-b3", "end_text": "知情同意书"}
    result = await _run(monkeypatch, [
        _draft({"owner": "Alice", "criteria": wrong}, {"/owner": _proof("p3-b4", "负责人：Alice")}),
        _draft({"criteria": None}, {}),
    ])
    assert result["payload"] == {"owner": "Alice"}
    assert result["evidence"]["/criteria"]["state"] == "no_support"
    assert len(extract_service.invoke_llm.await_args_list) == 2


def test_a_range_outside_what_the_unit_showed_is_not_sliced():
    # Page routing, segmentation or an inventing model must not fetch text the model never read.
    from services.extract_service import decode_range_answers
    value = {"owner": "Alice", "criteria": {**RANGE, "end": "p3-b4", "end_text": "负责人：Alice"}}
    decoded, failed = decode_range_answers(
        _schema(), value, {"/criteria/start": {"state": "supported"}}, _source(),
        visible_blocks={"p3-b2", "p3-b3"},
    )
    assert decoded == {} and "criteria" not in value
    assert failed == [{"key": "criteria", "reason": "anchor_not_found"}]
    value = {"owner": "Alice", "criteria": dict(RANGE)}
    decoded, failed = decode_range_answers(_schema(), value, {}, _source(), visible_blocks={"p3-b2", "p3-b3"})
    assert decoded["criteria"]["text"] == "1. 年龄≥18 周岁\n2. 自愿签署知情同意书" and failed == []


def test_the_slice_uses_the_text_the_model_was_shown():
    # Inline TeX is rendered as plain characters in the prompt, and an equation block shows its formula.
    from services.extract_service import decode_range_answers
    source = _source()
    source["pages"][0]["blocks"][1]["text"] = r"1. 年龄 $\geq$ 18 周岁"
    source["pages"][0]["blocks"].insert(2, {
        "id": "p3-b9", "type": "equation", "latex": "BMI<30", "reading_order": 2.5})
    value = {"criteria": {**RANGE, "start_text": "1. 年龄 ≥ 18"}}
    decode_range_answers(_schema(), value, {}, source)
    assert value["criteria"] == "1. 年龄 ≥ 18 周岁\nBMI<30\n2. 自愿签署知情同意书"


@pytest.mark.asyncio
async def test_a_slip_in_the_member_source_key_is_fixed_without_a_second_call(monkeypatch):
    from tests.services.test_task_extraction_execution import _llm_result
    text = ('{"data":{"owner":"Alice","criteria":null,"items":[{"__from__["p3-b4"],"name":"Alice"}]},'
            '"evidence":{"/owner":["p3-b4"]}}')
    schema = _schema()
    schema["properties"]["items"] = {"type": "array", "items": {
        "type": "object", "properties": {"name": {"type": "string"}}}}
    monkeypatch.setitem(globals(), "_schema", lambda: schema)
    result = await _run(monkeypatch, _llm_result(text))
    assert result["payload"] == {"owner": "Alice", "items": [{"name": "Alice"}]}
    assert len(extract_service.invoke_llm.await_args_list) == 1
