"""进程内 PDF 读写。优先 pypdfium2；文本在装有 poppler-utils 时仍走外部进程。"""

from __future__ import annotations

import ctypes
import threading
from contextlib import contextmanager
from typing import NamedTuple, Optional, Sequence, Tuple


def _error(code: str, message: str):
    # 延迟导入，避免 source_page_index 在加载本模块时形成环。
    from services.source_page_index import SourcePageIndexError

    return SourcePageIndexError(code, message)


def open_document(path: str):
    try:
        import pypdfium2 as pdfium
    except ImportError as exc:
        raise _error(
            "source_pdf_dependency_missing",
            "install pypdfium2 or provide poppler-utils",
        ) from exc
    try:
        return pdfium.PdfDocument(path)
    except Exception as exc:
        raise _error("source_pdf_open_failed", str(exc)) from exc


# pypdfium2 的 open→close 生命周期并非线程安全：进程内全部用法必须串行。
_PDFIUM_LOCK = threading.RLock()


@contextmanager
def pdfium_document(path: str):
    """open→close 全程持有进程级 RLock，防并发进入 pdfium 崩溃整个 worker。"""
    with _PDFIUM_LOCK:
        document = open_document(path)
        try:
            yield document
        finally:
            document.close()


def page_text(document, page_no: int) -> str:
    if page_no < 1 or page_no > len(document):
        raise _error("source_text_read_failed", f"page={page_no}")
    page = document[page_no - 1]
    textpage = None
    try:
        textpage = page.get_textpage()
        return textpage.get_text_bounded() or ""
    except Exception as exc:
        raise _error("source_text_read_failed", f"page={page_no}: {exc}") from exc
    finally:
        if textpage is not None:
            textpage.close()
        page.close()


class Glyph(NamedTuple):
    """页面上一个可见的字；坐标是显示页面的 0..1 比例，y 向下。"""

    left: float
    top: float
    right: float
    bottom: float
    char: str


_DEVICE_SIZE = 100_000  # 页面与画布互换的接口只用整数坐标，用足够大的画布保住精度


def page_glyphs(document, page_no: int) -> list[Glyph]:
    """按 PDF 内部顺序返回一页可见的字。坐标由 FPDF_PageToDevice 换算，裁剪框已计入。

    旋转页返回空列表：pdfium 给出的字框在转过的文字上会塌成一个点，拼不出可靠的行。
    """
    import pypdfium2.raw as pdfium_raw

    if page_no < 1 or page_no > len(document):
        raise _error("source_text_read_failed", f"page={page_no}")
    page = document[page_no - 1]
    textpage = None
    try:
        if page.get_rotation():
            return []
        textpage = page.get_textpage()
        device_x, device_y = ctypes.c_int(), ctypes.c_int()

        def place(x: float, y: float) -> Tuple[float, float]:
            pdfium_raw.FPDF_PageToDevice(
                page, 0, 0, _DEVICE_SIZE, _DEVICE_SIZE, 0, x, y, device_x, device_y)
            return device_x.value / _DEVICE_SIZE, device_y.value / _DEVICE_SIZE

        glyphs = []
        for index in range(textpage.count_chars()):
            char = chr(pdfium_raw.FPDFText_GetUnicode(textpage, index))
            if char.isspace() or not char.isprintable():
                continue
            # loose 字框用字体的行高，同一行的字上下对齐；紧贴笔画的字框做不到。
            left, bottom, right, top = textpage.get_charbox(index, loose=True)
            x0, y0 = place(left, top)
            x1, y1 = place(right, bottom)
            if x1 > x0 and y1 > y0:
                glyphs.append(Glyph(x0, y0, x1, y1, char))
        return glyphs
    except Exception as exc:
        raise _error("source_text_read_failed", f"page={page_no}: {exc}") from exc
    finally:
        if textpage is not None:
            textpage.close()
        page.close()


def page_box_corners(document, page_no: int, box: Sequence[float]) -> list[Tuple[float, float]]:
    """显示页面上的比例框 → PDF 坐标的四个角（左上、右上、左下、右下）。

    反向换算交给 pdfium，旋转和裁剪框与渲染页面时一致。
    """
    import pypdfium2.raw as pdfium_raw

    page = document[page_no - 1]
    try:
        x0, y0, x1, y1 = box
        x, y = ctypes.c_double(), ctypes.c_double()
        corners = []
        for u, v in ((x0, y0), (x1, y0), (x0, y1), (x1, y1)):
            pdfium_raw.FPDF_DeviceToPage(
                page, 0, 0, _DEVICE_SIZE, _DEVICE_SIZE, 0,
                round(u * _DEVICE_SIZE), round(v * _DEVICE_SIZE), x, y)
            corners.append((round(x.value, 3), round(y.value, 3)))
        return corners
    finally:
        page.close()


def _box(obj) -> Optional[Tuple[float, float, float, float]]:
    if hasattr(obj, "get_pos"):
        left, bottom, right, top = obj.get_pos()
        return (float(left), float(bottom), float(right), float(top))
    if hasattr(obj, "get_bounds"):
        left, bottom, right, top = obj.get_bounds()
        return (float(left), float(bottom), float(right), float(top))
    return None


def visual_page_numbers(
    path: str,
    page_numbers: Sequence[int],
    coverage: float,
    max_depth: int = 15,
) -> list[int]:
    """图片或路径的外包矩形盖住页面达到 coverage 时，视为视觉页。

    与原先 PyMuPDF 的矩形并集相同：重叠物体先取外包矩形，再和页面框求交。
    """
    import pypdfium2.raw as pdfium_raw

    visual_types = {pdfium_raw.FPDF_PAGEOBJ_IMAGE, pdfium_raw.FPDF_PAGEOBJ_PATH}
    found: list[int] = []
    with pdfium_document(path) as document:
        for number in page_numbers:
            if number < 1 or number > len(document):
                continue
            page = document[number - 1]
            try:
                boxes = []
                for obj in page.get_objects(max_depth=max_depth):
                    if getattr(obj, "type", None) not in visual_types:
                        continue
                    box = _box(obj)
                    if box is not None:
                        boxes.append(box)
                if not boxes:
                    continue
                page_box = tuple(float(v) for v in page.get_bbox())
                left = max(min(box[0] for box in boxes), page_box[0])
                bottom = max(min(box[1] for box in boxes), page_box[1])
                right = min(max(box[2] for box in boxes), page_box[2])
                top = min(max(box[3] for box in boxes), page_box[3])
                covered = max(0.0, right - left) * max(0.0, top - bottom)
                page_area = max(0.0, page_box[2] - page_box[0]) * max(0.0, page_box[3] - page_box[1])
                if page_area and covered >= page_area * coverage:
                    found.append(number)
            finally:
                page.close()
    return found
