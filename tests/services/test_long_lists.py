"""Unit tests for the long-list segmentation path."""
import asyncio
import json
import re
import time
from unittest.mock import AsyncMock

import httpx
import pytest

from services import extract_service, long_lists
from services.context_queries import QUERY_PLAN_RULES
from services.evidence import locate_task_evidence, verify_task_evidence
from services.extract_prompt import remaining_context_tokens
from services.extract_service import ExtractFailure
from services.llm_invoke import LLMResult
from services.long_lists import (
    PROBE_SYSTEM_RULES,
    block_for_line,
    build_part_message,
    find_list_fields,
    is_row_like_line,
    merge_field_rows,
    normalize_ranges,
    numbered_source,
    parse_probe_answer,
    plan_segments,
    record_line_evidence,
    segment_count,
)

PATTERNS = {"holdings": "证券", "trades": "合约"}

LIST_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["report_name", "holdings"],
    "properties": {
        "report_name": {"type": "string"},
        "holdings": {"type": ["array", "null"], "items": {
            "type": "object", "additionalProperties": False,
            "required": ["security_name", "shares"],
            "properties": {
                "security_name": {"type": "string"},
                "put_call": {"type": ["string", "null"], "enum": ["Put", "Call"]},
                "marks": {"type": "array", "items": {"type": "string"}},
                "shares": {"type": "integer"},
            }}},
    },
}


def _response(content, finish_reason="stop"):
    return LLMResult(content=content, finish_reason=finish_reason, model="test-model",
                     input_tokens=10, output_tokens=5, request_id="req-1",
                     cached_input_tokens=7)


def _spec(schema):
    return {"target": "per_doc", "data_schema": schema, "schema_source": "data_schema",
            "context_policy": "task-context-v2"}


def _html_table(rows):
    body = "".join(f"<tr>{''.join(f'<td>{cell}</td>' for cell in row)}</tr>" for row in rows)
    return f"<table>{body}</table>"


GROUP_NAMES = ["股票", "债券", "基金"]


def _list_document(pages=3, rows_per_page=40):
    """Three pages with a two-level heading structure and a 40-row table each."""
    pages_out = []
    for page in range(1, pages + 1):
        header = ["名称", "数量", "标记", "方向"]
        rows = []
        for local in range(1, rows_per_page + 1):
            index = (page - 1) * rows_per_page + local
            rows.append([f"证券{index:03d}", str(100 + index), f"M{index % 3}",
                         "Put" if index % 2 else "Call"])
        pages_out.append({"page_no": page, "blocks": [
            {"id": f"p{page}-b1", "type": "text", "text": "资产组合报告", "reading_order": 1},
            {"id": f"p{page}-b2", "type": "text",
             "text": f"分组{page}：{GROUP_NAMES[page - 1]}", "reading_order": 2},
            {"id": f"p{page}-b3", "type": "table",
             "table_html": _html_table([header, *rows]), "reading_order": 3},
        ]})
    return pages_out


def _two_list_document(pages=3, rows_per_page=40):
    pages_out = []
    for page in range(1, pages + 1):
        header = ["名称", "数量", "标记", "方向"]
        holdings, trades = [], []
        for local in range(1, rows_per_page + 1):
            index = (page - 1) * rows_per_page + local
            holdings.append([f"证券{index:03d}", str(100 + index), f"M{index % 3}",
                             "Put" if index % 2 else "Call"])
            trades.append([f"合约{index:03d}", str(200 + index)])
        pages_out.append({"page_no": page, "blocks": [
            {"id": f"p{page}-b1", "type": "text", "text": "资产组合报告", "reading_order": 1},
            {"id": f"p{page}-b2", "type": "table",
             "table_html": _html_table([header, *holdings]), "reading_order": 2},
            {"id": f"p{page}-b3", "type": "table",
             "table_html": _html_table([["合约", "数量"], *trades]), "reading_order": 3},
        ]})
    return pages_out


def _record_rows(text):
    records = []
    for line in text.split("\n"):
        match = re.match(r"\d*\|?证券(\d{3})\t(\d+)\t(M\d)\t(Put|Call)", line.strip())
        if match:
            records.append({"security_name": f"证券{match.group(1)}", "put_call": match.group(4),
                            "marks": [match.group(3)], "shares": int(match.group(2))})
    return records


def _row_lines(text, pattern="证券"):
    lines = []
    for line in text.split("\n"):
        match = re.match(rf"(\d+)\|{pattern}", line)
        if match:
            lines.append(int(match.group(1)))
    return lines


def _default_range_answer(fake, messages):
    source = messages[-1]["content"].split("## 原文\n", 1)[1]
    data = {}
    for field in fake.schema["properties"]:
        if field == "report_name":
            data[field] = "资产组合报告"
        elif field in PATTERNS:
            lines = _row_lines(source, PATTERNS[field])
            if lines:
                data[field] = [[lines[0], lines[-1]]]
    return {"data": data, "evidence": {}}


def _default_full_answer(fake, messages):
    source = messages[-1]["content"].split("## 原文\n", 1)[1]
    data = {}
    for field in fake.schema["properties"]:
        if field == "report_name":
            data[field] = "资产组合报告"
        elif field == "holdings":
            data[field] = _record_rows(source)
        elif field == "trades":
            data[field] = [{"contract_name": f"合约{match.group(1)}", "quantity": int(match.group(2))}
                           for line in source.split("\n")
                           if (match := re.match(r"\d*\|?合约(\d{3})\t(\d+)", line.strip()))]
    return {"data": data, "evidence": {}}


def _task_content(messages):
    return next(msg["content"] for msg in reversed(messages)
                if msg["content"].startswith("## 本轮任务"))


async def _default_part_answer(fake, messages):
    content = _task_content(messages)
    match = re.search(r"写出清单字段 (\w+) 中从第 (\d+) 行到第 (\d+) 行", content)
    field, start, end = match.group(1), int(match.group(2)), int(match.group(3))
    body = content.split(f"第 {start} 到 {end} 行：\n", 1)[1]
    rows = []
    for line in body.split("\n"):
        if field == "holdings":
            row = re.match(r"(\d+)\|证券(\d{3})\t(\d+)\t(M\d)\t(Put|Call)", line)
            if row:
                rows.append([int(row.group(1)), f"证券{row.group(2)}", row.group(5),
                             [row.group(4)], int(row.group(3))])
        elif field == "trades":
            row = re.match(r"(\d+)\|合约(\d{3})\t(\d+)", line)
            if row:
                rows.append([int(row.group(1)), f"合约{row.group(2)}", int(row.group(3))])
    return _response(json.dumps({"rows": rows}, ensure_ascii=False))


class FakeModel:
    """Answers by message content: probe, range first pass, full first pass, parts."""

    def __init__(self, probe_answer=None, schema=None, *, part_handler=None,
                 range_handler=None, full_handler=None):
        self.probe_answer = probe_answer
        self.schema = schema or LIST_SCHEMA
        self.part_handler = part_handler or _default_part_answer
        self.range_handler = range_handler or _default_range_answer
        self.full_handler = full_handler or _default_full_answer
        self.seen = []

    async def __call__(self, messages, **options):
        self.seen.append((messages, options))
        content = messages[-1]["content"]
        if messages[0]["content"] == PROBE_SYSTEM_RULES:
            if isinstance(self.probe_answer, Exception):
                raise self.probe_answer
            return _response(json.dumps(self.probe_answer or {}, ensure_ascii=False))
        if any(msg["content"].startswith("## 本轮任务") for msg in messages):
            return await self.part_handler(self, messages)
        if "本轮只写这些记录所在的行号范围" in content:
            return _response(json.dumps(self.range_handler(self, messages), ensure_ascii=False))
        return _response(json.dumps(self.full_handler(self, messages), ensure_ascii=False))


