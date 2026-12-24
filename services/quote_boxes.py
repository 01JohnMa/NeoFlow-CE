"""把引文的框从整块收窄到那几个字所在的行：一张表标成整片黄，看不出说的是哪一行。

只对有文字层的 PDF 有效；扫描件、旋转页、字对不上的，保留原来的块框。
"""

from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Sequence

from loguru import logger

from services.evidence import _locate_normalize
from services.pdfium_pdf import Glyph, page_glyphs, pdfium_document

# 块框和字框各自取整，边上的字放宽这么多（页面比例）再判断在不在块里。
MARGIN = 0.005


@dataclass(frozen=True)
class QuoteBox:
    page: int
    box: Optional[Sequence[float]]
    text: str
    # 引文前面的原文，同样的字在块里不止一处时用来分辨。
    before: str = ""


def narrow_boxes(file_path: str, quotes: Sequence[QuoteBox]) -> list[Optional[list[float]]]:
    """逐个返回收窄后的框，顺序不变；收不窄的返回原来的框。只影响怎么标，读不了原件也不算失败。"""
    boxes = [list(quote.box) if quote.box else None for quote in quotes]
    by_page = defaultdict(list)
    for index, quote in enumerate(quotes):
        if quote.box and quote.text.strip():
            by_page[quote.page].append(index)
    if not by_page or Path(file_path).suffix.lower() != ".pdf" or not Path(file_path).is_file():
        return boxes
    try:
        with pdfium_document(file_path) as document:
            for page, indexes in by_page.items():
                if not 1 <= page <= len(document):
                    continue
                glyphs = page_glyphs(document, page)
                for index in indexes:
                    boxes[index] = _narrow(glyphs, quotes[index]) or boxes[index]
    except Exception as exc:
        logger.warning(f"引文的框没能收窄: {file_path} {exc}")
    return boxes


def _narrow(glyphs: list[Glyph], quote: QuoteBox) -> Optional[list[float]]:
    left, top, right, bottom = quote.box
    inside = [glyph for glyph in glyphs
              if left - MARGIN <= (glyph.left + glyph.right) / 2 <= right + MARGIN
              and top - MARGIN <= (glyph.top + glyph.bottom) / 2 <= bottom + MARGIN]
    text, owners = _locate_normalize("".join(glyph.char for glyph in inside))
    needle = _plain(quote.text)
    if not needle:
        return None
    before = _plain(quote.before)
    if before and text.count(before + needle) == 1:
        at = text.find(before + needle) + len(before)
    elif text.count(needle) == 1:
        at = text.find(needle)
    else:
        return None  # 找不到，或有几处分不清是哪一处
    matched = inside[owners[at]:owners[at + len(needle) - 1] + 1]
    return [min(glyph.left for glyph in matched), min(glyph.top for glyph in matched),
            max(glyph.right for glyph in matched), max(glyph.bottom for glyph in matched)]


def _plain(text: str) -> str:
    # 表格的列分隔线是渲染时加的，页面上没有。
    return _locate_normalize(text)[0].replace("|", "")
