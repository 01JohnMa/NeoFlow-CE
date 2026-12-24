"""verbatim_slicer 单测：文档顺序、跨页、页眉页脚跳过、表格投影与三类失败语义。"""

import pytest

from services.parse_result import Block, Page, ParseResult
from services.verbatim_slicer import (
    BAD_ORDER,
    EMPTY_SLICE,
    UNKNOWN_BLOCK,
    VerbatimSliceError,
    slice_verbatim,
)


def make_block(block_id, block_type="text", reading_order=0, text=None, table_html=None):
    return Block(
        id=block_id,
        type=block_type,
        bbox=[0.0, 0.0, 1.0, 1.0],
        reading_order=reading_order,
        text=text,
        table_html=table_html,
    )


def make_result(pages):
    return ParseResult(pages=pages)


def test_slice_mixed_blocks_follows_document_order():
    page = Page(
        page_no=1,
        width=100,
        height=100,
        blocks=[
            make_block("b1", "paragraph_title", 1, text="标题甲"),
            make_block("b2", "text", 2, text="第一段"),
            make_block("b3", "image", 3),
            make_block("b4", "equation", 4),
            make_block("b5", "text", 5, text="第二段"),
        ],
    )
    result = make_result([page])

    assert slice_verbatim(result, "b1", "b5") == "标题甲\n第一段\n\n\n第二段"
    assert slice_verbatim(result, "b2", "b2") == "第一段"
    assert slice_verbatim(result, "b3", "b5") == "\n\n第二段"


def test_slice_keeps_text_verbatim_without_cleaning():
    page = Page(
        page_no=1,
        width=100,
        height=100,
        blocks=[
            make_block("a", "text", 1, text="  保持  原样\n换行  保留  "),
            make_block("b", "text", 2, text="尾块"),
        ],
    )
    assert slice_verbatim(make_result([page]), "a", "a") == "  保持  原样\n换行  保留  "


def test_slice_cross_page_joins_with_single_newline():
    page1 = Page(
        page_no=1,
        width=100,
        height=100,
        blocks=[
            make_block("p1-a", "text", 1, text="第1页头部"),
            make_block("p1-b", "text", 2, text="第1页尾部"),
        ],
    )
    page2 = Page(
        page_no=2,
        width=100,
        height=100,
        blocks=[
            make_block("p2-a", "text", 1, text="第2页头部"),
            make_block("p2-b", "text", 2, text="第2页尾部"),
        ],
    )
    result = make_result([page2, page1])

    assert slice_verbatim(result, "p1-b", "p2-a") == "第1页尾部\n第2页头部"
    assert slice_verbatim(result, "p1-a", "p2-b") == (
        "第1页头部\n第1页尾部\n第2页头部\n第2页尾部"
    )


def test_header_footer_blocks_skipped_by_default():
    page1 = Page(
        page_no=1,
        width=100,
        height=100,
        blocks=[
            make_block("h1", "header", 1, text="机密"),
            make_block("p1-b", "text", 2, text="第1页正文"),
            make_block("f1", "footer", 3, text="第 1 页 共 89 页"),
        ],
    )
    page2 = Page(
        page_no=2,
        width=100,
        height=100,
        blocks=[
            make_block("h2", "header", 1, text="机密"),
            make_block("p2-b", "text", 2, text="第2页正文"),
        ],
    )
    result = make_result([page1, page2])

    assert slice_verbatim(result, "p1-b", "p2-b") == "第1页正文\n第2页正文"
    assert slice_verbatim(result, "h1", "p1-b") == "第1页正文"
    assert slice_verbatim(result, "p1-b", "h2") == "第1页正文"
    assert slice_verbatim(result, "h1", "f1") == "第1页正文"


