"""批注版导出：PDF 高亮落在正确的字上（四种旋转、裁剪框），Word 批注挂在引文上且原文不变。"""

import io

import pypdfium2
import pytest
from docx import Document
from PIL import ImageChops
from pypdf import PdfReader, PdfWriter
from pypdf.annotations import Text
from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, FloatObject, NameObject

from services.review_annotation import AnnotationError, annotate

DOC = "doc-1"
OTHER = "doc-2"


def _result(*checks, names=None):
    return {
        "documents": names or [{"document_id": DOC, "name": "订单.pdf", "label": "订单"},
                               {"document_id": OTHER, "name": "发票.pdf", "label": "发票"}],
        "checks": list(checks),
    }


def _check(name="金额一致", status="fail", issues=None, evidence=None, severity="high", conclusion="金额对不上"):
    return {"name": name, "severity": severity, "status": status, "conclusion": conclusion,
            "evidence": evidence or [], "issues": issues or []}


def _issue(*evidence, description="金额超出订单", suggestion="改为 100 元"):
    return {"description": description, "suggestion": suggestion, "evidence": list(evidence)}


def _cite(quote="TARGET", page=1, box=None, document_id=DOC):
    return {"document_id": document_id, "page": page, "quote": quote, "box": box}


# ---- PDF ----


def _pdf(path, *texts, rotate=0, crop=None, extra=None):
    """每个 (x, y, 文字) 画在 600x800 的页面上。"""
    writer = PdfWriter()
    page = writer.add_blank_page(width=600, height=800)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica")})
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})})
    stream = DecodedStreamObject()
    stream.set_data("".join(f"BT /F1 36 Tf {x} {y} Td ({text}) Tj ET\n" for x, y, text in texts).encode())
    page[NameObject("/Contents")] = writer._add_object(stream)
    if crop:
        page[NameObject("/CropBox")] = ArrayObject(FloatObject(value) for value in crop)
    if rotate:
        page.rotate(rotate)
    if extra:
        writer.add_annotation(0, extra)
    with open(path, "wb") as out:
        writer.write(out)
    return str(path)


def _render(path_or_bytes):
    document = pypdfium2.PdfDocument(path_or_bytes)
    try:
        return document[0].render(scale=1).to_pil().convert("RGB")
    finally:
        document.close()


def _ink(image):
    """页面上深色像素的外框（比例）：依据框的来源，不经过任何坐标换算。"""
    left, top, right, bottom = image.convert("L").point(lambda value: 255 if value < 128 else 0).getbbox()
    return [left / image.width, top / image.height, right / image.width, bottom / image.height]


@pytest.mark.parametrize("crop", [None, (50, 100, 550, 700)])
@pytest.mark.parametrize("rotate", [0, 90, 180, 270])
def test_highlight_covers_the_cited_words(tmp_path, rotate, crop):
    target, other = (100, 600, "TARGET"), (300, 200, "OTHER")
    box = _ink(_render(_pdf(tmp_path / "target.pdf", target, rotate=rotate, crop=crop)))
    neighbour = _ink(_render(_pdf(tmp_path / "other.pdf", other, rotate=rotate, crop=crop)))
    original = _pdf(tmp_path / "both.pdf", target, other, rotate=rotate, crop=crop)

    output = annotate(original, ".pdf", decisions={}, document_id=DOC,
                      result=_result(_check(issues=[_issue(_cite(box=box))])))

    before, after = _render(original), _render(output)
    left, top, right, bottom = ImageChops.difference(before, after).getbbox()
    width, height = after.size
    marked = [left / width, top / height, right / width, bottom / height]
    # 高亮盖住要标的字（给抗锯齿和高亮圆角留 0.02），碰不到另一个词
    assert marked == pytest.approx(box, abs=0.02)
    assert (marked[2] < neighbour[0] or marked[0] > neighbour[2]
            or marked[3] < neighbour[1] or marked[1] > neighbour[3])
    # 字还看得见（正片叠底），框内底色变黄
    inside = after.crop((left, top, right, bottom))
    colors = [color for _, color in inside.getcolors(100_000)]
    assert any(r > 230 and g > 200 and b < 180 for r, g, b in colors)
    assert any(r < 100 and g < 100 and b < 100 for r, g, b in colors)


