"""把审核结果批注到原件上：PDF 画高亮，Word（.docx）加批注。原件内容不改。"""

import io
import re
import zipfile
from typing import Any, Dict, List, Optional

from services.evidence import _locate_normalize
from services.pdfium_pdf import page_box_corners, pdfium_document

AUTHOR = "NeoFlow 审核"
SUPPORTED_SUFFIXES = (".pdf", ".docx")

_ANNOTATED = {"fail": "不符合", "not_found": "没提到", "undetermined": "无法判断"}
_STATUS_WORDS = {**_ANNOTATED, "pass": "符合", "not_applicable": "不适用"}
_SEVERITY_WORDS = {"high": "高", "medium": "中", "low": "低"}
# XML 不接受的控制字符；模型的回答里偶尔会带。
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


class AnnotationError(Exception):
    """导不出批注版；``str(exc)`` 直接给用户看。"""


def annotate(path: str, suffix: str, *, result: dict, decisions: dict, document_id: str) -> bytes:
    """返回加了批注的文件内容。``suffix`` 是 .pdf 或 .docx。"""
    comments = _comments(result, decisions)
    names = {item["document_id"]: item.get("label") or item.get("name") for item in result.get("documents") or []}
    write = _annotate_pdf if suffix == ".pdf" else _annotate_docx
    try:
        return write(path, comments, names, document_id)
    except AnnotationError:
        raise
    except Exception as exc:
        raise AnnotationError("原文件打不开，可能已损坏或加了密码。请换一份能正常打开的文件重新审核") from exc


def _comments(result: dict, decisions: dict) -> List[tuple[str, List[dict]]]:
    """要批注的内容：[(批注文字, 依据列表)]。以人工结论为准，没有才用程序结论。"""
    comments = []
    for number, check in enumerate(result.get("checks") or []):
        decision = decisions.get(str(number)) or {}
        status = decision.get("status") or check["status"]
        if status not in _ANNOTATED:
            continue
        issues = check.get("issues")
        if not issues:
            conclusion = check.get("conclusion") or ""
            if status != check["status"]:
                conclusion = f"程序原结论为{_STATUS_WORDS[check['status']]}：{conclusion}"
            issues = [{"description": conclusion, "suggestion": None, "evidence": []}]
        head = f"{_ANNOTATED[status]}｜{check['name']}（严重程度{_SEVERITY_WORDS[check['severity']]}）"
        for issue in issues:
            lines = [head, issue.get("description") or ""]
            if issue.get("suggestion"):
                lines.append(f"建议：{issue['suggestion']}")
            if decision.get("note"):
                lines.append(f"备注：{decision['note']}")
            comments.append(("\n".join(line for line in lines if line), issue.get("evidence") or check.get("evidence") or []))
    return comments


def _with_others(text: str, others: List[dict], names: Dict[str, str]) -> str:
    where = dict.fromkeys(f"{names.get(item['document_id']) or '另一份文件'} 第 {item['page']} 页" for item in others)
    return f"{text}\n另见：{'、'.join(where)}" if where else text


def _printable(text: str) -> str:
    """写进文件之前的最后一步：标签、文件名和引文里也可能带控制字符。"""
    return _CONTROL.sub("", text)


# ---- PDF ----


