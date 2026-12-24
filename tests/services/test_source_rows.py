"""视觉行拼接：按块坐标把同一行的短块排成一行。"""

from services.extract_service import render_document_source, render_document_source_with_blocks
from services.source_rows import display_width, group_rows, is_short


def _block(block_id, text, bbox, *, type_="text", order=1):
    return {"id": block_id, "type": type_, "bbox": bbox, "text": text, "reading_order": order}


def _page(blocks, *, width=1000, page_no=1):
    page = {"page_no": page_no, "height": 1000, "blocks": blocks}
    if width is not None:
        page["width"] = width
    return page


def _item(block_id, body, bbox):
    return {"id": block_id, "type": "text", "body": body, "bbox": bbox}


def _start_column(line, text):
    return display_width(line[:line.index(text)])


def test_two_form_rows_align_four_columns():
    xs = (100, 300, 500, 700)
    labels = ("Item", "Qty", "Price", "Amount")
    values = ("A-1", "2", "3.50", "7.00")
    blocks = []
    for row, cells in enumerate((labels, values)):
        for column, text in enumerate(cells):
            x0 = xs[column]
            blocks.append(_block(f"p1-b{row * 4 + column + 1}", text,
                                 [x0, 100 + row * 100, x0 + 80, 120 + row * 100],
                                 order=row * 4 + column + 1))
    source = render_document_source([_page(blocks)])
    lines = source.splitlines()
    header = next(line for line in lines if "Item" in line)
    second = next(line for line in lines if "A-1" in line)
    assert header.startswith("[p1-b1]") and second.startswith("[p1-b5]")
    assert len([line for line in lines if "Item" in line or "A-1" in line]) == 2
    for label, value in zip(labels, values):
        assert _start_column(header, label) == _start_column(second, value)


def test_chinese_cells_align_by_display_width():
    blocks = [
        _block("p1-b1", "名称", [0, 100, 100, 120], order=1),
        _block("p1-b2", "金额", [100, 100, 200, 120], order=2),
        _block("p1-b3", "甲", [0, 200, 100, 220], order=3),
        _block("p1-b4", "三元", [100, 200, 200, 220], order=4),
    ]
    source = render_document_source([_page(blocks)])
    lines = source.splitlines()
    header = next(line for line in lines if "名称" in line)
    second = next(line for line in lines if "甲" in line)
    assert display_width("名称") == 4
    assert _start_column(header, "金额") == _start_column(second, "三元") == 21


def test_two_column_body_text_is_not_joined_into_one_row():
    left = "左栏正文" * 20
    right = "右栏正文" * 20
    blocks = [
        _block("p1-b1", left, [50, 100, 450, 900], order=1),
        _block("p1-b2", right, [550, 100, 950, 900], order=2),
    ]
    source = render_document_source([_page(blocks)])
    lines = source.splitlines()
    assert [line for line in lines if line.startswith("[p1-b1]")] == [f"[p1-b1] {left}"]
    assert [line for line in lines if line.startswith("[p1-b2]")] == [f"[p1-b2] {right}"]


def test_stacked_blocks_in_different_rows_are_not_merged():
    items = [
        _item("p1-b1", "上", [100, 100, 200, 120]),
        _item("p1-b2", "下", [100, 140, 200, 160]),
    ]
    rows = group_rows(items, 1000)
    assert [len(row["blocks"]) for row in rows] == [1, 1]
    assert [row["row"] for row in rows] == [None, None]


def test_horizontally_overlapping_blocks_are_not_merged():
    items = [
        _item("p1-b1", "左", [100, 100, 300, 130]),
        _item("p1-b2", "右", [250, 100, 500, 130]),
    ]
    rows = group_rows(items, 1000)
    assert [len(row["blocks"]) for row in rows] == [1, 1]


def test_a_header_like_cell_stays_in_its_row_while_a_real_header_is_deduped():
    pages = [
        _page([
            _block("p1-b1", "示例公司", [100, 20, 300, 40], type_="header", order=1),
            _block("p1-b2", "数量", [100, 100, 180, 120], type_="header", order=2),
            _block("p1-b3", "5", [200, 100, 260, 120], order=3),
        ], page_no=1),
        _page([
            _block("p2-b1", "示例公司", [100, 20, 300, 40], type_="header", order=1),
            _block("p2-b2", "正文", [100, 200, 300, 220], order=2),
        ], page_no=2),
    ]
    source = render_document_source(pages)
    header_line = next(line for line in source.splitlines() if "数量" in line)
    assert header_line.startswith("[p1-b2]")
    assert "5" in header_line
    assert source.count("示例公司") == 1
    assert "[p1-b1|页眉] 示例公司" in source
    assert "数量" not in source.split("## 页眉与页脚")[1]
    _, visible = render_document_source_with_blocks(pages)
    assert visible["p1-b2"]["type"] == "header" and visible["p1-b2"]["body"] == "数量"
    assert visible["p1-b2"]["row"] == "p1-b2"
    assert visible["p1-b3"]["row"] == "p1-b2" and visible["p1-b3"]["body"] == "5"
    assert "row" not in visible["p2-b2"]
    assert "p2-b1" not in visible


def test_page_without_multi_block_rows_is_rendered_exactly_as_before():
    source = render_document_source([_page([
        _block("p1-b1", "标题", [100, 100, 300, 120], order=1),
        _block("p1-b2", "正文", [100, 200, 300, 220], order=2),
    ])])
    assert source == (
        "原文说明：以下按块编排，[页 N] 标记物理页，[pN-bM] 为块编号"
        "（页眉/页脚已去重集中列在文末，表格为标题+表体的行结构投影；"
        "同一行的多个块排在一行，行首为该行最左块的编号）。"
        "\n\n[页 1]\n[p1-b1] 标题\n[p1-b2] 正文"
    )


def test_blocks_without_bbox_stay_on_their_own_lines():
    blocks = [
        {"id": "p1-b1", "type": "text", "text": "甲", "reading_order": 1},
        {"id": "p1-b2", "type": "text", "text": "乙", "reading_order": 2},
    ]
    source = render_document_source([_page(blocks)])
    assert "[页 1]\n[p1-b1] 甲\n[p1-b2] 乙" in source


def test_missing_or_nonpositive_page_width_keeps_the_page_as_is():
    for width in (None, 0, -1000):
        blocks = [
            _block("p1-b1", "甲", [100, 100, 180, 120], order=1),
            _block("p1-b2", "乙", [200, 100, 280, 120], order=2),
        ]
        source = render_document_source([_page(blocks, width=width)])
        assert "[页 1]\n[p1-b1] 甲\n[p1-b2] 乙" in source
        assert is_short({"type": "text", "body": "甲", "bbox": [100, 100, 180, 120]})
