"""检索工具：grep/search/read/table/outline 与 call 分发。"""

import pytest

from services.extract_prompt import estimate_tokens
from services.extract_service import render_document_source_with_blocks
from services.source_tools import SourceToolError, SourceWorkspace


def page(number, *entries, width=None):
    blocks = []
    for index, entry in enumerate(entries, 1):
        kind, text = entry[0], entry[1]
        extra = entry[2] if len(entry) > 2 else {}
        blocks.append({"id": f"p{number}-b{index}", "type": kind, "text": text,
                       "reading_order": index, "source": "native-text", **extra})
    data = {"page_no": number, "blocks": blocks}
    if width is not None:
        data["width"] = width
    return data


def workspace(pages, *, sent=(), engine=None):
    _, visible = render_document_source_with_blocks(pages)
    parse_data = {"pages": pages}
    if engine is not None:
        parse_data["engine"] = engine
    return SourceWorkspace(parse_data, visible, sent=sent)


def table_html(rows, header=("名称", "金额")):
    head = "".join(f"<th>{cell}</th>" for cell in header)
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    return f"<table><tr>{head}</tr>{body}</table>"


def test_grep_folds_case_width_and_whitespace():
    source = workspace([
        page(1, ("text", "ABC 公司的注册资本为100万元")),
        page(2, ("text", "备注：a.c 表示缩写")),
    ])
    assert "[p1-b1]" in source.grep("ＡＢＣ")
    assert "[p1-b1]" in source.grep("Abc")
    assert "[p1-b1]" in source.grep("注册 资本")
    hits, total = source.grep_hits("a.c")
    assert hits == ["p2-b1"]
    assert total == 1


def test_grep_keeps_reading_order_limit_and_empty_hint():
    source = workspace([page(number, ("text", f"发票号码 {number:03d}")) for number in range(1, 5)])
    hits, total = source.grep_hits("发票", limit=2)
    assert hits == ["p1-b1", "p2-b1"]
    assert total == 4
    text = source.grep("发票", limit=2)
    assert text.splitlines()[0] == "「发票」命中 4 块（按阅读顺序）："
    assert "只列出前 2 块；用更具体的写法缩小范围。" in text
    assert "p3-b1" not in text
    assert source.grep("不存在") == (
        "「不存在」0 块：没有。换更短、更少见、原文更可能用的写法再查，不要原样重复。")


def test_read_blocks_collapse_in_grep_and_search():
    source = workspace([page(1, ("text", "合同编号 A-1")),
                        page(2, ("text", "合同附件说明"))], sent=["p1-b1"])
    grep_text = source.grep("合同")
    assert "[p1-b1] 第 1 页（已读）" in grep_text
    assert "A-1" not in grep_text
    search_text = source.search(["合同"])
    assert "[p1-b1] 第 1 页（已读）" in search_text
    assert "[p2-b1] 第 2 页" in search_text
    assert "附件说明" in search_text
    assert source.coverage() == (1, 2)


def test_grep_records_snippet_blocks_as_shown_and_read_returns_them_in_full():
    source = workspace([page(1, ("text", "合同编号 A-1")),
                        page(2, ("text", "合同附件说明"))], sent=["p1-b1"])
    text = source.grep("合同")
    assert "[p2-b1] 第 2 页" in text
    # 片段露出的块记进 shown，不进 sent（「已读」折叠不变）。
    assert source.shown == {"p2-b1"}
    assert source.sent == {"p1-b1"}
    # 已读块照旧折叠成（已读），不算片段露出。
    assert "[p1-b1] 第 1 页（已读）" in text
    # 片段块之后 read 仍返回全文，不折叠。
    assert "[p2-b1] 合同附件说明" in source.read(blocks=["p2-b1"], neighbors=0)


def test_search_records_snippet_blocks_as_shown():
    source = workspace([page(1, ("text", "合同编号 A-1")),
                        page(2, ("text", "合同附件说明"))], sent=["p1-b1"])
    text = source.search(["合同"])
    assert "[p2-b1] 第 2 页" in text
    assert "附件说明" in text
    assert source.shown == {"p2-b1"}
    assert source.sent == {"p1-b1"}


def test_render_read_shows_sent_blocks_in_full():
    source = workspace([page(1, ("text", "第一页内容")),
                        page(2, ("text", "第二页内容"))])
    source.read(blocks=["p1-b1"], neighbors=0)
    sent_before = set(source.sent)
    rendered = source.render_read(["p1-b1", "p2-b1"])
    assert "[页 1]\n[p1-b1] 第一页内容" in rendered
    assert "[页 2]\n[p2-b1] 第二页内容" in rendered
    assert "已读" not in rendered
    assert source.sent == sent_before
    assert source.render_read(["p9-b9"]) == ""