def test_header_footer_included_when_opted_in():
    page = Page(
        page_no=1,
        width=100,
        height=100,
        blocks=[
            make_block("h1", "header", 1, text="机密"),
            make_block("b1", "text", 2, text="正文"),
            make_block("h2", "header", 3),
            make_block("f1", "footer", 4, text="第 1 页 共 89 页"),
        ],
    )
    result = make_result([page])
    assert (
        slice_verbatim(result, "h1", "f1", include_headers=True)
        == "机密\n正文\n\n第 1 页 共 89 页"
    )


def test_slice_of_only_header_footer_raises_empty_slice():
    page = Page(
        page_no=1,
        width=100,
        height=100,
        blocks=[
            make_block("h1", "header", 1, text="机密"),
            make_block("f1", "footer", 2, text="第 1 页 共 89 页"),
        ],
    )
    with pytest.raises(VerbatimSliceError) as exc_info:
        slice_verbatim(make_result([page]), "h1", "f1")
    assert exc_info.value.reason == EMPTY_SLICE


def test_table_block_html_projection_with_entities():
    table_html = (
        "<table><thead><tr><th>项目</th><th>规格</th></tr></thead>"
        "<tbody><tr><td>A&nbsp;&amp;&nbsp;B</td><td>x &lt; 1 &gt; 0</td></tr></tbody></table>"
    )
    page = Page(
        page_no=1,
        width=100,
        height=100,
        blocks=[
            make_block("t1", "table", 1, text="", table_html=table_html),
            make_block("t2", "text", 2, text="表后正文"),
        ],
    )
    result = make_result([page])

    assert slice_verbatim(result, "t1", "t1") == "项目\t规格\nA & B\tx < 1 > 0"
    assert slice_verbatim(result, "t1", "t2") == "项目\t规格\nA & B\tx < 1 > 0\n表后正文"


def test_table_projection_keeps_numbered_list_one_row_per_line():
    table_html = (
        "<table>"
        "<tr><td>1. 第一项</td></tr>"
        "<tr><td>2. 第二项</td></tr>"
        "<tr><td>3. 第三项</td></tr>"
        "</table>"
    )
    page = Page(
        page_no=1,
        width=100,
        height=100,
        blocks=[make_block("t", "table", 1, text="", table_html=table_html)],
    )
    assert (
        slice_verbatim(make_result([page]), "t", "t")
        == "1. 第一项\n2. 第二项\n3. 第三项"
    )


def test_table_projection_ignores_pretty_printed_source_whitespace():
    table_html = (
        "<table>\n"
        "  <thead>\n"
        "    <tr>\n"
        "      <th>列A</th>\n"
        "      <th>列B</th>\n"
        "    </tr>\n"
        "  </thead>\n"
        "  <tbody>\n"
        "    <tr>\n"
        "      <td>甲</td>\n"
        "      <td>乙</td>\n"
        "    </tr>\n"
        "  </tbody>\n"
        "</table>"
    )
    page = Page(
        page_no=1,
        width=100,
        height=100,
        blocks=[make_block("t", "table", 1, text="", table_html=table_html)],
    )
    assert slice_verbatim(make_result([page]), "t", "t") == "列A\t列B\n甲\t乙"


def test_table_projection_decodes_html_entities_once():
    # MinerU 的表格 HTML 是转义过的（VLM 表格里撇号写成 &#x27;）：按 HTML 规则
    # 全部解码，且只解一次，"&amp;lt;" 得到 "&lt;" 而不是 "<"。
    page = Page(
        page_no=1,
        width=100,
        height=100,
        blocks=[
            make_block(
                "t",
                "table",
                1,
                text="",
                table_html=(
                    "<table><tr><td>a&amp;lt;b &quot;c&quot;</td>"
                    "<td>Homeowner&#x27;s &#39;d&#39;</td></tr></table>"
                ),
            ),
        ],
    )
    assert slice_verbatim(make_result([page]), "t", "t") == "a&lt;b \"c\"\tHomeowner's 'd'"


