"""Page agent 测试：目录、查词、读页、交页循环与失败路径（假 invoke，文字自编）。"""

import asyncio
import json

import httpx
import pytest
from unittest.mock import AsyncMock

from services import source_page_agent
from services.llm_invoke import LLMResult
from services.source_page_agent import (
    PageAgentError,
    PageChoice,
    choose_source_pages,
    readable_source_text,
)
from services.source_page_index import SourcePage


def _pages(texts, *, modality="text"):
    return [SourcePage(page_no=number, modality=modality, text=text)
            for number, text in enumerate(texts, start=1)]


def _schema():
    return {"type": "object", "properties": {"目标字段": {"type": "string"}}}


def _tool_call(call_id, name, arguments):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": arguments}}


def _llm(tool_calls=None, *, content="", refusal=None):
    return LLMResult(
        content=content,
        finish_reason="tool_calls" if tool_calls else "stop",
        model="test-model",
        input_tokens=10,
        output_tokens=5,
        request_id="req-1",
        refusal=refusal,
        tool_calls=tool_calls,
    )


def _choose(arguments):
    return _llm([_tool_call("call-choose", "choose", arguments)])


def _directory(messages):
    return messages[1]["content"].split("）\n", 1)[1]


async def _run(pages, script, *, schema=None, gate=None, timeout=None,
               logical_call_id="job:agent"):
    calls, sent = [], []
    queue = list(script)

    async def invoke(messages, **kwargs):
        sent.append({"messages": [dict(message) for message in messages], "kwargs": kwargs})
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    gate = gate if gate is not None else AsyncMock()
    choice = await choose_source_pages(
        pages, schema or _schema(), invoke=invoke, request_gate=gate,
        timeout=timeout, calls=calls, logical_call_id=logical_call_id,
    )
    return choice, calls, sent, gate


@pytest.mark.asyncio
async def test_directory_drops_running_headers_and_appends_section_heads():
    filler = "本合同为双方真实意思表示，内容如下。" * 2  # 42 chars, inside the lead
    pages = _pages([
        f"公司年度报告\n{filler}\n第一章 总则\n本合同自签订之日起生效。\n第 1 页",
        f"公司年度报告\n{filler}\n第二章 交付\n交付时间以附件一为准。\n第 2 页",
        f"公司年度报告\n{filler}\n第三章 验收\n验收标准见附录。\n第 3 页",
        f"公司年度报告\n{filler}{filler}{filler}\n第四章 违约责任\n违约方应承担赔偿责任。\n第 4 页",
    ])
    choice, _, sent, _ = await _run(pages, [_choose('{"pages": {"目标字段": "2"}}')])
    assert isinstance(choice, PageChoice)
    directory = _directory(sent[0]["messages"])
    assert "公司年度报告" not in directory
    assert "第 1 页" not in directory
    assert "1: " in directory and "第一章 总则" in directory
    assert "2: " in directory and "第二章 交付" in directory
    assert "3: " in directory and "第三章 验收" in directory
    # Page 4's heading starts beyond the 80-character lead, so it is appended.
    assert " | 第四章 违约责任" in directory


@pytest.mark.asyncio
async def test_directory_merges_same_layout_data_pages_and_marks_image_pages():
    def table_page(number):
        rows = "\n".join(f"产品{letter} {number} {number}.50 2{number}.00 页{chr(96 + number)}"
                         for letter in "ABCDEFGHIJ")
        return f"年度数据表\n产品 数量 单价 金额\n{rows}"
    texts = [
        "本报告为年度数据汇总。",
        *[table_page(number) for number in range(2, 7)],
        "",  # page 7: scanned image page
    ]
    pages = _pages(texts)
    pages[6] = SourcePage(page_no=7, modality="image", text="")
    choice, _, sent, _ = await _run(pages, [_choose('{"pages": {"目标字段": "3"}}')])
    assert isinstance(choice, PageChoice)
    directory = _directory(sent[0]["messages"])
    assert "2-6: 同一版式的连续数据页" in directory
    assert "页眉：产品 数量 单价 金额 / 年度数据表" in directory
    assert "7: （图片页，没有文字）" in directory


