"""按页切 PDF：只带走本段的页，表单里填的值还在。"""

import io

from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, DictionaryObject, NameObject, NumberObject, StreamObject, TextStringObject

from services.segment_documents import _cut_pdf


def _pdf_with_links_and_a_form(path):
    """3 页；第 1 页有跳到第 3 页的链接，还有一个控件分在第 1、2 页的已填字段。"""
    writer = PdfWriter()
    for number in range(1, 4):
        page = writer.add_blank_page(width=300, height=300)
        content = StreamObject()
        content._data = f"BT 20 200 Td (PAGE-{number}) Tj ET".encode()
        page[NameObject("/Contents")] = writer._add_object(content)

    def annotation(subtype, **entries):
        return writer._add_object(DictionaryObject({
            NameObject("/Type"): NameObject("/Annot"),
            NameObject("/Subtype"): NameObject(subtype),
            NameObject("/Rect"): ArrayObject(NumberObject(n) for n in (10, 10, 100, 30)),
            **{NameObject(f"/{key}"): value for key, value in entries.items()},
        }))

    field = DictionaryObject({
        NameObject("/FT"): NameObject("/Tx"),
        NameObject("/T"): TextStringObject("no"),
        NameObject("/V"): TextStringObject("A-001"),
    })
    field_ref = writer._add_object(field)
    widgets = [annotation("/Widget", Parent=field_ref, P=writer.pages[n].indirect_reference) for n in (0, 1)]
    field[NameObject("/Kids")] = ArrayObject(widgets)
    link = annotation("/Link", Dest=ArrayObject([writer.pages[2].indirect_reference, NameObject("/Fit")]))
    writer.pages[0][NameObject("/Annots")] = ArrayObject([widgets[0], link])
    writer.pages[1][NameObject("/Annots")] = ArrayObject([widgets[1]])
    writer._root_object[NameObject("/AcroForm")] = DictionaryObject({NameObject("/Fields"): ArrayObject([field_ref])})
    writer.add_outline_item("第三章", 2)
    writer.write(str(path))


def test_a_segment_carries_only_its_own_pages(tmp_path):
    source = tmp_path / "a.pdf"
    _pdf_with_links_and_a_form(source)

    first, rest = _cut_pdf(str(source), [(1, 1), (2, 3)])

    assert b"PAGE-1" in first and b"PAGE-2" not in first and b"PAGE-3" not in first
    assert b"PAGE-1" not in rest and b"PAGE-2" in rest and b"PAGE-3" in rest
    assert [len(PdfReader(io.BytesIO(part)).pages) for part in (first, rest)] == [1, 2]


def test_filled_form_values_survive(tmp_path):
    source = tmp_path / "a.pdf"
    _pdf_with_links_and_a_form(source)

    (first,) = _cut_pdf(str(source), [(1, 1)])

    assert PdfReader(io.BytesIO(first)).get_fields()["no"]["/V"] == "A-001"