def _allow_requests(monkeypatch):
    monkeypatch.setattr(extract_service, "consume_extract_request",
                        AsyncMock(return_value={"allowed": True, "requests_used": None}))


async def _run_task(monkeypatch, schema, pages, fake, gate=None, deadline=None):
    _allow_requests(monkeypatch)
    monkeypatch.setattr(extract_service, "invoke_llm", fake)
    calls = []
    result = await extract_service.run_task_extraction(
        spec=_spec(schema), parse_data={"pages": pages}, job_id="job", worker_id="worker",
        attempts=1, lost=asyncio.Event(), usage={"requests": 0}, deadline=deadline,
        request_gate=gate or AsyncMock(), calls=calls,
    )
    return result, calls


def _expected_first_pass(schema, pages):
    source, _ = extract_service.render_document_source_with_blocks(pages)
    return extract_service.build_extract_messages(
        schema=schema, target="per_doc", source_text=source, unit_label="整份文档",
        preserve_details=True, task_evidence=True, task_review=False, navigation=None)


# --- 纯函数 ---


def test_find_list_fields_detects_only_object_items_with_scalar_properties():
    schema = {"type": "object", "properties": {
        "ok": {"type": "array", "items": {"type": "object", "properties": {
            "a": {"type": "string"}, "b": {"type": "integer"}}}},
        "ok_nullable": {"type": ["array", "null"], "items": {"type": "object", "properties": {
            "a": {"type": "string"}, "b": {"type": ["string", "null"]},
            "c": {"type": "array", "items": {"type": "string"}}}}},
        "strings": {"type": "array", "items": {"type": "string"}},
        "nested": {"type": "array", "items": {"type": "object", "properties": {
            "a": {"type": "string"},
            "inner": {"type": "object", "properties": {"x": {"type": "string"}}}}}},
        "object_array": {"type": "array", "items": {"type": "object", "properties": {
            "a": {"type": "string"},
            "b": {"type": "array", "items": {"type": "object",
                                            "properties": {"x": {"type": "string"}}}}}}},
        "one_prop": {"type": "array", "items": {"type": "object", "properties": {
            "a": {"type": "string"}}}},
        "scalar": {"type": "string"},
    }}
    assert find_list_fields(schema) == ["ok", "ok_nullable"]


def test_row_like_line_rules():
    assert is_row_like_line("[p1-b1] 名称\t数量")
    assert is_row_like_line("[p1-b1|table] 1 2")
    assert is_row_like_line("12.5 和 3,000")
    assert not is_row_like_line("[p1-b1] 仅一个数字 5")
    assert not is_row_like_line("[p1-b1] 长" + "字" * 200 + " 1 2")
    assert not is_row_like_line("[p1-b1]")
    assert long_lists.strip_line_tag("[p1-b1|table] 甲 1") == "甲 1"
    assert long_lists.strip_line_tag("[注] 甲 1") == "甲 1"
    assert not is_row_like_line("plain text")


def test_numbered_source_prefixes_each_line():
    assert numbered_source("甲\n乙") == '行首的“数字|”是行号，只用于定位，不属于原文。\n1|甲\n2|乙'


def test_normalize_ranges_swaps_clamps_and_merges():
    raw = [[30, 10], [5, 8], [7, 20], [100, 999], [-3, 4]]
    assert normalize_ranges(raw, 50) == [(1, 30)]
    assert normalize_ranges([[5, 3]], 10) == [(3, 5)]
    assert normalize_ranges([], 10) is None
    assert normalize_ranges([["x", 1]], 10) is None


def test_segment_count_for_60_425_and_2000_rows():
    assert segment_count(60, 60) == 6
    assert segment_count(425, 425) == 11
    assert segment_count(2000, 2000) == 50
    assert segment_count(2000, 100) == 50
    assert segment_count(60, 3) == 3
    assert segment_count(1, 1) == 1


def test_plan_segments_splits_evenly_by_tokens():
    # 等宽行号前缀 → 每行 token 量相同 → 按累计量均分
    lines = [f"{index:03d}|10 20 30 40" for index in range(1, 61)]
    assert plan_segments([(1, 60)], lines) == [(1, 9), (10, 19), (20, 29), (30, 39), (40, 49), (50, 60)]


def test_plan_segments_snaps_cuts_to_blank_lines():
    # 切点 20 距空行 19 只有 1 行（在四分之一段内）→ 挪到 19；空行 40 本来就在切点上
    lines = [f"{index:03d}|" if index in (19, 40) else f"{index:03d}|10 20" for index in range(1, 61)]
    assert plan_segments([(1, 60)], lines) == [(1, 9), (10, 18), (19, 29), (30, 39), (40, 50), (51, 60)]


def test_plan_segments_uses_range_boundaries_and_may_span_gaps():
    lines = [f"{index:03d}|10 20" for index in range(1, 121)]
    # 切点挪到范围断开处，没有一段从空隙里开始或结束
    segments = plan_segments([(1, 58), (62, 120)], lines)
    assert len(segments) == 6
    assert [end for _, end in segments][2] == 58 and [start for start, _ in segments][3] == 62
    # 空隙不占工作量：49 行的空隙不会单独分到段
    segments = plan_segments([(1, 10), (60, 120)], lines)
    assert segments[0] == (1, 10) and segments[1][0] == 60 and len(segments) == 6


def test_plan_segments_keeps_every_segment_at_least_one_line():
    assert plan_segments([(1, 3)], ["001|10 20", "002|10 20", "003|10 20"]) == [(1, 3)]
    lines = [f"{index:03d}|10 20" for index in range(1, 61)]
    segments = plan_segments([(1, 60)], lines, rows=2000)
    assert len(segments) == 50
    assert segments[0][0] == 1 and segments[-1][1] == 60
    assert all(start <= end for start, end in segments)
    assert all(segments[i][1] + 1 == segments[i + 1][0] for i in range(len(segments) - 1))


def test_merge_keeps_out_of_range_rows_only_when_no_part_owns_their_line():
    a, b, c = {"name": "甲"}, {"name": "乙"}, {"name": "丙"}
    parts = [(1, 10, [(5, a), (12, b)]), (11, 20, [(12, b), (15, c)])]
    records, stats = merge_field_rows(parts)
    # 第一段越界写出 12 行、第二段在自己范围内也写了 12 行：只留范围内那一份
    assert records == [(5, a), (12, b), (15, c)]
    assert stats == {"records": 3, "out_of_range_kept": 0, "duplicates": 0}


def test_merge_keeps_an_unowned_out_of_range_row():
    parts = [(1, 10, [(5, {"name": "甲"}), (20, {"name": "丁"})])]
    records, stats = merge_field_rows(parts)
    assert records == [(5, {"name": "甲"}), (20, {"name": "丁"})]
    assert stats["out_of_range_kept"] == 1


def test_merge_keeps_only_the_first_part_for_an_unowned_out_of_range_line():
    parts = [(1, 10, [(20, {"name": "丁"})]), (30, 40, [(20, {"name": "戊"})])]
    records, stats = merge_field_rows(parts)
    assert records == [(20, {"name": "丁"})]
    assert stats["out_of_range_kept"] == 1 and stats["records"] == 1


def test_merge_drops_exact_duplicates_and_keeps_two_rows_on_one_line_in_order():
    parts = [(1, 10, [(5, {"name": "甲"}), (5, {"name": "甲"}), (5, {"name": "乙"})])]
    records, stats = merge_field_rows(parts)
    assert records == [(5, {"name": "甲"}), (5, {"name": "乙"})]
    assert stats["duplicates"] == 1