def _tier_pages(count):
    """Unique bodies with a heading beyond the 80-char lead, no repeated lines."""
    texts = []
    for number in range(1, count + 1):
        filler = "无关文字" * 20 + "页" * number
        heading = f"第{number}章" + "条" * number
        texts.append(f"{filler}\n{heading}\n章节正文。")
    return _pages(texts)


def _row_bodies(directory):
    return [line.split(": ", 1)[1] for line in directory.splitlines()]


@pytest.mark.asyncio
async def test_directory_shrinks_headings_then_leads(monkeypatch):
    # Default window: merged rows keep headings beyond the lead.
    choice, _, sent, _ = await _run(_tier_pages(60), [_choose('{"pages": {"目标字段": "2"}}')])
    assert isinstance(choice, PageChoice)
    rows = _row_bodies(_directory(sent[0]["messages"]))
    assert any(" | 第" in row for row in rows)
    assert all(len(row) <= 200 for row in rows)

    # Tier 1 too large, tier 2 fits: headings dropped, 80-character leads.
    monkeypatch.setattr(source_page_agent.settings, "LLM_CONTEXT_WINDOW_TOKENS", 12000)
    _, _, sent, _ = await _run(_tier_pages(60), [_choose('{"pages": {"目标字段": "2"}}')])
    rows = _row_bodies(_directory(sent[0]["messages"]))
    assert not any(" | 第" in row for row in rows)
    assert all(len(row) == 80 for row in rows)

    # Tier 2 too large, tier 3 fits: 40-character leads.
    monkeypatch.setattr(source_page_agent.settings, "LLM_CONTEXT_WINDOW_TOKENS", 8000)
    _, _, sent, _ = await _run(_tier_pages(60), [_choose('{"pages": {"目标字段": "2"}}')])
    rows = _row_bodies(_directory(sent[0]["messages"]))
    assert all(len(row) == 40 for row in rows)

    # Even tier 3 too large: the agent refuses to start.
    monkeypatch.setattr(source_page_agent.settings, "LLM_CONTEXT_WINDOW_TOKENS", 6000)
    with pytest.raises(PageAgentError) as error:
        await _run(_tier_pages(100), [_choose('{"pages": {"目标字段": "2"}}')])
    assert error.value.reason == "directory_too_large"
    assert error.value.trace["status"] == "failed"


@pytest.mark.asyncio
async def test_search_matches_across_spaces_width_case_and_falls_back_to_full_page():
    header = "公司机密文件编号"
    texts = [
        "本页含 ＡｂｃＸｙｚ 全角字母。",
        *[f"{header}\n正文无此词。" for _ in range(4)],
        "结尾页，没有特别内容。",
    ]
    pages = _pages(texts)
    script = [
        _llm([_tool_call("call-search", "search",
                         json.dumps({"queries": ["ＡＢＣ ＸＹＺ", "文件编号"]}, ensure_ascii=False))]),
        _choose('{"pages": {"目标字段": "1-4"}}'),
    ]
    choice, _, sent, _ = await _run(pages, script)
    assert choice.pages == [1, 2, 3, 4, 5]
    tool_texts = [m["content"] for m in sent[1]["messages"] if m["role"] == "tool"]
    results = "\n".join(tool_texts)
    assert "「ＡＢＣ ＸＹＺ」1 页" in results
    assert "第 1 页 …本页含abcxyz全角字母。…" in results
    # 页眉被目录剥离后正文查不到，整页文字兜底命中页眉里的词。
    assert "「文件编号」4 页" in results