def test_search_ranks_rare_terms_and_titles_first():
    source = workspace([
        page(1, ("text", "公司简介")),
        page(2, ("text", "公司地址")),
        page(3, ("text", "公司电话")),
        page(4, ("text", "公司传真")),
        page(5, ("paragraph_title", "保荐机构")),
    ])
    hits = source.search_hits(["公司 保荐机构"])
    assert hits[0] == "p5-b1"
    assert "p1-b1" in hits

    source = workspace([
        page(1, ("text", "付款日期：2024年1月1日")),
        page(2, ("paragraph_title", "付款日期")),
    ])
    assert source.search_hits(["付款日期"])[0] == "p2-b1"


def test_search_matches_reworded_cjk_bigrams():
    source = workspace([page(1, ("text", "付款的日期为2024年1月1日")),
                        page(2, ("text", "无关的条款"))])
    assert source.search_hits(["付款日期"]) == ["p1-b1"]
    assert "[p1-b1] 第 1 页" in source.search(["付款日期"])


def test_search_merges_queries_truncates_and_validates_count():
    source = workspace([page(1, ("text", "甲方名称")), page(2, ("text", "乙方名称"))])
    assert set(source.search_hits(["甲方", "乙方"])) == {"p1-b1", "p2-b1"}
    assert len(source.search_hits(["甲方", "乙方"], top=1)) == 1
    text = source.search(["甲方", "乙方"], top=1)
    assert text.splitlines()[0] == "「甲方」「乙方」：2 块相关，按相关度列出前 1 块："
    with pytest.raises(SourceToolError):
        source.search_hits([])
    with pytest.raises(SourceToolError):
        source.search_hits(["甲方"] * 6)


def test_read_expands_neighbors_pages_and_rows():
    source = workspace([
        page(1, ("text", "第一页第一段"), ("text", "第一页第二段")),
        page(2, ("text", "第二页第一段"), ("text", "第二页第二段")),
        page(3, ("text", "第三页第一段")),
    ])
    assert source.read_ids(blocks=["p1-b2"], neighbors=1) == ["p1-b1", "p1-b2", "p2-b1"]
    assert source.read_ids(pages=[2]) == ["p2-b1", "p2-b2"]
    text = source.read(pages=[2])
    assert text.splitlines()[0] == "[页 2]"
    assert "[p2-b1] 第二页第一段" in text
    assert text.splitlines()[-1] == "已读 2/5 块"
    assert source.coverage() == (2, 5)
    assert "[p2-b1]（已读，见前文）" in source.read(blocks=["p2-b1"], neighbors=0)

    rows = workspace([
        page(1, ("text", "名称", {"bbox": [100, 100, 200, 120]}),
                 ("text", "示例公司", {"bbox": [300, 100, 450, 120]}), width=1000),
    ])
    row_text = rows.read(pages=[1])
    assert "[p1-b1] 名称  示例公司" in row_text
    assert "[p1-b2]" not in row_text
    assert "[p1-b1]（已读，见前文）" in rows.read(pages=[1])


def test_read_budget_omits_blocks_and_reports_coverage():
    source = workspace([
        page(1, ("text", "第一段正文"), ("text", "第二段正文")),
        page(2, ("text", "第三段正文")),
    ])
    text = source.read(pages=[1, 2], budget_tokens=1)
    assert "[p1-b1] 第一段正文" in text
    assert "还有 2 块没有返回：p1-b2,p2-b1" in text
    assert source.sent == {"p1-b1"}
    assert text.splitlines()[-1] == "已读 1/3 块"

    missing = source.read(blocks=["p9-b9"], pages=[99])
    assert "没有这些块：p9-b9" in missing
    assert "没有这些页：99" in missing
    assert missing.splitlines()[-1] == "已读 1/3 块"

    many = workspace([page(number, *[("text", f"第{number}页第{index}段") for index in range(1, 5)])
                      for number in range(1, 9)])
    crowded = many.read(pages=list(range(1, 9)), budget_tokens=1)
    assert "还有 31 块没有返回，在第 1-8 页" in crowded

    wide = workspace([page(number, ("text", f"第{number}页正文")) for number in range(1, 11)])
    assert "没有读：9-10 页（一次最多 8 页）" in wide.read(pages=list(range(1, 11)))


def test_table_joins_continuation_chain_and_pages_rows():
    first = [(f"甲{index}", str(index)) for index in range(1, 62)]
    second = [("乙1", "1"), ("乙2", "2")]
    source = workspace([
        page(1, ("text", "清单说明"), ("table", "表一", {"table_html": table_html(first)})),
        page(2, ("table", "续表", {"table_html": table_html(second)}), ("text", "备注")),
    ])
    text = source.table("p1-b2")
    lines = text.splitlines()
    assert lines[0] == "表格 [p1-b2 → p2-b1]（第 1–2 页；按合并单元格展开；共 63 行）"
    assert lines[1] == "列：名称 | 金额"
    assert lines[2] == "1: 甲1 | 1"
    assert "60: 甲60 | 60" in lines
    assert lines[-1] == '还有 3 行：table(block="p1-b2", start_row=60)'
    assert source.sent == {"p1-b2", "p2-b1"}

    rest = source.table("p1-b2", start_row=60)
    assert "61: 甲61 | 61" in rest
    assert "62: 乙1 | 1" in rest
    assert "63: 乙2 | 2" in rest
    assert "还有" not in rest

    with pytest.raises(SourceToolError, match="不是表格块"):
        source.table("p1-b1")