def test_block_for_line_walks_up_and_stops_at_page_markers():
    source = [
        "原文说明：以下按块编排",
        "[页 1]",
        "[p1-b1] 标题行",
        "表体第一行",
        "[页 2]",
        "[p2-b1] 第二页标题",
        "第二页正文",
    ]
    blocks = {"p1-b1": {"page_no": 1, "type": "text", "body": "标题行\n表体第一行"},
              "p2-b1": {"page_no": 2, "type": "text", "body": "第二页标题\n第二页正文"}}
    assert block_for_line(4, source, blocks) == "p1-b1"
    assert block_for_line(3, source, blocks) == "p1-b1"
    assert block_for_line(7, source, blocks) == "p2-b1"
    assert block_for_line(1, source, blocks) is None
    assert block_for_line(5, source, blocks) is None


def test_record_line_evidence_writes_the_record_line_and_skips_located_or_empty_values():
    schema = {"type": "object", "properties": {"holdings": {"type": "array", "items": {
        "type": "object", "properties": {
            "name": {"type": "string"}, "kind": {"type": "string"},
            "tags": {"type": "array", "items": {"type": "string"}}}}}}}
    payload = {"holdings": [
        {"name": "甲", "kind": "硬性", "tags": ["X"]},
        {"name": None, "kind": "软性"},
    ]}
    located = {"state": "supported", "reason": None,
               "supports": [{"block_id": "p1-b1", "quote": "甲"}], "context": []}
    evidence = {"/holdings/0/name": located}
    source = long_lists.numbered_source("\n".join(["[页 1]", "[p1-b1|table]", "甲", "乙"]))
    blocks = {"p1-b1": {"page_no": 1, "type": "text", "body": "表头\n甲\n乙"}}
    result = record_line_evidence(schema, payload, evidence, {"holdings": [3, 4]}, source, blocks)
    assert result["/holdings/0/kind"] == {
        "state": "supported", "reason": None,
        "supports": [{"block_id": "p1-b1", "quote": "甲"}], "context": []}
    assert result["/holdings/0/tags/0"]["supports"][0]["quote"] == "甲"
    assert result["/holdings/0/name"] == located
    assert result["/holdings/1/kind"]["supports"][0]["quote"] == "乙"
    assert "/holdings/1/name" not in result


def test_part_message_lists_columns_without_descriptions():
    items = {"type": "object", "properties": {
        "security_name": {"type": "string", "description": "证券名称很长很长的说明"},
        "put_call": {"type": ["string", "null"], "enum": ["Put", "Call"]},
        "marks": {"type": "array", "items": {"type": "string"}},
        "report_date": {"type": "string", "format": "date"},
    }}
    numbered = ["1|原文第一行", "2|原文第二行", "3|原文第三行"]
    text = build_part_message("holdings", items, 2, 3, numbered)
    assert "写出清单字段 holdings 中从第 2 行到第 3 行" in text
    assert "每个数组恰好 5 个值" in text
    assert "- line: integer，记录开始的行号" in text
    assert "- security_name: string\n" in text
    assert '- put_call: string 或 null，候选 ["Put", "Call"]' in text
    assert "- marks: string 数组" in text
    assert "- report_date: string，format: date" in text
    assert "证券名称很长很长的说明" not in text
    assert text.endswith("第 2 到 3 行：\n2|原文第二行\n3|原文第三行")


def test_parse_probe_answer_requires_one_row_per_record_and_40_rows():
    counts = {1: 30, 2: 20}
    raw = {"holdings": {"pages": [1, 2], "one_row_per_record": True},
           "trades": {"pages": [1], "one_row_per_record": True},
           "other": {"pages": [2], "one_row_per_record": False},
           "missing": {"pages": [9], "one_row_per_record": True}}
    assert parse_probe_answer(raw, counts, ["holdings", "trades", "other", "missing"]) == {
        "holdings": {1, 2}}
    assert parse_probe_answer({}, counts, ["holdings"]) == {}


# --- 分段编排（经 run_task_extraction 的假模型） ---


@pytest.mark.asyncio
async def test_three_page_120_record_list_runs_segmented_and_keeps_order(monkeypatch):
    pages = _list_document(3, 40)
    fake = FakeModel(probe_answer={"holdings": {"pages": [1, 2, 3], "one_row_per_record": True}},
                     schema=LIST_SCHEMA)
    result, calls = await _run_task(monkeypatch, LIST_SCHEMA, pages, fake)
    payload = result["payload"]
    assert payload["report_name"] == "资产组合报告"
    assert len(payload["holdings"]) == 120
    for index, record in enumerate(payload["holdings"], start=1):
        direction = "Put" if index % 2 else "Call"
        assert record == {"security_name": f"证券{index:03d}", "put_call": direction,
                          "marks": [f"M{index % 3}"], "shares": 100 + index}
    # 各段消息的前缀与第一遍对话逐字节一致，每段末尾带本段原文，段间连续无重叠
    first_pass = next(msg for msg, _ in fake.seen
                      if "本轮只写这些记录所在的行号范围" in msg[-1]["content"])
    answer = json.dumps(_default_range_answer(fake, first_pass), ensure_ascii=False)
    transcript = [*first_pass, {"role": "assistant", "content": answer}]
    source, _ = extract_service.render_document_source_with_blocks(pages)
    numbered = long_lists.numbered_source(source).split("\n")[1:]
    part_messages = [msg for msg, _ in fake.seen if msg[-1]["content"].startswith("## 本轮任务")]
    assert len(part_messages) == 6
    covered = []
    for msg in part_messages:
        assert msg[:-1] == transcript
        content = msg[-1]["content"]
        match = re.search(r"第 (\d+) 到 (\d+) 行：\n", content)
        start, end = int(match.group(1)), int(match.group(2))
        assert content[match.end():] == "\n".join(numbered[start - 1:end])
        covered.append((start, end))
    covered.sort()
    first_row = _row_lines(first_pass[-1]["content"].split("## 原文\n", 1)[1])[0]
    # 探测页里的第 1 页表头行也是像表格行的行，被并进范围
    assert covered[0][0] == first_row - 1
    assert all(left[1] + 1 == right[0] for left, right in zip(covered, covered[1:]))
    trace = result["context_trace"]["long_lists"]
    assert trace == {
        "version": "long-lists-v1", "status": "completed", "row_like_lines": 123,
        "fields": {"holdings": {"ranges": 1, "parts": 6, "records": 120,
                                "out_of_range_kept": 0, "duplicates": 0,
                                # 模型范围外的第 1 页表头行因探测页被补进范围
                                "added_lines": 1,
                                # 范围内有第 1-3 页的三行表头：像表格行但没有记录从那里开始
                                "unwritten_lines": 3}}}
    assert result["routing"]["context"]["long_lists"] == trace
    context = result["routing"]["context"]
    assert context["cite"]["status"] == "skipped_no_values"
    assert context["reread"]["rounds"] == 0
    assert result["evidence"]["/holdings/0/security_name"]["state"] == "supported"
    assert result["evidence"]["/holdings/119/shares"]["state"] == "supported"
    units = [call["unit"] for call in calls]
    assert units.count("list-probe") == 1 and units.count("list-part") == 6 and "doc" in units
    for call in calls:
        assert "content" not in call and "messages" not in call
    assert result["context_trace"]["actual_source_sha256"] == extract_service.fingerprint(
        [long_lists.numbered_source(source)])


def _probe_calls(calls):
    return [call for call in calls if call["unit"] == "list-probe"]