@pytest.mark.asyncio
async def test_search_read_choose_union_and_call_records():
    texts = []
    for number in range(1, 21):
        body = ("无关文字" * 15) + "页" * number + "。"
        if number == 6:
            body = "目标字段数值在此。" + body
        texts.append(body)
    script = [
        _llm([_tool_call("c1", "search", '{"queries": ["目标字段"]}')]),
        _llm([_tool_call("c2", "read", '{"pages": [10, 11, 99]}')]),
        _choose('{"pages": {"目标字段": "5-6"}}'),
    ]
    choice, calls, sent, gate = await _run(_pages(texts), script, logical_call_id="job:agent")
    # 开头两页、选中的 5-6 页及前后页、读过的 10-11 页。
    assert choice.pages == [1, 2, 4, 5, 6, 7, 10, 11]
    assert choice.trace["chosen_pages"] == "5-6"
    assert choice.trace["read_pages"] == "10-11"
    assert choice.trace["parsed_pages"] == "1-2,4-7,10-11"
    assert choice.trace["status"] == "completed" and choice.trace["turns"] == 3
    # 只追加、不改前面：每轮调用看到的历史前缀逐字相同。
    assert sent[1]["messages"][:len(sent[0]["messages"])] == sent[0]["messages"]
    assert sent[2]["messages"][:len(sent[1]["messages"])] == sent[1]["messages"]
    assert len(calls) == 3
    assert all(call["unit"] == "page-agent" for call in calls)
    assert all(call["model"] == "test-model" for call in calls)
    assert [call["input_tokens"] for call in calls] == [10] * 3
    assert gate.await_count == 3
    assert all(gate.await_args_list[i].args[0] == "page_agent" for i in range(3))
    assert [call["kwargs"]["logical_call_id"] for call in sent] == \
        ["job:agent:1", "job:agent:2", "job:agent:3"]
    options = sent[0]["kwargs"]
    assert options["tools"] == source_page_agent.TOOLS
    assert options["json_mode"] is False
    assert options["max_output_tokens"] == 4000
    assert options["temperature"] == 0.0
    assert options["thinking"] == "disabled"


@pytest.mark.asyncio
async def test_scanned_pages_are_parsed_only_when_chosen():
    # 每页正文只差一个数字，会被当成重复行去掉；有文字的页仍要算读过。
    pages = _pages([f"第{number}节 " + "正文内容。" * 10 for number in range(1, 21)])
    for number in (10, 11, 12, 16):
        pages[number - 1] = SourcePage(page_no=number, modality="image", text="")
    choice, _, sent, _ = await _run(pages, [
        _llm([_tool_call("c1", "read", '{"pages": [9, 10, 11, 12]}')]),
        _choose('{"pages": {"目标字段": "16"}}'),
    ])
    reply = sent[1]["messages"][-1]["content"]
    assert "正文内容" in reply and reply.count("图片页") == 3
    assert choice.pages == [1, 2, 9, 15, 16, 17]


@pytest.mark.asyncio
async def test_bad_arguments_and_unknown_tools_still_get_tool_replies_then_turn_limit():
    bad = [
        _tool_call("bad-json", "search", "not json"),
        _tool_call("bad-tool", "bogus", '{"x": 1}'),
    ]
    with pytest.raises(PageAgentError) as error:
        await _run(_pages(["一页文字。"]), [_llm(bad)] * 10)
    assert error.value.reason == "turn_limit"
    assert error.value.trace["turns"] == 10

    # 每个 tool_call_id 都有对应的 tool 消息，参数问题写进 tool 消息但不中断。
    calls, sent = [], []

    async def invoke(messages, **kwargs):
        sent.append([dict(message) for message in messages])
        return _llm(bad)

    gate = AsyncMock()
    with pytest.raises(PageAgentError):
        await choose_source_pages(
            _pages(["一页文字。"]), _schema(), invoke=invoke, request_gate=gate,
            timeout=None, calls=calls, logical_call_id="job:agent",
        )
    history = sent[-1]
    call_ids = [call["id"] for message in history if message["role"] == "assistant"
                for call in message["tool_calls"]]
    tool_ids = [message["tool_call_id"] for message in history if message["role"] == "tool"]
    assert call_ids == tool_ids
    replies = [message["content"] for message in history if message["role"] == "tool"]
    assert any("参数有误" in reply for reply in replies)
    assert any("没有这个工具" in reply for reply in replies)


@pytest.mark.asyncio
async def test_no_tool_call_gets_a_nudge_then_turn_limit():
    calls, sent = [], []

    async def invoke(messages, **kwargs):
        sent.append([dict(message) for message in messages])
        return _llm(tool_calls=None, content="我再想想")

    gate = AsyncMock()
    with pytest.raises(PageAgentError) as error:
        await choose_source_pages(
            _pages(["一页文字。"]), _schema(), invoke=invoke, request_gate=gate,
            timeout=None, calls=calls, logical_call_id="job:agent",
        )
    assert error.value.reason == "turn_limit"
    history = sent[-1]
    first_assistant = next(i for i, message in enumerate(history) if message["role"] == "assistant")
    assert history[first_assistant + 1] == {
        "role": "user", "content": "请用工具继续：search 查词、read 读页；找完就 choose。",
    }
    assert len(calls) == 10


