import pytest

from services.extract_service import render_document_source, render_page_source
from services.parse_result import Block, Page, ParseResult
from services.verbatim_slicer import project_table_html, slice_verbatim


@pytest.mark.parametrize("formula", [
    r"$\frac{a}{b}$", r"$\vec{x}$", r"$\dot{x}$", r"$\textcolor{red}{x}$",
    "$10^{n+1}$", "$x_{i+1}$", "$x^{ab}$", "$x^{{n+1}}$",
])
def test_source_rendering_preserves_formula_relations(formula):
    page = {"page_no": 1, "blocks": [{"id": "p1-b1", "type": "text", "text": formula}]}
    assert formula in render_page_source(page)


def test_source_rendering_keeps_simple_unit_and_threshold_conversion():
    page = {"page_no": 1, "blocks": [{
        "id": "p1-b1", "type": "text",
        "text": r"Dose $75mg/m^{2}$; ANC $\geq 1000/\mu L$",
    }]}
    source = render_page_source(page)
    assert "75mg/m^2" in source
    assert "≥1000/μL" in source


def test_table_scripts_preserve_numeric_and_chemical_relations():
    html = "<table><tr><td>1×10<sup>9</sup>/L</td><td>H<sub>2</sub>O</td></tr></table>"
    expected = "1×10^{9}/L\tH_{2}O"
    assert project_table_html(html) == expected
    page = {"page_no": 1, "blocks": [{"id": "p1-b1", "type": "table", "table_html": html}]}
    assert expected in render_page_source(page)


def test_table_script_grouping_and_inner_formatting_are_preserved():
    html = "<table><tr><td>x<SUP class='power'><b>n+1</b></SUP></td><td>y<sub>i+1</sub></td></tr></table>"
    assert project_table_html(html) == "x^{ n+1 }\ty_{i+1}"


def test_plain_table_body_keeps_lines_columns_and_comparisons_in_both_entrypoints():
    body = (
        "买方             卖方\n"
        "甲方             乙方\n"
        "交付条件:\n"
        "  1) a < 5\n"
        "  2) b > 2，检测值 <LOD>\n"
        "签收\t48 小时"
    )
    block = {"id": "p1-b1", "type": "table", "reading_order": 1, "table_html": body}
    source = render_document_source([{"page_no": 1, "blocks": [block]}])
    parsed = ParseResult(pages=[Page(1, 100, 100, blocks=[
        Block("p1-b1", "table", [0, 0, 1, 1], 1, table_html=body),
    ])])

    assert project_table_html(body).encode() == body.encode()
    assert source.split("[p1-b1] ", 1)[1] == body
    assert slice_verbatim(parsed, "p1-b1", "p1-b1") == body


@pytest.mark.parametrize("body", [
    "  A    B\r\n  1\t  2  \r\n",
    "x < 5\n y > 2\n concentration <LOD>",
    "a<b and c>d",
    "plain &lt;marker&gt; &amp; entities\nremain literal",
    "\t  \n",
])
def test_plain_table_projection_preserves_original_bytes(body):
    assert project_table_html(body).encode() == body.encode()


@pytest.mark.parametrize("html,expected", [
    ("<tr><td>Buyer</td><td>Seller</td></tr>", "Buyer\tSeller"),
    ("A</td>B</td></tr>", "A\tB"),
    ("<table><tr><td>Partial", "Partial"),
    ("<span class='label'>Value</span>", "Value"),
    ("Value</span>", "Value"),
    ("<b>Value</b><br>next", "Value next"),
    ("<td>x<sup>2</sup></td><td>H<sub>2</sub>O</td>", "x^{2}\tH_{2}O"),
])
def test_html_table_fragments_and_inline_markup_keep_existing_projection(html, expected):
    assert project_table_html(html) == expected