@pytest.mark.asyncio
async def test_the_same_document_asks_the_list_probe_once_per_process(monkeypatch):
    pages = _list_document(3, 40)
    fake = FakeModel(probe_answer={"holdings": {"pages": [1, 2, 3], "one_row_per_record": True}})
    first, first_calls = await _run_task(monkeypatch, LIST_SCHEMA, pages, fake)
    second, second_calls = await _run_task(monkeypatch, LIST_SCHEMA, pages, fake)
    assert sum(1 for msg, _ in fake.seen if msg[0]["content"] == PROBE_SYSTEM_RULES) == 1
    assert second["payload"] == first["payload"]
    assert second["context_trace"]["long_lists"] == {**first["context_trace"]["long_lists"], "probe": "cached"}
    (cached,) = _probe_calls(second_calls)
    assert cached["status"] == "cached" and cached["seconds"] == 0.0
    assert cached["prompt_sha256"] == _probe_calls(first_calls)[0]["prompt_sha256"]
    assert extract_service._usage_summary(second_calls)["model_requests"] == (
        extract_service._usage_summary(first_calls)["model_requests"] - 1)


@pytest.mark.asyncio
async def test_another_document_still_asks_the_list_probe(monkeypatch):
    fake = FakeModel(probe_answer={"holdings": {"pages": [1, 2, 3], "one_row_per_record": True}})
    await _run_task(monkeypatch, LIST_SCHEMA, _list_document(3, 40), fake)
    _, calls = await _run_task(monkeypatch, LIST_SCHEMA, _list_document(2, 40), fake)
    assert _probe_calls(calls)[0]["status"] == "completed"
    assert sum(1 for msg, _ in fake.seen if msg[0]["content"] == PROBE_SYSTEM_RULES) == 2


@pytest.mark.asyncio
async def test_a_rejected_probe_answer_is_not_kept(monkeypatch):
    pages = _list_document(3, 40)
    answers = iter(["not json", json.dumps({"holdings": {"pages": [1, 2, 3], "one_row_per_record": True}})])
    fake = FakeModel()

    async def invoke(messages, **options):
        if messages[0]["content"] == PROBE_SYSTEM_RULES:
            return _response(next(answers))
        return await fake(messages, **options)

    _, first_calls = await _run_task(monkeypatch, LIST_SCHEMA, pages, invoke)
    assert _probe_calls(first_calls)[0]["status"] == "response_rejected"
    second, second_calls = await _run_task(monkeypatch, LIST_SCHEMA, pages, invoke)
    assert _probe_calls(second_calls)[0]["status"] == "completed"
    assert "probe" not in second["context_trace"]["long_lists"]


@pytest.mark.asyncio
async def test_two_long_list_fields_are_both_segmented_and_merged(monkeypatch):
    schema = {"type": "object", "additionalProperties": False,
              "required": ["report_name", "holdings", "trades"],
              "properties": {**LIST_SCHEMA["properties"], "trades": {
                  "type": "array", "items": {
                      "type": "object", "additionalProperties": False,
                      "required": ["contract_name", "quantity"],
                      "properties": {"contract_name": {"type": "string"},
                                     "quantity": {"type": "integer"}}}}}}
    pages = _two_list_document(3, 40)
    fake = FakeModel(probe_answer={
        "holdings": {"pages": [1, 2, 3], "one_row_per_record": True},
        "trades": {"pages": [1, 2, 3], "one_row_per_record": True}}, schema=schema)
    result, _ = await _run_task(monkeypatch, schema, pages, fake)
    payload = result["payload"]
    assert len(payload["holdings"]) == 120 and len(payload["trades"]) == 120
    for index, record in enumerate(payload["trades"], start=1):
        assert record == {"contract_name": f"合约{index:03d}", "quantity": 200 + index}
    trace = result["context_trace"]["long_lists"]
    assert trace["status"] == "completed"
    # 探测页里另一张清单表的行也被并进范围（单行范围），段数从 6 变 7
    assert trace["fields"]["holdings"]["parts"] == 7
    assert trace["fields"]["trades"]["parts"] == 7
    assert trace["fields"]["holdings"]["records"] == 120
    assert trace["fields"]["trades"]["records"] == 120
    part_messages = [msg for msg, _ in fake.seen if msg[-1]["content"].startswith("## 本轮任务")]
    assert sum("写出清单字段 holdings" in msg[-1]["content"] for msg in part_messages) == 7
    assert sum("写出清单字段 trades" in msg[-1]["content"] for msg in part_messages) == 7


@pytest.mark.asyncio
@pytest.mark.parametrize(("schema", "pages_kind", "probe_answer", "expected_status", "extra_calls"), [
    # 像表格行不足 40：不探测
    (LIST_SCHEMA, "few_rows", None, "skipped_few_rows", 0),
    # 没有清单字段：不探测
    ({"type": "object", "additionalProperties": False,
      "properties": {"report_name": {"type": "string"}}}, "big", None, "skipped_no_list", 0),
    # 探测答 {}
    (LIST_SCHEMA, "big", {}, "skipped_not_found", 1),
    # 探测答空页
    (LIST_SCHEMA, "big", {"holdings": {"pages": [], "one_row_per_record": True}},
     "skipped_not_found", 1),
    # one_row_per_record 为 false
    (LIST_SCHEMA, "big", {"holdings": {"pages": [1, 2, 3], "one_row_per_record": False}},
     "skipped_not_found", 1),
    # 探测请求失败
    (LIST_SCHEMA, "big", RuntimeError("provider down"), "skipped_not_found", 1),
    # 探测输出不合格式（合法 JSON 但不是对象）
    (LIST_SCHEMA, "big", "not-json-answer", "skipped_not_found", 1),
])
async def test_no_long_list_keeps_first_pass_messages_byte_identical(
        monkeypatch, schema, pages_kind, probe_answer, expected_status, extra_calls):
    few_rows = pages_kind == "few_rows"
    pages = _list_document(1, 2) if few_rows else _list_document(3, 40)
    fake = FakeModel(probe_answer=probe_answer, schema=schema)
    result, calls = await _run_task(monkeypatch, schema, pages, fake)
    assert result["context_trace"]["long_lists"]["status"] == expected_status
    expected = _expected_first_pass(schema, pages)
    first_pass = next(msg for msg, _ in fake.seen
                      if "## 原文\n" in msg[-1]["content"]
                      and "本轮只写这些记录所在的行号范围" not in msg[-1]["content"]
                      and not msg[-1]["content"].startswith("## 本轮任务"))
    assert first_pass == expected
    assert result["context_trace"]["long_lists"]["row_like_lines"] == (
        3 if few_rows else 0 if expected_status == "skipped_no_list" else 123)
    probe_calls = [call for call in calls if call["unit"].endswith("list-probe")]
    assert len(probe_calls) == extra_calls
    if probe_calls:
        assert probe_calls[0]["status"] in ("completed", "request_failed")
    # 任务照常成功
    if schema == LIST_SCHEMA:
        assert result["payload"]["report_name"] == "资产组合报告"
        assert len(result["payload"]["holdings"]) == (2 if few_rows else 120)


@pytest.mark.asyncio
async def test_range_missing_the_last_page_is_completed_from_probe_pages(monkeypatch):
    def range_handler(fake, messages):
        answer = _default_range_answer(fake, messages)
        rows = _row_lines(messages[-1]["content"].split("## 原文\n", 1)[1], "证券")
        # 模型漏了最后一页：范围只到第 2 页最后一条记录
        answer["data"]["holdings"] = [[rows[0], rows[79]]]
        return answer

    fake = FakeModel(probe_answer={"holdings": {"pages": [1, 2, 3], "one_row_per_record": True}},
                     schema=LIST_SCHEMA, range_handler=range_handler)
    result, _ = await _run_task(monkeypatch, LIST_SCHEMA, _list_document(3, 40), fake)
    # 探测页里的第 3 页行被并进范围：记录齐全，不漏最后 40 条
    assert len(result["payload"]["holdings"]) == 120
    assert result["payload"]["holdings"][-1]["security_name"] == "证券120"
    trace = result["context_trace"]["long_lists"]
    assert trace["status"] == "completed"
    # 补进来的：第 3 页 40 行记录 + 第 1、3 页两行表头
    assert trace["fields"]["holdings"]["added_lines"] == 42