@pytest.mark.asyncio
async def test_empty_choose_falls_back_with_no_pages_chosen():
    with pytest.raises(PageAgentError) as error:
        await _run(_pages(["一页文字。"]), [_choose('{"pages": {}}')])
    assert error.value.reason == "no_pages_chosen"
    assert error.value.trace["status"] == "failed"


@pytest.mark.asyncio
async def test_refusal_raises_refused():
    with pytest.raises(PageAgentError) as error:
        await _run(_pages(["一页文字。"]), [_llm(tool_calls=None, refusal="政策拒绝")])
    assert error.value.reason == "refused"


@pytest.mark.asyncio
async def test_transport_error_retries_once_then_request_failed():
    calls, sent = [], []

    async def invoke(messages, **kwargs):
        sent.append(messages)
        raise httpx.ConnectError("network down")

    gate = AsyncMock()
    with pytest.raises(PageAgentError) as error:
        await choose_source_pages(
            _pages(["一页文字。"]), _schema(), invoke=invoke, request_gate=gate,
            timeout=None, calls=calls, logical_call_id="job:agent",
        )
    assert error.value.reason == "request_failed"
    assert len(sent) == 2  # 整个过程只重试一次
    assert calls == []


@pytest.mark.asyncio
async def test_slow_calls_exhaust_the_agent_time_limit():
    async def invoke(messages, **kwargs):
        await asyncio.sleep(1)

    gate = AsyncMock()
    with pytest.raises(PageAgentError) as error:
        await choose_source_pages(
            _pages(["一页文字。"]), _schema(), invoke=invoke, request_gate=gate,
            timeout=0.2, calls=[], logical_call_id="job:agent",
        )
    assert error.value.reason == "time_limit"
    assert gate.await_count == 1


@pytest.mark.asyncio
async def test_request_gate_errors_propagate_unchanged():
    with pytest.raises(ValueError, match="gate down"):
        await _run(_pages(["一页文字。"]), [_choose('{"pages": {}}')],
                   gate=AsyncMock(side_effect=ValueError("gate down")))
    with pytest.raises(asyncio.CancelledError):
        await _run(_pages(["一页文字。"]), [_choose('{"pages": {}}')],
                   gate=AsyncMock(side_effect=asyncio.CancelledError()))


def test_readable_source_text_accepts_normal_text_and_rejects_scans_and_mangling():
    assert readable_source_text(_pages(["正常的中文正文。", "另一页正文。"]))
    images = _pages(["正文。", "", "", "", ""])
    images = [SourcePage(page_no=page.page_no, modality="image", text="")
              if page.page_no >= 2 else page for page in images]
    assert not readable_source_text(images)
    mangled = ["正常文字" + "�" * 10] * 4 + ["正常的一页。"]
    assert not readable_source_text(_pages(mangled))
    # 恰好 20% 无文字仍可用（“超过”才算不可用）。
    boundary = _pages(["正文。", "正文。", "正文。", "正文。", ""])
    assert readable_source_text(boundary)
    assert not readable_source_text([])


@pytest.mark.asyncio
@pytest.mark.parametrize("value,expected", [
    ("12, 45-47", [1, 2, 11, 12, 13, 44, 45, 46, 47, 48]),
    ([3, 4], [1, 2, 3, 4, 5]),
    (7, [1, 2, 6, 7, 8]),
    ("12，45–47", [1, 2, 11, 12, 13, 44, 45, 46, 47, 48]),
    ("12、45～47", [1, 2, 11, 12, 13, 44, 45, 46, 47, 48]),
    ("第 12 页；第 45 至 47 页", [1, 2, 11, 12, 13, 44, 45, 46, 47, 48]),
    (["12", "45-47"], [1, 2, 11, 12, 13, 44, 45, 46, 47, 48]),
    ("49-9999999999", [1, 2, 48, 49, 50]),
])
async def test_choose_tolerates_page_value_formats(value, expected):
    pages = _pages(["普通正文。"] * 50)
    script = [_llm([_tool_call("call-choose", "choose",
                               json.dumps({"pages": {"目标字段": value}}, ensure_ascii=False))])]
    choice, _, _, _ = await _run(pages, script)
    assert choice.pages == expected