def test_outline_lists_pages_shortens_and_truncates():
    long_title = "第一章 " + "总则" * 40
    para = "没有标题的这一页开头文字很长" * 5
    source = workspace([
        page(1, ("paragraph_title", long_title), ("text", "正文一")),
        page(2, ("text", para)),
        page(3, *[("paragraph_title", f"第{index}节 附则") for index in range(1, 5)],
                 ("table", "表名", {"table_html": table_html([("甲", "1")])})),
    ])
    full = source.outline().splitlines()
    assert full[0] == "文档共 3 页、8 块。"
    assert full[1] == f"[页 1] [p1-b1] {long_title[:60]}"
    assert full[2] == f"[页 2] [p2-b1] {para[:80]}"
    assert full[3] == ("[页 3] [p3-b1] 第1节 附则 | [p3-b2] 第2节 附则 | [p3-b3] 第3节 附则"
                       " | [p3-b4] 第4节 附则 | 表格 [p3-b5] 表名 名称 金额 甲 1")

    level2 = [
        "文档共 3 页、8 块。",
        f"[页 1] [p1-b1] {long_title[:60]}",
        f"[页 2] [p2-b1] {para[:40]}",
        "[页 3] [p3-b1] 第1节 附则 | [p3-b2] 第2节 附则 | [p3-b3] 第3节 附则 | [p3-b4] 第4节 附则",
    ]
    assert source.outline(budget_tokens=estimate_tokens("\n".join(level2))) == "\n".join(level2)

    level3 = [
        "文档共 3 页、8 块。",
        f"[页 1] [p1-b1] {long_title[:30]}",
        "[页 2]",
        "[页 3] [p3-b1] 第1节 附则 | [p3-b2] 第2节 附则 | [p3-b3] 第3节 附则",
    ]
    assert source.outline(budget_tokens=estimate_tokens("\n".join(level3))) == "\n".join(level3)

    truncated = source.outline(budget_tokens=1)
    assert truncated.splitlines()[0] == "文档共 3 页、8 块。"
    assert truncated.splitlines()[-1] == (
        '（目录过长：第 1 页以后没有列出，用 outline(pages="1-3") 分段查看）')

    assert source.outline(pages="2").splitlines()[1] == f"[页 2] [p2-b1] {para[:80]}"


def test_call_returns_errors_and_rejects_repeated_calls():
    source = workspace([page(1, ("text", "合同正文"))])
    assert source.call("choose", "{}") == "没有这个工具：choose"
    assert source.call("grep", "not json") == "参数有误：参数必须是 JSON 对象"
    assert source.call("grep", "[]") == "参数有误：参数必须是 JSON 对象"
    assert source.call("grep", '{"pattern": 3}') == "参数有误：pattern 的类型不对"
    assert source.call("grep", {"pattern": "合同", "limit": True}) == "参数有误：limit 的类型不对"
    assert source.call("read", '{"pages": [true]}') == "参数有误：pages 的类型不对"
    assert source.call("table", '{"block": "p1-b1"}') == "参数有误：不是表格块"

    assert source.call("grep", {"pattern": "合同"}).startswith("「合同」命中 1 块")
    duplicate = "同样的调用前面已经做过，结果见前文；换个写法，或直接用已有结果。"
    assert source.call("grep", '{"pattern": "合同"}') == duplicate
    assert source.call("search", {"queries": ["合同"]}).startswith("「合同」：")
    assert source.call("search", '{"queries": ["合同"]}') == duplicate


def test_search_index_skips_visual_and_placeholder_blocks():
    source = workspace([
        page(1, ("image", "保荐机构图片说明")),
        page(2, ("text", "保荐机构正文")),
    ])
    assert source.search_hits(["保荐机构"]) == ["p2-b1"]
    assert source.grep_hits("保荐机构")[0] == ["p1-b1", "p2-b1"]

    source = workspace([
        page(1, ("equation", "付款日期公式占位")),
        page(2, ("text", "付款日期正文")),
    ], engine={"image_placeholders": ["p1-b1"]})
    assert source.search_hits(["付款日期"]) == ["p2-b1"]
    assert source.grep_hits("付款日期")[0] == ["p1-b1", "p2-b1"]


def test_grep_splits_on_full_width_bar():
    source = workspace([page(1, ("text", "注册资本 100 万元")), page(2, ("text", "注册资金 50 万元"))])
    assert source.grep_hits("注册资本｜注册资金") == (["p1-b1", "p2-b1"], 2)


def test_search_prefers_the_block_whose_page_also_matches():
    # Same block text on two pages: only page 2 also holds the other query words, as a form label does.
    source = workspace([
        page(1, ("text", "编号")),
        page(2, ("text", "合同条款"), ("text", "编号")),
    ])
    hits = source.search_hits(["合同编号"])
    assert hits.index("p2-b2") < hits.index("p1-b1")
