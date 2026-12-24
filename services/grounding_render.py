"""Render one source page with grounding boxes drawn on it (PNG bytes).

Used by the console to show *where* a field's cited source sits, without a
client-side PDF renderer. Boxes are page fractions from
``services.evidence_grounding``; this module only rasterizes. PDF pages go
through the process-wide pdfium lock (``pdfium_document``); single-image
documents are opened with Pillow. Anything else has no page geometry to draw
on and raises ``GroundingRenderError``.
"""
from __future__ import annotations

import io
from pathlib import Path
from typing import Iterable, Sequence

from services.pdfium_pdf import pdfium_document

# ~144 dpi: readable in the side panel, a few hundred KB per page.
RENDER_SCALE = 2.0
MAX_EDGE_PX = 2400
_IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".webp"})
_FILL = (37, 99, 235, 56)      # translucent accent
_OUTLINE = (37, 99, 235, 255)


class GroundingRenderError(Exception):
    def __init__(self, code: str, message: str = ""):
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


def _draw(image, boxes: Iterable[Sequence[float]], width: int | None = None):
    from PIL import Image, ImageDraw

    base = image.convert("RGBA")
    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    page_width, page_height = base.size
    stroke = max(2, round(min(page_width, page_height) / 400))
    for box in boxes:
        x0, y0, x1, y1 = box
        rect = [x0 * page_width - stroke, y0 * page_height - stroke, x1 * page_width + stroke, y1 * page_height + stroke]
        draw.rectangle(rect, fill=_FILL, outline=_OUTLINE, width=stroke)
    merged = Image.alpha_composite(base, overlay).convert("RGB")
    if max(merged.size) > MAX_EDGE_PX:
        merged.thumbnail((MAX_EDGE_PX, MAX_EDGE_PX))
    if width and merged.width > width:
        merged.thumbnail((width, merged.height))
    out = io.BytesIO()
    merged.save(out, format="PNG", optimize=True)
    return out.getvalue()


def count_pages(file_path: str) -> int:
    """原件总页数；图片算 1 页。只对 render_highlighted_page 渲染得了的文件调用。"""
    if Path(file_path).suffix.lower() in _IMAGE_SUFFIXES:
        return 1
    with pdfium_document(file_path) as document:
        return len(document)


def render_highlighted_page(
    file_path: str, page_no: int, boxes: Iterable[Sequence[float]], width: int | None = None,
) -> bytes:
    """width 给缩略图用：结果不超过这个像素宽，不放大。"""
    path = Path(file_path)
    if not path.is_file():
        raise GroundingRenderError("source_file_missing")
    boxes = [tuple(float(v) for v in box) for box in boxes if box and len(box) == 4]
    suffix = path.suffix.lower()
    if suffix in _IMAGE_SUFFIXES:
        from PIL import Image

        if page_no != 1:
            raise GroundingRenderError("page_out_of_range", f"page={page_no}")
        with Image.open(path) as image:
            image.load()
            return _draw(image, boxes, width)
    if suffix != ".pdf":
        raise GroundingRenderError("page_geometry_unavailable", suffix or "no suffix")
    with pdfium_document(str(path)) as document:
        if page_no < 1 or page_no > len(document):
            raise GroundingRenderError("page_out_of_range", f"page={page_no}")
        page = document[page_no - 1]
        bitmap = None
        try:
            # 缩略图直接按小尺寸渲染，不先画大图再缩。
            scale = min(RENDER_SCALE, width / page.get_width()) if width else RENDER_SCALE
            bitmap = page.render(scale=scale)
            image = bitmap.to_pil()
            return _draw(image, boxes, width)
        finally:
            if bitmap is not None:
                bitmap.close()
            page.close()