def _annotate_pdf(path: str, comments: list, names: dict, document_id: str) -> bytes:
    from pypdf import PdfReader, PdfWriter
    from pypdf.annotations import Highlight, Text
    from pypdf.generic import ArrayObject, FloatObject, NameObject, TextStringObject

    reader = PdfReader(path)
    if reader.is_encrypted:
        raise AnnotationError("原 PDF 加了密，不能写批注。请去掉密码后重新上传审核")
    # 增量写入：原文件的字节一个不动，批注追加在后面，原有的电子签名仍能对着原来那一版验证。
    writer = PdfWriter(reader, incremental=True)
    page_count = len(writer.pages)

    marks: list[tuple[int, list, str]] = []
    general: list[str] = []
    for text, evidence in comments:
        placed: dict = {}
        for item in evidence:
            if item["document_id"] == document_id and item.get("box") and 1 <= item["page"] <= page_count:
                placed.setdefault((item["page"], tuple(item["box"])), item)
        for (page, box), item in placed.items():
            others = [other for other in evidence
                      if (other["document_id"], other["page"], tuple(other.get("box") or ())) != (document_id, page, box)]
            marks.append((page, list(box), _with_others(text, others, names)))
        if not placed:
            general.append(_with_others(text, evidence, names))
    if general:
        # 左上角放一个便签，收没有具体位置的条目。
        marks.append((1, None, "\n\n".join(general)))

    with pdfium_document(path) as source:
        for page_no, box, text in ((page_no, box, _printable(text)) for page_no, box, text in marks):
            corners = page_box_corners(source, page_no, box or [0.02, 0.02, 0.06, 0.05])
            xs, ys = [x for x, _ in corners], [y for _, y in corners]
            rect = (min(xs), min(ys), max(xs), max(ys))
            if box:
                annotation = Highlight(
                    rect=rect, highlight_color="ffec96", printing=True,
                    title_bar=AUTHOR,
                    quad_points=ArrayObject(FloatObject(value) for corner in corners for value in corner))
                annotation[NameObject("/Contents")] = TextStringObject(text)
            else:
                annotation = Text(rect=rect, text=text, title_bar=AUTHOR)
            writer.add_annotation(page_no - 1, annotation)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


# ---- Word ----


def _annotate_docx(path: str, comments: list, names: dict, document_id: str) -> bytes:
    from docx import Document
    from docx.oxml.ns import qn
    from docx.text.run import Run

    if not zipfile.is_zipfile(path):
        raise AnnotationError("原 Word 文件加了密码或已损坏。请去掉密码后重新上传审核")
    document = Document(path)
    body = document.element.body

    # 全文拼成一串，每个字记住它在哪个 run；引文可能跨段落、跨单元格。
    paragraphs = [p for p in body.iter(qn("w:p")) if not _in_textbox(p)]  # Word 不允许批注落在文本框里
    text_parts: list[str] = []
    owners: list[Optional[Run]] = []
    for paragraph in paragraphs:
        for element in paragraph.iter(qn("w:r")):
            if _in_textbox(element):
                continue
            run = Run(element, document._body)
            text_parts.append(run.text)
            owners.extend([run] * len(run.text))
        text_parts.append("\n")
        owners.append(None)
    normalized, offsets = _locate_normalize("".join(text_parts))
    kept = [(char, offset) for char, offset in zip(normalized, offsets) if char != "|"]
    haystack = "".join(char for char, _ in kept)

    def find(quote: str) -> Optional[tuple]:
        """(起止两个 run, 这段文字是否出现不止一次)。"""
        needle = _locate_normalize(quote)[0].replace("|", "")
        start = haystack.find(needle) if needle else -1
        if start < 0:
            return None
        runs = owners[kept[start][1]], owners[kept[start + len(needle) - 1][1]]
        return runs, haystack.find(needle, start + 1) >= 0

    def add(runs: tuple, text: str) -> None:
        document.add_comment(list(runs), text=_printable(text), author=AUTHOR, initials="NF")

    general: list[str] = []
    for text, evidence in comments:
        placed: dict = {}
        for item in evidence:
            hit = find(item["quote"]) if item["document_id"] == document_id else None
            if hit:
                placed.setdefault(tuple(run._r for run in hit[0]), (*hit, item))
        for runs, repeated, item in placed.values():
            # Word 里没有页号可对照，同样的文字有几处时只能标第一处，要说出来。
            where = f"\n（“{item['quote'][:30]}”在文中出现不止一次，这里标的是第一处）" if repeated else ""
            add(runs, _with_others(text, [other for other in evidence if other != item], names) + where)
        if not placed:
            general.append(_with_others(text, evidence, names))
    if general:
        first = next((run for run in owners if run is not None), None)
        if first is None:
            first = (document.paragraphs[0] if document.paragraphs else document.add_paragraph()).add_run()
        add((first, first), "\n\n".join(general))

    output = io.BytesIO()
    document.save(output)
    return output.getvalue()


def _in_textbox(element) -> bool:
    from docx.oxml.ns import qn

    return next(element.iterancestors(qn("w:txbxContent")), None) is not None