def test_table_block_combines_caption_text_and_body_projection():
    # MinerU 把表格标题/脚注写进 text、表体放在 table_html（见
    # mineru_task_normalizer._content）：输出 = 标题行 + 换行 + 表体投影，
    # 不能只取 text（否则带标题的表格切出来只剩标题，表体丢失）。
    table_html = "<table><tr><td>单元格甲</td><td>单元格乙</td></tr></table>"
    page = Page(
        page_no=1,
        width=100,
        height=100,
        blocks=[
            make_block("b", "table", 1, text="表1 费用明细", table_html=table_html),
            make_block("c", "table", 2, text="表2 仅标题", table_html=""),
            make_block("d", "table", 3, text="", table_html=table_html),
        ],
    )
    result = make_result([page])

    assert slice_verbatim(result, "b", "b") == "表1 费用明细\n单元格甲\t单元格乙"
    assert slice_verbatim(result, "c", "c") == "表2 仅标题"
    assert slice_verbatim(result, "d", "d") == "单元格甲\t单元格乙"


def test_start_equals_end_single_block():
    page = Page(
        page_no=1,
        width=100,
        height=100,
        blocks=[
            make_block("b1", "text", 1, text="唯一"),
            make_block("b2", "image", 2),
        ],
    )
    assert slice_verbatim(make_result([page]), "b1", "b1") == "唯一"


def test_unknown_block_id_raises():
    page = Page(
        page_no=1,
        width=100,
        height=100,
        blocks=[make_block("b1", "text", 1, text="内容")],
    )
    result = make_result([page])

    with pytest.raises(VerbatimSliceError) as exc_info:
        slice_verbatim(result, "b1", "nope")
    assert exc_info.value.reason == UNKNOWN_BLOCK

    with pytest.raises(VerbatimSliceError) as exc_info:
        slice_verbatim(result, "nope", "b1")
    assert exc_info.value.reason == UNKNOWN_BLOCK

    with pytest.raises(VerbatimSliceError) as exc_info:
        slice_verbatim(ParseResult(pages=[]), "x", "y")
    assert exc_info.value.reason == UNKNOWN_BLOCK


def test_bad_order_raises():
    page = Page(
        page_no=1,
        width=100,
        height=100,
        blocks=[
            make_block("b1", "text", 1, text="前"),
            make_block("b2", "text", 2, text="后"),
        ],
    )
    result = make_result([page])
    with pytest.raises(VerbatimSliceError) as exc_info:
        slice_verbatim(result, "b2", "b1")
    assert exc_info.value.reason == BAD_ORDER

    page_a = Page(page_no=1, width=100, height=100, blocks=[make_block("p1", "text", 1, text="A")])
    page_b = Page(page_no=2, width=100, height=100, blocks=[make_block("p2", "text", 1, text="B")])
    with pytest.raises(VerbatimSliceError) as exc_info:
        slice_verbatim(make_result([page_a, page_b]), "p2", "p1")
    assert exc_info.value.reason == BAD_ORDER


def test_empty_slice_raises_for_blocks_without_text():
    page = Page(
        page_no=1,
        width=100,
        height=100,
        blocks=[
            make_block("f1", "image", 1),
            make_block("f2", "equation", 2),
            make_block("f3", "table", 3, text="", table_html="   "),
        ],
    )
    with pytest.raises(VerbatimSliceError) as exc_info:
        slice_verbatim(make_result([page]), "f1", "f3")
    assert exc_info.value.reason == EMPTY_SLICE


def test_reading_order_drives_order_even_when_list_shuffled():
    page = Page(
        page_no=1,
        width=100,
        height=100,
        blocks=[
            make_block("c", "text", 3, text="丙"),
            make_block("a", "text", 1, text="甲"),
            make_block("b", "text", 2, text="乙"),
        ],
    )
    result = make_result([page])

    assert slice_verbatim(result, "a", "c") == "甲\n乙\n丙"
    with pytest.raises(VerbatimSliceError) as exc_info:
        slice_verbatim(result, "c", "b")
    assert exc_info.value.reason == BAD_ORDER