@pytest.mark.asyncio
async def test_empty_model_ranges_use_probe_page_rows(monkeypatch):
    def range_handler(fake, messages):
        answer = _default_range_answer(fake, messages)
        answer["data"]["holdings"] = []
        return answer

    fake = FakeModel(probe_answer={"holdings": {"pages": [1, 2, 3], "one_row_per_record": True}},
                     schema=LIST_SCHEMA, range_handler=range_handler)
    result, _ = await _run_task(monkeypatch, LIST_SCHEMA, _list_document(3, 40), fake)
    # 模型没给任何有效范围：用探测页里的像表格行继续，不再算失败
    assert result["context_trace"]["long_lists"]["status"] == "completed"
    assert len(result["payload"]["holdings"]) == 120
    assert result["context_trace"]["long_lists"]["fields"]["holdings"]["added_lines"] == 123
    # 分段路径之后 unit 上没有残留的预留与对话
    assert "output_tokens" not in result["units"][0]
    assert "transcripts" not in result["units"][0]


# --- 先判断长清单、再选上下文；分段请求只占窗口剩下的空间 ---


def _window_knobs(monkeypatch, window=20500):
    """按整份抽取预留（16000）放不下、按分段预留放得下的窗口。"""
    monkeypatch.setattr(extract_service.settings, "EXTRACT_THINKING", "disabled")
    monkeypatch.setattr(extract_service.settings, "LLM_CONTEXT_WINDOW_TOKENS", window)
    monkeypatch.setattr(extract_service.settings, "LLM_MAX_OUTPUT_TOKENS", 16000)


async def _windowed_invoke(seen, fake, *, probe_answer, first_row=None, fail_first_segment=False):
    async def invoke(messages, **options):
        seen.append((messages, options))
        content = messages[-1]["content"]
        if messages[0]["content"] == PROBE_SYSTEM_RULES:
            return _response(json.dumps(probe_answer, ensure_ascii=False))
        if messages[0]["content"] == QUERY_PLAN_RULES:
            return _response(json.dumps({"holdings": ["证券"]}, ensure_ascii=False))
        if any(msg["content"].startswith("## 本轮任务") for msg in messages):
            task = _task_content(messages)
            match = re.search(r"第 (\d+) 到 (\d+) 行", task)
            start, end = int(match.group(1)), int(match.group(2))
            if fail_first_segment and start <= first_row <= end:
                return _response(json.dumps({"rows": [["bad"]]}, ensure_ascii=False))
            return await _default_part_answer(None, messages)
        if "本轮只写这些记录所在的行号范围" in content:
            return _response(json.dumps(_default_range_answer(fake, messages), ensure_ascii=False))
        return _response(json.dumps(_default_full_answer(fake, messages), ensure_ascii=False))

    return invoke


def _prompt_remaining(messages, window):
    prompt = "\n".join(item.get("content") or "" for item in messages)
    return remaining_context_tokens(prompt, context_window=window, max_output_tokens=0)


@pytest.mark.asyncio
async def test_over_reserve_document_segments_whole_then_falls_back_to_selected_on_part_failure(
        monkeypatch):
    """整份预留放不下、分段预留放得下：先分段；有一段失败则退回按片段选择的原流程。"""
    _window_knobs(monkeypatch)
    pages = _list_document(3, 40)
    source, _ = extract_service.render_document_source_with_blocks(pages)
    first_row = _row_lines(long_lists.numbered_source(source))[0]
    seen = []
    invoke = await _windowed_invoke(
        seen, FakeModel(schema=LIST_SCHEMA),
        probe_answer={"holdings": {"pages": [1, 2, 3], "one_row_per_record": True}},
        first_row=first_row, fail_first_segment=True)
    _allow_requests(monkeypatch)
    monkeypatch.setattr(extract_service, "invoke_llm", invoke)
    calls = []
    result = await extract_service.run_task_extraction(
        spec=_spec(LIST_SCHEMA), parse_data={"pages": pages}, job_id="job", worker_id="worker",
        attempts=1, lost=asyncio.Event(), usage={"requests": 0}, deadline=None,
        request_gate=AsyncMock(), calls=calls,
    )
    window = extract_service.settings.LLM_CONTEXT_WINDOW_TOKENS
    # 分段阶段：带行号第一遍与各段（含修复）的 max_output_tokens 都不超过窗口剩下的量
    range_pass = next((messages, options) for messages, options in seen
                      if "本轮只写这些记录所在的行号范围" in messages[-1]["content"])
    part_requests = [(messages, options) for messages, options in seen
                     if any(msg["content"].startswith("## 本轮任务") for msg in messages)]
    assert part_requests
    for messages, options in [range_pass, *part_requests]:
        assert options["max_output_tokens"] <= _prompt_remaining(messages, window)
    # 第一遍用计划里的预留：恰好是窗口剩下的量
    assert range_pass[1]["max_output_tokens"] == _prompt_remaining(range_pass[0], window)
    # 分段阶段没有 context-plan：只有退回后那次选择有一个
    assert len([messages for messages, _ in seen if messages[0]["content"] == QUERY_PLAN_RULES]) == 1
    plan_index = next(index for index, call in enumerate(calls) if call["unit"] == "context-plan")
    part_indices = [index for index, call in enumerate(calls) if call["unit"].endswith("list-part")]
    assert plan_index > max(part_indices)
    # 退回按片段选择：任务成功，trace 保留失败状态，mode 不再是 whole
    trace = result["context_trace"]
    assert trace["mode"] == "selected"
    assert trace["long_lists"]["status"] == "failed"
    assert trace["long_lists"]["stop_reason"] == "part_invalid"
    assert len(result["payload"]["holdings"]) == 80
    # 分段路径之后 unit 上没有残留的预留与对话
    assert "output_tokens" not in result["units"][0]
    assert "transcripts" not in result["units"][0]


@pytest.mark.asyncio
async def test_over_reserve_document_with_empty_probe_keeps_plain_messages_byte_identical(monkeypatch):
    """同样放不下、探测答没有：走原流程，消息与不加本功能时逐字节相同。"""
    _window_knobs(monkeypatch)
    pages = _list_document(3, 40)
    seen = []
    invoke = await _windowed_invoke(seen, FakeModel(schema=LIST_SCHEMA), probe_answer={})
    result, _ = await _run_task(monkeypatch, LIST_SCHEMA, pages, invoke)
    assert result["context_trace"]["long_lists"]["status"] == "skipped_not_found"
    assert result["context_trace"]["mode"] == "selected"
    assert len(result["payload"]["holdings"]) == 80

    # 对照：完全不做长清单判断时，除探测外的消息逐字节相同
    async def no_long_list_check(*args, **kwargs):
        return None, long_lists._trace_state()

    monkeypatch.setattr(long_lists, "plan_long_lists", no_long_list_check)
    control_seen = []
    control_invoke = await _windowed_invoke(control_seen, FakeModel(schema=LIST_SCHEMA), probe_answer={})
    control_result, _ = await _run_task(monkeypatch, LIST_SCHEMA, pages, control_invoke)
    assert control_result["context_trace"]["mode"] == "selected"
    assert len(control_result["payload"]["holdings"]) == 80
    assert seen[0][0][0]["content"] == PROBE_SYSTEM_RULES
    assert seen[1:] == control_seen