def test_pdf_annotations_carry_the_comment_and_keep_existing_ones(tmp_path):
    existing = Text(rect=(10, 10, 30, 30), text="原有批注")
    original = _pdf(tmp_path / "a.pdf", (100, 600, "TARGET"), extra=existing)
    place = _cite(box=[0.1, 0.1, 0.3, 0.2])
    result = _result(
        _check(issues=[_issue(place, dict(place, quote="同一块"), _cite(document_id=OTHER))]),
        _check("签字", status="not_found", severity="low", issues=[_issue(description="没有签字", suggestion=None)]),
        _check("日期", status="pass", evidence=[place]),
        _check("盖章", status="undetermined", conclusion="看不清", evidence=[_cite(box=None, page=1)]),
    )
    output = annotate(original, ".pdf", result=result, decisions={"0": {"status": "fail", "note": "找对方确认"}},
                      document_id=DOC)

    annotations = [item.get_object() for item in PdfReader(io.BytesIO(output)).pages[0]["/Annots"]]
    assert [item["/Subtype"] for item in annotations] == ["/Text", "/Highlight", "/Text"]
    assert annotations[0]["/Contents"] == "原有批注"
    highlight, note = annotations[1], annotations[2]
    assert highlight["/T"] == note["/T"] == "NeoFlow 审核"
    assert highlight["/Contents"] == (
        "不符合｜金额一致（严重程度高）\n金额超出订单\n建议：改为 100 元\n备注：找对方确认\n另见：发票 第 1 页")
    assert note["/Contents"] == (
        "没提到｜签字（严重程度低）\n没有签字\n\n"
        "无法判断｜盖章（严重程度高）\n看不清\n另见：订单 第 1 页")
    assert note["/Rect"][0] < 100 and note["/Rect"][3] > 700


def test_the_human_decision_decides_what_is_annotated(tmp_path):
    original = _pdf(tmp_path / "a.pdf", (100, 600, "TARGET"))
    place = _cite(box=[0.1, 0.1, 0.3, 0.2])
    result = _result(_check(issues=[_issue(place)]),
                     _check("付款期限", status="pass", conclusion="30 天内付款", evidence=[place]))
    output = annotate(original, ".pdf", result=result, document_id=DOC,
                      decisions={"0": {"status": "pass", "note": None}, "1": {"status": "fail", "note": "应为 15 天"}})

    [mark] = [item.get_object() for item in PdfReader(io.BytesIO(output)).pages[0]["/Annots"]]
    assert mark["/Contents"] == "不符合｜付款期限（严重程度高）\n程序原结论为符合：30 天内付款\n备注：应为 15 天"


@pytest.mark.parametrize("content", ["encrypted", "damaged"])
def test_unreadable_pdfs_are_refused_in_plain_words(tmp_path, content):
    path = tmp_path / "a.pdf"
    if content == "damaged":
        path.write_bytes(b"not a pdf at all")
    else:
        writer = PdfWriter()
        writer.add_blank_page(width=600, height=800)
        writer.encrypt("secret", algorithm="RC4-128")
        with open(path, "wb") as out:
            writer.write(out)
    with pytest.raises(AnnotationError, match="重新"):
        annotate(str(path), ".pdf", result=_result(_check(issues=[_issue()])), decisions={}, document_id=DOC)


# ---- Word ----


def _docx(path):
    document = Document()
    document.add_heading("采购订单", level=1)
    paragraph = document.add_paragraph("付款期限：")
    paragraph.add_run("货到后 30 ").bold = True
    paragraph.add_run("天内支付。")
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "合计金额"
    table.cell(0, 1).text = "100 元"
    nested = table.cell(0, 1).add_table(rows=1, cols=1)
    nested.cell(0, 0).text = "违约金为合同总额的 5%"
    document.save(path)
    return str(path)


def _formatting(document):
    return [(paragraph.text, [(run.text, run.bold, run.italic, run.style.name) for run in paragraph.runs if run.text])
            for paragraph in _paragraphs(document)]


def _paragraphs(document):
    from docx.oxml.ns import qn
    from docx.text.paragraph import Paragraph

    return [Paragraph(element, document._body) for element in document.element.body.iter(qn("w:p"))]


def _anchored(document):
    """{批注文字: 批注范围里的原文}。"""
    from docx.oxml.ns import qn

    open_ranges, texts = {}, {}
    for element in document.element.body.iter():
        if element.tag == qn("w:commentRangeStart"):
            open_ranges[element.get(qn("w:id"))] = texts[element.get(qn("w:id"))] = []
        elif element.tag == qn("w:commentRangeEnd"):
            del open_ranges[element.get(qn("w:id"))]
        elif element.tag == qn("w:t"):
            for parts in open_ranges.values():
                parts.append(element.text or "")
    return {comment.text: "".join(texts[str(comment.comment_id)]) for comment in document.comments}


