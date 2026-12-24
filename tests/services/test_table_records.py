"""Deterministic table → records: spans, headers, cross-page continuation."""

import pytest

from services.table_records import (
    TableParseError,
    chain_records,
    column_names,
    continuation_chains,
    header_depth,
    parse_table_grid,
    table_records,
)
from services.verbatim_slicer import project_table_html


def test_rowspan_and_colspan_expand_to_rectangular_grid():
    html = (
        "<table><tr><td rowspan=2>组别</td><td colspan=2>剂量</td></tr>"
        "<tr><td>第1天</td><td>第8天</td></tr>"
        "<tr><td>A组</td><td>10 mg</td><td>20 mg</td></tr>"
        "<tr><td>B组</td><td>15 mg</td><td>30 mg</td></tr></table>"
    )
    grid = parse_table_grid(html)
    assert grid.rows == [
        ["组别", "剂量", "剂量"],
        ["组别", "第1天", "第8天"],
        ["A组", "10 mg", "20 mg"],
        ["B组", "15 mg", "30 mg"],
    ]
    assert header_depth(grid) == 2
    assert column_names(grid) == ["组别", "剂量 / 第1天", "剂量 / 第8天"]
    assert table_records(grid) == [
        {"组别": "A组", "剂量 / 第1天": "10 mg", "剂量 / 第8天": "20 mg"},
        {"组别": "B组", "剂量 / 第1天": "15 mg", "剂量 / 第8天": "30 mg"},
    ]


def test_merged_cell_no_longer_shifts_columns():
    """回归：现有投影忽略 rowspan，第二行少一格，后面的值整体左移。"""
    html = ("<table><tr><td>中心</td><td>城市</td><td>例数</td></tr>"
            "<tr><td rowspan=2>北京协和医院</td><td>北京</td><td>12</td></tr>"
            "<tr><td>北京</td><td>8</td></tr></table>")
    assert project_table_html(html).splitlines()[2] == "北京\t8"          # ragged in today's projection
    records = table_records(parse_table_grid(html))
    assert records[1] == {"中心": "北京协和医院", "城市": "北京", "例数": "8"}


def test_provider_marked_header_wins():
    html = "<table><thead><tr><th>名称</th><th>规格</th></tr></thead><tbody><tr><td>注射液</td><td>20 mg/mL</td></tr></tbody></table>"
    grid = parse_table_grid(html)
    assert grid.marked_header and header_depth(grid) == 1
    assert table_records(grid) == [{"名称": "注射液", "规格": "20 mg/mL"}]


def test_numeric_first_row_is_not_a_header():
    grid = parse_table_grid("<table><tr><td>1</td><td>2.5</td></tr><tr><td>2</td><td>3.0</td></tr></table>")
    assert header_depth(grid) == 0
    assert column_names(grid) == ["column_1", "column_2"]
    assert len(table_records(grid)) == 2


def test_cell_markup_and_entities():
    grid = parse_table_grid("<table><tr><td>面积</td></tr><tr><td>1.5 m<sup>2</sup>&nbsp;以上<br/>注</td></tr></table>")
    assert grid.rows[1][0] == "1.5 m^{2} 以上\n注"


def test_duplicate_headers_stay_addressable():
    grid = parse_table_grid("<table><tr><td>值</td><td>值</td></tr><tr><td>1</td><td>2</td></tr></table>")
    assert column_names(grid) == ["值", "值 (2)"]


def test_huge_table_refused():
    row = "<tr>" + "<td>x</td>" * 1000 + "</tr>"
    with pytest.raises(TableParseError):
        parse_table_grid("<table>" + row * 300 + "</table>")


def _page(no, blocks):
    return {"page_no": no, "blocks": blocks}


def _table(block_id, html, order=1):
    return {"id": block_id, "type": "table", "table_html": html, "reading_order": order}


HEADER = "<tr><td>药品</td><td>规格</td></tr>"


def test_table_continuing_across_page_break_is_one_list():
    pages = [
        _page(3, [{"id": "p3-b1", "type": "text", "text": "表 2 试验用药", "reading_order": 1},
                  _table("p3-b2", f"<table>{HEADER}<tr><td>A</td><td>10 mg</td></tr></table>", 2),
                  {"id": "p3-b3", "type": "footer", "text": "第 3 页", "reading_order": 3}]),
        _page(4, [{"id": "p4-b1", "type": "header", "text": "方案", "reading_order": 1},
                  _table("p4-b2", f"<table>{HEADER}<tr><td>B</td><td>20 mg</td></tr></table>", 2)]),
        _page(5, [_table("p5-b1", "<table><tr><td>C</td><td>30 mg</td></tr></table>")]),
    ]
    assert continuation_chains(pages) == [["p3-b2", "p4-b2", "p5-b1"]]
    assert chain_records(pages, ["p3-b2", "p4-b2", "p5-b1"]) == [
        {"药品": "A", "规格": "10 mg"}, {"药品": "B", "规格": "20 mg"}, {"药品": "C", "规格": "30 mg"},
    ]


def test_new_table_after_text_is_not_a_continuation():
    pages = [
        _page(3, [_table("p3-b1", f"<table>{HEADER}<tr><td>A</td><td>10 mg</td></tr></table>")]),
        _page(4, [{"id": "p4-b1", "type": "text", "text": "表 3 访视", "reading_order": 1},
                  _table("p4-b2", f"<table>{HEADER}<tr><td>B</td><td>20 mg</td></tr></table>", 2)]),
    ]
    assert continuation_chains(pages) == [["p3-b1"], ["p4-b2"]]


def test_different_shape_or_new_header_breaks_chain():
    pages = [
        _page(1, [_table("p1-b1", f"<table>{HEADER}<tr><td>A</td><td>10 mg</td></tr></table>")]),
        _page(2, [_table("p2-b1", "<table><tr><td>访视</td><td>时间</td><td>窗口</td></tr><tr><td>V1</td><td>D1</td><td>±1</td></tr></table>")]),
        _page(3, [_table("p3-b1", "<table><tr><td>中心</td><td>城市</td></tr><tr><td>协和</td><td>北京</td></tr></table>")]),
    ]
    assert continuation_chains(pages) == [["p1-b1"], ["p2-b1"], ["p3-b1"]]