def test_list_output_reserve_floors_shrunk_reserve_and_keeps_unlimited_thinking(monkeypatch):
    messages = [{"role": "system", "content": "规则"}, {"role": "user", "content": "短"}]
    monkeypatch.setattr(extract_service.settings, "EXTRACT_THINKING", "disabled")
    # 预留不超过配置的输出上限，即使上限低于 8192
    monkeypatch.setattr(extract_service.settings, "LLM_MAX_OUTPUT_TOKENS", 8000)
    assert long_lists._list_output_reserve(None, messages) == 8000
    # 窗口剩得少：缩到 8192 为止
    monkeypatch.setattr(extract_service.settings, "LLM_MAX_OUTPUT_TOKENS", 32768)
    monkeypatch.setattr(extract_service.settings, "LLM_CONTEXT_WINDOW_TOKENS", 5000)
    assert long_lists._list_output_reserve(None, messages) == long_lists.MIN_LIST_OUTPUT_TOKENS
    # 思考开着但不限长：不缩小预留
    monkeypatch.setattr(extract_service.settings, "EXTRACT_THINKING", "enabled")
    full_reserve = max(extract_service.settings.LLM_MAX_OUTPUT_TOKENS,
                       extract_service.settings.EXTRACT_OUTPUT_RESERVE_TOKENS)
    assert long_lists._list_output_reserve(None, messages) == full_reserve
    # 限长思考：答案预留取小，思考预算再加在上面
    monkeypatch.setattr(extract_service.settings, "EXTRACT_THINKING_BUDGET_TOKENS", 1000)
    monkeypatch.setattr(extract_service.settings, "LLM_MODEL_ID", "qwen-model")
    assert long_lists._list_output_reserve("enabled", messages) == (
        long_lists.MIN_LIST_OUTPUT_TOKENS + 1000)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_rows", [
    [["bad"]],                                        # 长度不对
    [["x", "证券001", "Put", ["M1"], 101]],           # 行号不是整数
])
async def test_part_wrong_shape_repairs_once_then_succeeds(monkeypatch, bad_rows):
    state = {"bad": True}

    async def part_handler(fake, messages):
        if state["bad"]:
            state["bad"] = False
            return _response(json.dumps({"rows": bad_rows}, ensure_ascii=False))
        return await _default_part_answer(fake, messages)

    pages = _list_document(3, 40)
    fake = FakeModel(probe_answer={"holdings": {"pages": [1, 2, 3], "one_row_per_record": True}},
                     schema=LIST_SCHEMA, part_handler=part_handler)
    result, calls = await _run_task(monkeypatch, LIST_SCHEMA, pages, fake)
    assert len(result["payload"]["holdings"]) == 120
    assert result["context_trace"]["long_lists"]["status"] == "completed"
    part_calls = [call for call in calls if call["unit"].endswith("list-part")]
    assert len(part_calls) == 7  # 6 段 + 1 次修复
    rejected = [call for call in part_calls if call["status"] == "response_rejected"]
    assert len(rejected) == 1 and rejected[0]["reason"] == "part_invalid"
    repaired = [msg[-1]["content"] for msg, _ in fake.seen if "请重新输出" in msg[-1]["content"]]
    assert repaired and ("每条记录必须是恰好 5 个值的数组" in repaired[0]
                         or "line 必须是正整数行号" in repaired[0])


@pytest.mark.asyncio
async def test_part_repair_failing_again_falls_back_to_the_plain_first_pass(monkeypatch):
    async def part_handler(fake, messages):
        return _response(json.dumps({"rows": [["bad"]]}, ensure_ascii=False))

    pages = _list_document(3, 40)
    fake = FakeModel(probe_answer={"holdings": {"pages": [1, 2, 3], "one_row_per_record": True}},
                     schema=LIST_SCHEMA, part_handler=part_handler)
    result, calls = await _run_task(monkeypatch, LIST_SCHEMA, pages, fake)
    # 任务成功：退回原 Schema、原渲染的第一遍
    assert len(result["payload"]["holdings"]) == 120
    trace = result["context_trace"]["long_lists"]
    assert trace["status"] == "failed" and trace["stop_reason"] == "part_invalid"
    # 退回的第一遍消息与不加本功能时逐字节相同
    fallback = [msg for msg, _ in fake.seen
                if "## 原文\n" in msg[-1]["content"]
                and "本轮只写这些记录所在的行号范围" not in msg[-1]["content"]
                and not msg[-1]["content"].startswith("## 本轮任务")]
    assert fallback == [_expected_first_pass(LIST_SCHEMA, pages)]


@pytest.mark.asyncio
async def test_only_the_recognized_list_field_is_replaced_by_ranges(monkeypatch):
    schema = {**LIST_SCHEMA, "properties": {**LIST_SCHEMA["properties"], "trades": {
        "type": "array", "description": "成交", "items": {
            "type": "object", "additionalProperties": False, "required": ["contract_name", "quantity"],
            "properties": {"contract_name": {"type": "string"}, "quantity": {"type": "integer"}}}}}}
    pages = _two_list_document(3, 40)

    def range_handler(fake, messages):
        answer = _default_range_answer(fake, messages)
        answer["data"]["trades"] = [{"contract_name": "合约001", "quantity": 201}]
        return answer

    fake = FakeModel(probe_answer={"holdings": {"pages": [1, 2, 3], "one_row_per_record": True}},
                     schema=schema, range_handler=range_handler)
    result, _ = await _run_task(monkeypatch, schema, pages, fake)
    assert result["context_trace"]["long_lists"]["status"] == "completed"
    assert len(result["payload"]["holdings"]) == 120
    assert result["payload"]["trades"] == [{"contract_name": "合约001", "quantity": 201}]
    probe = next(msg for msg, _ in fake.seen if msg[0]["content"] == PROBE_SYSTEM_RULES)[-1]["content"]
    assert json.loads(probe.rsplit("\n", 1)[1]) == {
        name: {"pages": [], "one_row_per_record": False} for name in ("holdings", "trades")}


@pytest.mark.asyncio
async def test_parts_without_any_record_fall_back_to_the_plain_first_pass(monkeypatch):
    async def part_handler(fake, messages):
        return _response('{"rows": []}')

    fake = FakeModel(probe_answer={"holdings": {"pages": [1, 2, 3], "one_row_per_record": True}},
                     part_handler=part_handler)
    result, _ = await _run_task(monkeypatch, LIST_SCHEMA, _list_document(3, 40), fake)
    assert result["context_trace"]["long_lists"]["stop_reason"] == "no_records"
    assert len(result["payload"]["holdings"]) == 120


@pytest.mark.asyncio
async def test_truncated_part_splits_in_half_and_completes(monkeypatch):
    state = {"truncated": True, "range": None}

    async def part_handler(fake, messages):
        content = messages[-1]["content"]
        if state["truncated"]:
            state["truncated"] = False
            match = re.search(r"第 (\d+) 到 (\d+) 行", content)
            state["range"] = (int(match.group(1)), int(match.group(2)))
            return _response('{"rows": [', finish_reason="length")
        return await _default_part_answer(fake, messages)

    pages = _list_document(3, 40)
    fake = FakeModel(probe_answer={"holdings": {"pages": [1, 2, 3], "one_row_per_record": True}},
                     schema=LIST_SCHEMA, part_handler=part_handler)
    result, calls = await _run_task(monkeypatch, LIST_SCHEMA, pages, fake)
    assert len(result["payload"]["holdings"]) == 120
    assert result["context_trace"]["long_lists"]["status"] == "completed"
    # 6 段的第一次请求 + 被截断段的两个半段 = 8
    assert len([call for call in calls if call["unit"].endswith("list-part")]) == 8
    truncated = [call for call in calls if call.get("reason") == "part_truncated"]
    assert len(truncated) == 1 and truncated[0]["status"] == "response_rejected"
    start, end = state["range"]
    mid = start + (end - start) // 2
    halves = [(int(a), int(b)) for msg, _ in fake.seen if msg[-1]["content"].startswith("## 本轮任务")
              for (a, b) in [re.search(r"第 (\d+) 到 (\d+) 行", msg[-1]["content"]).groups()]]
    assert (start, mid) in halves and (mid + 1, end) in halves


