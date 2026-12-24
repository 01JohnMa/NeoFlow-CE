"""起草审核清单：引文逐字核对、分窗合并、读不出来的回答。模型是假的。"""

import json

import pytest

from config.settings import settings
from services.document_review import ReviewDocument, ReviewError
from services.llm_invoke import LLMResult
from services.review_drafting import draft_checks
from services.review_rules import normalize_review_rules

pytestmark = pytest.mark.asyncio


def _document(*blocks):
    return ReviewDocument(document_id="doc-1", name="采购制度.docx", label=None, parse_data={"pages": [
        {"page_no": page, "width": 100, "height": 100, "blocks": [
            {"id": f"p{page}-b1", "type": "text", "text": text, "bbox": [10, 20, 90, 30], "reading_order": 1}]}
        for page, text in enumerate(blocks, start=1)]})


def _response(content):
    return LLMResult(content=content if isinstance(content, str) else json.dumps(content, ensure_ascii=False),
                     finish_reason="stop", input_tokens=1, output_tokens=1, model="m",
                     request_id=None)


def _model(answer):
    calls = []

    async def invoke(messages, call_id):
        calls.append((call_id, messages[-1]["content"]))
        return _response(answer(call_id, messages[-1]["content"]))

    return invoke, calls


def _item(name, quote, block="p1-b1", **extra):
    return {"name": name, "requirement": f"{name}要求（制度第 1 条）", "severity": "high",
            "block": block, "quote": quote, **extra}


async def test_quotes_are_verified_and_duplicates_merged():
    invoke, _ = _model(lambda *_: {"checks": [
        _item("付款期限", "应当在 30 日内付款"),
        _item("Ａbc", "应当在30日内", severity="紧急", requirement=""),
        _item("abc", "应当在 30 日内付款"),
        _item("虚构条目", "原文里没有的话"),
        {"name": "没有引文"},
        {"requirement": "没有名称"},
    ]})
    draft = await draft_checks(document=_document("甲方应当在 30 日内付款。"), invoke=invoke)

    assert draft["dropped"] == 2
    assert draft["checks"] == [
        {"name": "付款期限", "requirement": "付款期限要求（制度第 1 条）", "severity": "high",
         "source": {"page": 1, "quote": "应当在 30 日内付款", "box": [0.1, 0.2, 0.9, 0.3]}},
        {"name": "Ａbc", "requirement": None, "severity": "medium",
         "source": {"page": 1, "quote": "应当在 30 日内", "box": [0.1, 0.2, 0.9, 0.3]}},
    ]
    normalize_review_rules({"checks": [{k: v for k, v in c.items() if k != "source"} for c in draft["checks"]]})


async def test_long_documents_are_drafted_window_by_window_in_order(monkeypatch):
    monkeypatch.setattr(settings, "LLM_MAX_OUTPUT_TOKENS", 200)  # 一窗只放得下一段
    pages = ["第一条规定：" + "甲" * 80, "第二条规定：" + "乙" * 80, "封面" + "丙" * 80]

    def answer(call_id, user):
        if "第一条" in user:
            return {"checks": [_item("一", "第一条规定")]}
        if "第二条" in user:
            return {"checks": [_item("二", "第二条规定", block="p2-b1"), _item("一", "第二条规定", block="p2-b1")]}
        return {"checks": []}

    invoke, calls = _model(answer)
    draft = await draft_checks(document=_document(*pages), invoke=invoke)
    assert len(calls) == 3
    assert [(c["name"], c["source"]["page"]) for c in draft["checks"]] == [("一", 1), ("二", 2)]


async def test_at_most_200_checks():
    invoke, _ = _model(lambda *_: {"checks": [_item(f"第{n}条", "规定") for n in range(230)]})
    draft = await draft_checks(document=_document("规定"), invoke=invoke)
    assert len(draft["checks"]) == 200


async def test_an_unreadable_answer_is_asked_again_once():
    invoke, calls = _model(lambda call_id, _: "断掉的 {" if call_id == "draft:w1" else {"checks": [_item("一", "规定")]})
    draft = await draft_checks(document=_document("规定"), invoke=invoke)
    assert [call_id for call_id, _ in calls] == ["draft:w1", "draft:w1:retry"]
    assert len(draft["checks"]) == 1


@pytest.mark.parametrize("answer,message", [("不是 JSON", "两次"), ({"checks": []}, "没有在这份文档里找到")])
async def test_nothing_usable(answer, message):
    invoke, _ = _model(lambda *_: answer)
    with pytest.raises(ReviewError, match=message):
        await draft_checks(document=_document("规定"), invoke=invoke)


async def test_all_quotes_wrong_reports_the_count():
    invoke, _ = _model(lambda *_: {"checks": [_item("一", "没有这句")]})
    assert await draft_checks(document=_document("规定"), invoke=invoke) == {"checks": [], "dropped": 1}


async def test_a_document_without_text():
    invoke, calls = _model(lambda *_: {"checks": []})
    with pytest.raises(ReviewError, match="没有读到文字"):
        await draft_checks(document=_document(""), invoke=invoke)
    assert calls == []