def test_word_comments_sit_on_the_quoted_words(tmp_path):
    original = _docx(tmp_path / "a.docx")
    result = _result(
        _check("付款期限", issues=[_issue(_cite("货到后30天内"), _cite(document_id=OTHER), suggestion=None)]),
        _check("合计", issues=[_issue(_cite("合计金额 | 100 元"), description="合计不对", suggestion=None)]),
        _check("违约金", issues=[_issue(_cite("总额的 5 %"), description="违约金偏高", suggestion=None)]),
        _check("签字", status="not_found", issues=[_issue(description="没有签字", suggestion=None)]),
        _check("盖章", issues=[_issue(_cite("原文里没有这句"), description="没盖章", suggestion=None)]),
    )
    output = annotate(original, ".docx", result=result, decisions={}, document_id=DOC)

    annotated = Document(io.BytesIO(output))
    assert _formatting(annotated) == _formatting(Document(original))
    assert {comment.author for comment in annotated.comments} == {"NeoFlow 审核"}
    anchored = _anchored(annotated)
    head = "（严重程度高）\n"
    assert anchored[f"不符合｜付款期限{head}金额超出订单\n另见：发票 第 1 页"] == "货到后 30 天内支付。"
    # 跨单元格的引文和嵌套表格里的引文
    assert anchored[f"不符合｜合计{head}合计不对"] == "合计金额100 元"
    assert anchored[f"不符合｜违约金{head}违约金偏高"] == "违约金为合同总额的 5%"
    rest = f"没提到｜签字{head}没有签字\n\n不符合｜盖章{head}没盖章\n另见：订单 第 1 页"
    assert anchored[rest] == "采购订单"


def test_control_characters_in_names_do_not_break_the_export(tmp_path):
    document = Document()
    document.add_paragraph("总价 100 元")
    document.save(tmp_path / "c.docx")
    result = _result(_check(issues=[_issue(_cite("总价 100 元"), _cite("总价 90 元", document_id="other"))]),
                     names=[{"document_id": DOC, "name": "合同.docx", "label": None},
                            {"document_id": "other", "name": "发票.pdf", "label": "发\x01票"}])
    [comment] = Document(io.BytesIO(annotate(str(tmp_path / "c.docx"), ".docx", decisions={}, document_id=DOC, result=result))).comments
    assert "另见：发票 第 1 页" in comment.text


def test_the_pdf_original_is_kept_byte_for_byte(tmp_path):
    original = _pdf(tmp_path / "a.pdf", (100, 600, "TARGET"))
    output = annotate(original, ".pdf", decisions={}, document_id=DOC,
                      result=_result(_check(issues=[_issue(_cite(box=[0.1, 0.1, 0.5, 0.2]))]), _check(status="not_found")))
    with open(original, "rb") as source:
        assert output.startswith(source.read())
    assert len(PdfReader(io.BytesIO(output)).pages[0]["/Annots"]) == 2


def test_a_repeated_quote_in_word_says_which_place_is_marked(tmp_path):
    document = Document()
    for text in ("甲方在 30 日内付款。", "乙方在 30 日内交货。"):
        document.add_paragraph(text)
    document.save(tmp_path / "b.docx")
    output = annotate(str(tmp_path / "b.docx"), ".docx", decisions={}, document_id=DOC, result=_result(
        _check(issues=[_issue(_cite("30 日内"))]), _check(name="交货", issues=[_issue(_cite("乙方在 30 日内交货"))])))
    first, second = [comment.text for comment in Document(io.BytesIO(output)).comments]
    assert "标的是第一处" in first and "标的是第一处" not in second


def test_word_comments_leave_existing_comments(tmp_path):
    document = Document()
    run = document.add_paragraph("正文").runs[0]
    document.add_comment(run, text="原有批注", author="李四")
    document.save(tmp_path / "a.docx")
    output = annotate(str(tmp_path / "a.docx"), ".docx", decisions={}, document_id=DOC,
                      result=_result(_check(status="not_found", issues=[_issue(description="缺少内容")])))
    assert [comment.author for comment in Document(io.BytesIO(output)).comments] == ["李四", "NeoFlow 审核"]


@pytest.mark.parametrize("content", [b"\xd0\xcf\x11\xe0 encrypted office file", b"PK\x03\x04 broken zip"])
def test_unreadable_word_files_are_refused_in_plain_words(tmp_path, content):
    path = tmp_path / "a.docx"
    path.write_bytes(content)
    with pytest.raises(AnnotationError, match="重新"):
        annotate(str(path), ".docx", result=_result(_check(status="not_found")), decisions={}, document_id=DOC)