@pytest.mark.asyncio
async def test_transport_error_retries_once_then_succeeds(monkeypatch):
    state = {"failed": False}

    async def part_handler(fake, messages):
        if not state["failed"]:
            state["failed"] = True
            raise httpx.NetworkError("connection reset")
        return await _default_part_answer(fake, messages)

    pages = _list_document(3, 40)
    fake = FakeModel(probe_answer={"holdings": {"pages": [1, 2, 3], "one_row_per_record": True}},
                     schema=LIST_SCHEMA, part_handler=part_handler)
    result, calls = await _run_task(monkeypatch, LIST_SCHEMA, pages, fake)
    assert len(result["payload"]["holdings"]) == 120
    assert result["context_trace"]["long_lists"]["status"] == "completed"
    part_calls = [call for call in calls if call["unit"].endswith("list-part")]
    assert len(part_calls) == 7  # 6 段 + 1 次传输重试
    assert sum(1 for call in part_calls if call["status"] == "request_failed") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("denial", "reason"), [
    ("budget_requests_exhausted", "budget_requests_exhausted"),
    ("claim_lost", "claim_lost"),
])
async def test_quota_exhaustion_and_control_loss_fail_the_task_directly(monkeypatch, denial, reason):
    gate = AsyncMock()

    async def gate_side_effect(stage):
        if stage == "list_part":
            raise ExtractFailure(denial, "list_part")

    gate.side_effect = gate_side_effect
    fake = FakeModel(probe_answer={"holdings": {"pages": [1, 2, 3], "one_row_per_record": True}},
                     schema=LIST_SCHEMA)
    with pytest.raises(ExtractFailure) as caught:
        await _run_task(monkeypatch, LIST_SCHEMA, _list_document(3, 40), fake, gate=gate)
    assert caught.value.reason == reason


@pytest.mark.asyncio
async def test_a_failing_part_cancels_the_other_parts_and_the_job_falls_back(monkeypatch):
    source, _ = extract_service.render_document_source_with_blocks(_list_document(3, 40))
    first_start = _row_lines(long_lists.numbered_source(source))[0]
    state = {"cancelled": 0, "answered": 0}

    async def part_handler(fake, messages):
        content = _task_content(messages)
        match = re.search(r"第 (\d+) 到 (\d+) 行", content)
        start, end = int(match.group(1)), int(match.group(2))
        if start <= first_start <= end:
            return _response(json.dumps({"rows": [["bad"]]}, ensure_ascii=False))
        try:
            await asyncio.sleep(0.2)
        except asyncio.CancelledError:
            state["cancelled"] += 1
            raise
        state["answered"] += 1
        return await _default_part_answer(fake, messages)

    fake = FakeModel(probe_answer={"holdings": {"pages": [1, 2, 3], "one_row_per_record": True}},
                     schema=LIST_SCHEMA, part_handler=part_handler)
    result, _ = await _run_task(monkeypatch, LIST_SCHEMA, _list_document(3, 40), fake)
    assert len(result["payload"]["holdings"]) == 120
    assert result["context_trace"]["long_lists"]["status"] == "failed"
    assert result["context_trace"]["long_lists"]["stop_reason"] == "part_invalid"
    assert state["cancelled"] >= 1 and state["answered"] < 5


CATEGORY_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["report_name", "holdings"],
    "properties": {
        "report_name": {"type": "string"},
        "holdings": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": ["security_name", "category", "market"],
            "properties": {
                "security_name": {"type": "string"},
                "category": {"type": "string", "enum": ["权益", "固收", "衍生品"]},
                "market": {"type": "string"},
            }}},
    },
}


def _category_document():
    header = ["名称", "数量"]
    rows = [[f"证券{index:03d}", str(index * 10)] for index in range(1, 41)]
    return [{"page_no": 1, "blocks": [
        {"id": "p1-b1", "type": "text", "text": "资产组合报告", "reading_order": 1},
        {"id": "p1-b2", "type": "text", "text": "A股持仓明细", "reading_order": 2},
        {"id": "p1-b3", "type": "table", "table_html": _html_table([header, *rows]), "reading_order": 3},
    ]}]


async def _category_part_answer(fake, messages):
    content = messages[-1]["content"]
    match = re.search(r"第 (\d+) 到 (\d+) 行：\n(.*)$", content, re.DOTALL)
    rows = []
    for line in match.group(3).split("\n"):
        row = re.match(r"(\d+)\|证券(\d{3})\t(\d+)", line)
        if row:
            rows.append([int(row.group(1)), f"证券{row.group(2)}", "权益", "A股"])
    return _response(json.dumps({"rows": rows}, ensure_ascii=False))


@pytest.mark.asyncio
async def test_classified_values_get_the_record_line_and_inherited_values_locate_to_the_heading(
        monkeypatch):
    fake = FakeModel(probe_answer={"holdings": {"pages": [1], "one_row_per_record": True}},
                     schema=CATEGORY_SCHEMA, part_handler=_category_part_answer)
    result, _ = await _run_task(monkeypatch, CATEGORY_SCHEMA, _category_document(), fake)
    payload = result["payload"]
    assert len(payload["holdings"]) == 40
    assert payload["holdings"][0] == {"security_name": "证券001", "category": "权益", "market": "A股"}
    evidence = result["evidence"]
    # 归类字段「权益」原文里没有：来源是记录开始的那一行（表体行，块为表格块）
    category = evidence["/holdings/0/category"]
    assert category["state"] == "supported"
    assert category["supports"][0]["block_id"] == "p1-b3"
    assert category["supports"][0]["quote"] == "证券001\t10"
    # 继承自上级标题的「A股」由程序定位到标题行
    market = evidence["/holdings/0/market"]
    assert market["state"] == "supported"
    assert market["supports"][0]["block_id"] == "p1-b2"
    # 没有选出处，也没有补读
    context = result["routing"]["context"]
    assert context["cite"]["status"] == "skipped_no_values"
    assert context["reread"]["rounds"] == 0
    assert not any("来源选择器" in msg[0]["content"] for msg, _ in fake.seen)


@pytest.mark.asyncio
async def test_list_fields_do_not_enter_reread_but_other_fields_do(monkeypatch):
    schema = {"type": "object", "additionalProperties": False,
              "properties": {
                  "report_name": {"type": "string"},
                  "note": {"type": "string"},
                  "holdings": {"type": "array", "items": {
                      "type": "object", "additionalProperties": False,
                      "required": ["security_name", "category"],
                      "properties": {
                          "security_name": {"type": "string"},
                          "category": {"type": "string", "enum": ["权益", "期权"]}}}}}}
    pages = _category_document()
    pages[0]["blocks"][0]["text"] = "资产组合报告 备注值"
    state = {"ranges": None}

    async def invoke(messages, **options):
        content = messages[-1]["content"]
        if messages[0]["content"] == PROBE_SYSTEM_RULES:
            return _response(json.dumps({"holdings": {"pages": [1], "one_row_per_record": True}},
                                        ensure_ascii=False))
        if content.startswith("## 本轮任务"):
            match = re.search(r"第 (\d+) 到 (\d+) 行：\n(.*)$", content, re.DOTALL)
            rows = []
            for line in match.group(3).split("\n"):
                row = re.match(r"(\d+)\|证券(\d{3})\t(\d+)", line)
                if row:
                    rows.append([int(row.group(1)), f"证券{row.group(2)}", "权益"])
            # 越界的一条：行号 1 是原文说明行（没有块编号），归类值原文里不存在
            rows.append([1, "证券外", "期权"])
            return _response(json.dumps({"rows": rows}, ensure_ascii=False))
        if "本轮只写这些记录所在的行号范围" in content:
            source = content.split("## 原文\n", 1)[1]
            lines = _row_lines(source)
            state["ranges"] = [[lines[0], lines[-1]]]
            # note 的值和来源都有问题：值不在原文里、块也不在已读范围里
            return _response(json.dumps({
                "data": {"report_name": "资产组合报告", "note": "发明值",
                         "holdings": state["ranges"]},
                "evidence": {"/note": [{"block_id": "p9-b9"}]}}, ensure_ascii=False))
        if "待核对初稿" in content:
            return _response(json.dumps({"data": {"note": "备注值"},
                                         "evidence": {"/note": [{"block_id": "p1-b1"}]}},
                                        ensure_ascii=False))
        # 选出处调用失败：note 与清单里的越界记录都进补读候选，但清单字段被排除
        return _response("not json")

    result, _ = await _run_task(monkeypatch, schema, pages, invoke)
    payload = result["payload"]
    assert payload["note"] == "备注值"
    assert len(payload["holdings"]) == 40
    assert all(record["category"] == "权益" for record in payload["holdings"])
    reread = result["routing"]["context"]["reread"]
    assert reread["rounds"] == 1 and reread["fields"] == ["note"]
    assert reread["suspected_fields"] == ["note"]
    assert result["context_trace"]["long_lists"]["status"] == "completed"
    # 清单里的越界记录（原文说明行，没有块编号）：不进补读，按无依据清掉整个成员
    removed = result["evidence"]["/holdings"]
    assert removed["state"] == "unresolved" and removed["reason"] == "insufficient"
    assert removed["removed_members"] == 1
    assert result["evidence"]["/holdings/0/category"]["state"] == "supported"


