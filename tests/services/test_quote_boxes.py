"""引文框收窄：对着画出来的字核对位置，不依赖坐标换算本身。"""

import io

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from services.quote_boxes import QuoteBox, narrow_boxes

WHOLE = [0.0, 0.0, 1.0, 1.0]


def make_pdf(path, *texts, rotate=0, size=12):
    """texts 是 (x, y, 文字)，y 从页底往上，页面 600×800。"""
    writer = PdfWriter()
    page = writer.add_blank_page(600, 800)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica")})
    page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
    stream = DecodedStreamObject()
    stream.set_data("".join(f"BT /F1 {size} Tf {x} {y} Td ({text}) Tj ET\n" for x, y, text in texts).encode())
    page[NameObject("/Contents")] = writer._add_object(stream)
    if rotate:
        page.rotate(rotate)
    buffer = io.BytesIO()
    writer.write(buffer)
    path.write_bytes(buffer.getvalue())
    return str(path)


@pytest.fixture
def table(tmp_path):
    return make_pdf(tmp_path / "t.pdf", (50, 700, "Cable"), (300, 700, "1,500"), (450, 700, "86.00"),
                    (50, 660, "Bridge"), (300, 660, "600"), (450, 660, "62.00"), (50, 620, "Total 600 pieces"))


def test_a_table_row_is_marked_instead_of_the_table(table):
    [box] = narrow_boxes(table, [QuoteBox(1, WHOLE, "Bridge\t600\t62.00")])
    left, top, right, bottom = box
    assert left == pytest.approx(50 / 600, abs=0.01) and 0.75 < right < 0.85
    assert top < 1 - 660 / 800 < bottom and bottom - top < 0.03


def test_the_text_before_tells_equal_quotes_apart(table):
    unclear, second = narrow_boxes(table, [QuoteBox(1, WHOLE, "600"), QuoteBox(1, WHOLE, "600", before="Total ")])
    assert unclear == WHOLE
    assert second[1] < 1 - 620 / 800 < second[3]


def test_repeated_lines_are_not_guessed(tmp_path):
    path = make_pdf(tmp_path / "s.pdf", (50, 700, "payable by the Client is 500"), (50, 660, "payable by the Client is 500"))
    assert narrow_boxes(path, [QuoteBox(1, WHOLE, "500", before="payable by the Client is ")]) == [WHOLE]


def test_only_the_cited_block_is_searched(table):
    [box] = narrow_boxes(table, [QuoteBox(1, [0, 0.2, 1, 0.27], "600")])
    assert box[1] < 1 - 620 / 800 < box[3]


@pytest.mark.parametrize("quote", [
    QuoteBox(1, WHOLE, "not there"), QuoteBox(9, WHOLE, "Cable"), QuoteBox(1, None, "Cable"), QuoteBox(1, WHOLE, " ")])
def test_what_cannot_be_narrowed_keeps_its_box(table, quote):
    assert narrow_boxes(table, [quote]) == [quote.box]


def test_rotated_pages_and_other_files_keep_their_boxes(tmp_path):
    rotated = make_pdf(tmp_path / "r.pdf", (50, 700, "Cable"), rotate=90)
    assert narrow_boxes(rotated, [QuoteBox(1, WHOLE, "Cable")]) == [WHOLE]
    (tmp_path / "broken.pdf").write_bytes(b"not a pdf")
    assert narrow_boxes(str(tmp_path / "broken.pdf"), [QuoteBox(1, WHOLE, "Cable")]) == [WHOLE]
    assert narrow_boxes(str(tmp_path / "a.docx"), [QuoteBox(1, WHOLE, "Cable")]) == [WHOLE]