@pytest.mark.asyncio
async def test_trace_and_routing_carry_no_values_or_source_text(monkeypatch):
    pages = _list_document(3, 40)
    fake = FakeModel(probe_answer={"holdings": {"pages": [1, 2, 3], "one_row_per_record": True}},
                     schema=LIST_SCHEMA)
    result, calls = await _run_task(monkeypatch, LIST_SCHEMA, pages, fake)
    serialized = (json.dumps(result["context_trace"]["long_lists"], ensure_ascii=False)
                  + json.dumps(result["routing"]["context"]["long_lists"], ensure_ascii=False)
                  + json.dumps(calls, ensure_ascii=False))
    for fragment in ("证券", "资产组合报告", "Put", "Call", "M0", "p1-b3"):
        assert fragment not in serialized


def test_merge_locate_verify_500_records_stays_fast():
    """500 条记录、每条 12 列的合并+定位+核验（不含模型调用）放宽阈值 30 秒。"""
    rows = 500
    columns = 12
    header = [f"列{index}" for index in range(columns)]
    table_rows = []
    records = []
    for index in range(1, rows + 1):
        cells = [f"证券{index:04d}", str(index * 3), f"{index * 7}.5"] + [
            f"值{column}{index:04d}" for column in range(3, columns - 1)] + [f"归{index % 7}"]
        table_rows.append(cells)
        records.append({f"c{column}": (index * 3 if column == 1
                                       else index * 7.5 if column == 2
                                       else cells[column])
                        for column in range(columns)})
    schema = {"type": "object", "properties": {"rows": {"type": "array", "items": {
        "type": "object", "required": [f"c{column}" for column in range(columns)],
        "properties": {f"c{column}": (
            {"type": "integer"} if column == 1
            else {"type": "number"} if column == 2
            else {"type": "string", "enum": [f"归{value}" for value in range(7)]} if column == columns - 1
            else {"type": "string"})
            for column in range(columns)}}}}}
    pages = [{"page_no": 1, "blocks": [
        {"id": "p1-b1", "type": "text", "text": "资产组合报告", "reading_order": 1},
        {"id": "p1-b2", "type": "table", "table_html": _html_table([header, *table_rows]),
         "reading_order": 2},
    ]}]
    source, blocks = extract_service.render_document_source_with_blocks(pages)
    numbered = long_lists.numbered_source(source).split("\n")[1:]
    row_line_nos = _row_lines(long_lists.numbered_source(source), "证券")
    ranges = [(row_line_nos[0], row_line_nos[-1])]
    segments = plan_segments(ranges, numbered)
    parts = []
    for start, end in segments:
        part_rows = []
        for line in numbered[start - 1:end]:
            match = re.match(r"(\d+)\|证券(\d{4})", line)
            if match:
                index = int(match.group(2))
                part_rows.append((int(match.group(1)), records[index - 1]))
        parts.append((start, end, part_rows))
    payload = {"rows": None}
    started = time.monotonic()
    merged, stats = merge_field_rows(parts)
    payload["rows"] = [record for _, record in merged]
    lines_by_record = {"rows": [line for line, _ in merged]}
    evidence = locate_task_evidence(schema, payload, {}, blocks)
    evidence = record_line_evidence(schema, payload, evidence, lines_by_record,
                                    long_lists.numbered_source(source), blocks)
    evidence, issues = verify_task_evidence(schema, payload, evidence, blocks, coverage="full")
    elapsed = time.monotonic() - started
    assert stats["records"] == rows
    assert payload["rows"][-1]["c0"] == f"证券{rows:04d}"
    assert evidence[f"/rows/{rows - 1}/c0"]["state"] == "supported"
    assert evidence[f"/rows/{rows - 1}/c{columns - 1}"]["state"] == "supported"
    assert elapsed < 30, f"合并+定位+核验耗时 {elapsed:.1f} 秒"


def _slow_probe(fake, *, full_seconds=0.0):
    """The probe answers only after the event loop has moved on, as a real request does."""
    started = []

    async def call(messages, **options):
        probe = messages[0]["content"] == PROBE_SYSTEM_RULES
        started.append(("probe" if probe else options.get("logical_call_id"), asyncio.get_running_loop().time()))
        await asyncio.sleep(0.03 if probe else full_seconds)
        return await fake(messages, **options)

    return call, started


@pytest.mark.asyncio
async def test_first_pass_starts_beside_the_probe_and_its_draft_is_used(monkeypatch):
    fake = FakeModel(probe_answer={"holdings": {"pages": [], "one_row_per_record": False}})
    call, started = _slow_probe(fake)
    result, calls = await _run_task(monkeypatch, LIST_SCHEMA, _list_document(1, 45), call)
    assert result["context_trace"]["long_lists"]["status"] == "skipped_not_found"
    assert [name for name, _ in started] == ["probe", "job:unit:doc:ahead"]
    assert started[1][1] - started[0][1] < 0.02
    assert sorted(item["unit"] for item in calls) == ["doc", "list-probe"]


@pytest.mark.asyncio
async def test_a_found_long_list_drops_the_draft_that_started_early(monkeypatch):
    fake = FakeModel(probe_answer={"holdings": {"pages": [1], "one_row_per_record": True}})
    call, started = _slow_probe(fake, full_seconds=0.05)
    result, calls = await _run_task(monkeypatch, LIST_SCHEMA, _list_document(1, 45), call)
    assert result["context_trace"]["long_lists"]["status"] == "completed"
    assert len(result["payload"]["holdings"]) == 45
    # The dropped request is on the ledger, and the segmented pass never shares its call id.
    assert [item["unit"] for item in calls if item.get("status") == "cancelled"] == ["doc"]
    ids = [name for name, _ in started]
    assert "job:unit:doc:ahead" in ids and "job:unit:doc" in ids


@pytest.mark.asyncio
async def test_a_fatal_probe_failure_also_stops_the_early_first_pass(monkeypatch):
    finished = []

    async def gate(stage):
        await asyncio.sleep(0.01)
        raise extract_service.ExtractFailure("claim_lost", stage)

    async def model(messages, **options):
        await asyncio.sleep(0.2)
        finished.append(1)

    with pytest.raises(extract_service.ExtractFailure):
        await _run_task(monkeypatch, LIST_SCHEMA, _list_document(1, 45), model, gate=gate)
    await asyncio.sleep(0.25)
    assert finished == []
