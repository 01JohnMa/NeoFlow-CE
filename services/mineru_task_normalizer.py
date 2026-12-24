"""Bridge for the observed docvortex.middle 2.0 task-API artifact.

Block types are kept exactly as the provider sends them (no translation table).
Unknown source provenance stays unknown. A block type or content kind this
bridge does not recognise is never dropped and never fails the document: its
text is kept as-is, a warning names the provider type, and the page is not
treated as fully parsed. Structural corruption (bad coordinates, duplicate
indices, unsafe asset references, nesting limits) still fails visibly.
"""
import json
import math
from pathlib import Path, PurePosixPath
from typing import Any, Optional

from services.document_ingestion import NATIVE_DOCUMENT_FORMATS
from services.native_rows import (
    BlockShape, KeepBlock, NATIVE_ROWS_VERSION, NewBlock, page_runs, restore_rows,
)
from services.parse_result import (
    PAGE_DECORATION_BLOCK_TYPES, TITLE_BLOCK_TYPES, VISUAL_BLOCK_TYPES, Block, Page, ParseResult,
)
from services.parser_adapter import ParserAdapterError
from services.pdfium_pdf import page_glyphs, pdfium_document


class MinerUTaskOutputError(ParserAdapterError):
    pass


NORMALIZER_VERSION = "docvortex-middle-2.0-v12"
# MinerU 4.1.3 页面级块类型全集（docvortex.schema.PAGE_BLOCK_TYPES）。仅用来判断是否需要
# 提示"未识别类型"，不是准入条件：不在其中的类型照常保留，只是页面不再算完整解析。
_KNOWN_BLOCK_TYPES = frozenset({
    "image", "table", "chart", "text", "equation", "list", "index", "code", "ref_text",
    "header", "footer", "page_number", "aside_text", "page_footnote", "doc_title", "paragraph_title",
})
_IMAGE_PLACEHOLDER = "[Image placeholder: visual content has not been interpreted]"
_FORMULA_PLACEHOLDER = "[Formula image placeholder: mathematical content has not been interpreted]"


def _asset_reference(image):
    if (not isinstance(image, str) or not image or "\\" in image or "\x00" in image or
            PurePosixPath(image).is_absolute() or ".." in PurePosixPath(image).parts or ":" in image or
            len(PurePosixPath(image).parts) < 2 or PurePosixPath(image).parts[0] != "images"):
        raise MinerUTaskOutputError("Unsafe task image asset reference")
    return image


def _integer(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _content(block: dict) -> tuple[str, Optional[str], Optional[str], list[str], list[str]]:
    """Flatten text containers without discarding leaves or HTML tables.

    Arrays preserve provider order. Asset references are archive-local identities,
    never paths to read or external URLs to fetch. The last element lists content
    kinds that were not recognised: their text is kept, never dropped.
    """
    parts, tables, formulae, images, unrecognized = [], [], [], [], []
    content = block.get("content")
    if block.get("image_path") is not None:
        images.append(_asset_reference(block["image_path"]))
    if block.get("type") == "equation" and isinstance(content, str):
        if content.strip():
            return "", None, content, images, []
        if images:
            return "", None, None, images, []
    if not isinstance(content, list):
        raise MinerUTaskOutputError("docvortex block content must be an array")
    nodes = 0

    def visit(item, depth, *, inline=False):
        nonlocal nodes
        nodes += 1
        if depth > 32 or nodes > 100000:
            raise MinerUTaskOutputError("Task content nesting exceeds limits")
        if not isinstance(item, dict):
            raise MinerUTaskOutputError("Unsupported docvortex content structure")
        if "content" not in item:
            raise MinerUTaskOutputError("Docvortex content node has no content")
        kind, value = item.get("type"), item["content"]
        if kind == "index" and block.get("type") == "index" and isinstance(value, list):
            for child in value:
                visit(child, depth + 1)
        elif ((kind == "hyperlink" and inline) or
              (kind == "paragraph_title" and block.get("type") == "index")) and isinstance(value, list):
            start = len(parts)
            for child in value:
                visit(child, depth + 1, inline=True)
            parts[start:] = ["".join(parts[start:])]
        elif kind in {"text", "table_caption", "image_caption", "table_footnote", "image_footnote",
                      "chart_caption", "chart_footnote", "code_caption", "code_footnote", "algorithm_body"} and isinstance(value, list):
            start = len(parts)
            for child in value:
                visit(child, depth + 1, inline=True)
            # Nested text is an inline run, not a new paragraph. Keep the
            # provider's own spaces so split identifiers/words are not altered.
            parts[start:] = ["".join(parts[start:])]
        elif kind in {"text", "table_caption", "image_caption", "table_footnote", "image_footnote",
                      "chart_caption", "chart_footnote", "code_caption", "code_footnote", "algorithm_body"} and isinstance(value, str):
            parts.append(value)
        elif kind in {"code_body", "code_inline"} and isinstance(value, str):
            parts.append(value)
        elif kind == "equation_inline" and isinstance(value, str) and value.strip():
            parts.append(f"${value}$")
        elif kind in {"html", "table_body"} and block.get("type") == "table" and isinstance(value, str):
            tables.append(value)
        elif kind == "latex" and block.get("type") == "equation" and isinstance(value, str):
            formulae.append(value)
        elif ((kind == "image_body" and block.get("type") == "image") or
              (kind == "chart_body" and block.get("type") == "chart")) and isinstance(value, str):
            if value:
                parts.append(value)
            if not item.get("image_path"):
                raise MinerUTaskOutputError("Image body has no archive asset reference")
        elif isinstance(value, str):
            unrecognized.append(str(kind))
            parts.append(value)
        elif isinstance(value, list):
            unrecognized.append(str(kind))
            start = len(parts)
            for child in value:
                visit(child, depth + 1, inline=True)
            parts[start:] = ["".join(parts[start:])]
        else:
            raise MinerUTaskOutputError("Unsupported docvortex content structure")
        if item.get("image_path") is not None:
            images.append(_asset_reference(item["image_path"]))

    inline_boundaries = set()
    for item in content:
        direct_link = isinstance(item, dict) and item.get("type") == "hyperlink" and block.get("type") in {"text", "list"}
        start = len(parts)
        visit(item, 0, inline=direct_link)
        if direct_link and len(parts) > start:
            if start:
                inline_boundaries.add(start)
            inline_boundaries.add(len(parts))
    if len(tables) > 1 or len(formulae) > 1:
        raise MinerUTaskOutputError("Multiple semantic bodies per block require explicit normalization")
    separator = "" if any(item.get("type") == "equation_inline" for item in content) else "\n"
    joined = "".join(
        ("" if index == 0 or index in inline_boundaries else separator) + part
        for index, part in enumerate(parts)
    )
    return joined, "\n".join(tables) or None, "\n".join(formulae) or None, images, sorted(set(unrecognized))


def _lost_equations(blocks: list[dict]) -> set[int]:
    """Positions of equation blocks MinerU returned as a bare image, judged the way _content does."""
    lost = set()
    for position, block in enumerate(blocks):
        if block["type"] == "equation":
            _text, _html, latex, assets, _unrecognized = _content(block)
            if assets and not latex:
                lost.add(position)
    return lost


def _pixel_box(box, width: float, height: float):
    """A fractional provider box in page pixel space; None when geometry is absent."""
    if box is None:
        return None
    return (box[0] * width, box[1] * height, box[2] * width, box[3] * height)


def _fraction(value: float, size: float) -> float:
    """One run coordinate as a fraction, clamped into the page box."""
    return max(0.0, min(1.0, value / size))


def _run_block(run, width: float, height: float) -> dict:
    """One restored run in MinerU's text-block shape (type, index, fractional bbox, content)."""
    x0, y0, x1, y1 = run.bbox
    return {
        "index": 0,  # the page is renumbered after the replacement
        "type": "text",
        "bbox": [_fraction(x0, width), _fraction(y0, height), _fraction(x1, width), _fraction(y1, height)],
        "content": [{"type": "text", "content": run.text}],
    }


def _blank_text(value):
    """Copy a content tree with every text leaf emptied; asset references and geometry stay.

    The split image block keeps its image resource and placeholder wording; the
    text it carried now lives in the restored rows and must not appear twice.
    """
    if isinstance(value, list):
        return [_blank_text(item) for item in value]
    if isinstance(value, dict):
        result = {key: _blank_text(item) for key, item in value.items()}
        if isinstance(value.get("content"), str):
            result["content"] = ""
        return result
    return value


def _restore_page_blocks(blocks: list[dict], lost: set[int], page_no: int, width: float, height: float,
                         source_pdf: str) -> Optional[tuple[list[dict], int]]:
    """Replace one page's raw blocks with single-line text blocks from the PDF text layer.

    Returns (new_blocks, created) when the page's uninterpreted equation could
    be restored from the text layer, else None. New blocks are shaped like
    MinerU's own text blocks and renumbered from 0; the caller runs the normal
    block loop afterwards, so ids, provenance and confidence come from existing
    code.
    """
    with pdfium_document(source_pdf) as document:
        glyphs = page_glyphs(document, page_no)
    runs = page_runs(glyphs, width, height)
    shapes = [
        BlockShape(
            bbox=_pixel_box(block.get("bbox"), width, height),
            lost=index in lost,
            visual=block["type"] in VISUAL_BLOCK_TYPES,
            fixed=block["type"] in PAGE_DECORATION_BLOCK_TYPES or block["type"] == "table",
        )
        for index, block in enumerate(blocks)
    ]
    order = restore_rows(shapes, runs)
    if order is None:
        return None
    stripped = {item.owner for item in order if isinstance(item, NewBlock) and item.owner is not None}
    rebuilt, created = [], 0
    for item in order:
        if isinstance(item, KeepBlock):
            block = _blank_text(blocks[item.index]) if item.index in stripped else dict(blocks[item.index])
            rebuilt.append(block)
        else:
            rebuilt.append(_run_block(runs[item.run], width, height))
            created += 1
    for index, block in enumerate(rebuilt):
        block["index"] = index
    return rebuilt, created


def normalize_task_middle(data: dict, markdown: str = "", *,
                          requested_pages: Optional[list[int]] = None,
                          native_text_confirmed: bool = False,
                          source_pdf: Optional[str] = None) -> ParseResult:
    if not isinstance(data, dict) or data.get("schema") != "docvortex.middle" or data.get("schema_version") != "2.0":
        raise MinerUTaskOutputError("Unsupported task artifact schema; expected docvortex.middle 2.0")
    raw_pages = data.get("pages")
    if not isinstance(raw_pages, list):
        raise MinerUTaskOutputError("docvortex pages must be an array")
    metadata = data.get("metadata") or {}
    native_document = metadata.get("file_suffix") in NATIVE_DOCUMENT_FORMATS
    extensions = data.get("extensions") or {}
    mineru = extensions.get("mineru") or {}
    mode = mineru.get("parse_mode")
    source = {"ocr": "ocr", "vlm": "vlm"}.get(mode, "unknown")
    if (native_text_confirmed is True and metadata.get("file_suffix") == "pdf"
            and mineru.get("tier") == "flash" and mode == "txt"):
        source = "native-text"
    warnings = [] if source != "unknown" else ["Provider did not establish block source provenance"]
    layouts = {}
    for layout in (extensions.get("docvortex_layout") or {}).get("pages") or []:
        idx = layout.get("page_idx") if isinstance(layout, dict) else None
        if not _integer(idx) or idx in layouts:
            raise MinerUTaskOutputError("Invalid or duplicate layout page_idx")
        layouts[idx] = layout
    pages, states, seen = [], {}, set()
    image_refs, placeholders, raw_types, heading_levels = {}, [], {}, {}
    native_rows = {"version": NATIVE_ROWS_VERSION, "pages": [], "blocks": 0}
    unresolved_image_pages = []
    fallback_blocks = set()
    missing_geometry_blocks = []
    for raw in raw_pages:
        if not isinstance(raw, dict) or not _integer(raw.get("page_idx")) or raw["page_idx"] in seen:
            raise MinerUTaskOutputError("Invalid or duplicate page_idx")
        idx = raw["page_idx"]
        seen.add(idx)
        # A provider page can retain its identity while omitting all blocks.
        blocks = raw.get("blocks", [])
        if not isinstance(blocks, list):
            raise MinerUTaskOutputError("Page blocks must be an array")
        indexes = [b.get("index") if isinstance(b, dict) else None for b in blocks]
        if not all(_integer(i) for i in indexes) or len(indexes) != len(set(indexes)):
            raise MinerUTaskOutputError("Invalid or duplicate block index")
        # Provider types are counted on the raw response, before any restoration
        # replaces blocks, so the tally still describes MinerU's own output.
        for block in blocks:
            raw_kind = block.get("type")
            if not isinstance(raw_kind, str) or not raw_kind:
                raise MinerUTaskOutputError("docvortex block has no type")
            raw_types[raw_kind] = raw_types.get(raw_kind, 0) + 1
        blocks = sorted(blocks, key=lambda b: b["index"])
        layout = layouts.get(idx, {})
        dimensions = [layout.get("width_pt"), layout.get("height_pt")]
        if all(isinstance(v, (float, int)) and not isinstance(v, bool) and math.isfinite(v) and v > 0 for v in dimensions):
            # Explicit unit conversion: PDF points -> CSS pixels at 96 px/in.
            width, height = [v * 96 / 72 for v in dimensions]
            space = "pixel"
        elif native_document and all("bbox" not in block for block in blocks):
            width, height, space = 0, 0, "unavailable"
        else:
            width, height, space = 1000, 1000, "normalized-1000"
            warnings.append(f"Page {idx + 1}: no physical dimensions; fractional coordinates retained as normalized-1000")
        page = Page(page_no=idx + 1, width=width, height=height, coordinate_space=space)
        # Uninterpreted equation blocks on a native-text pixel page get their
        # text back from the source PDF's text layer; any other page or failure
        # keeps the provider blocks unchanged. The source file is only opened
        # here, never elsewhere in the normalizer.
        if source == "native-text" and space == "pixel" and source_pdf is not None:
            lost = _lost_equations(blocks)
            if lost:
                try:
                    restored = _restore_page_blocks(blocks, lost, idx + 1, width, height, source_pdf)
                except Exception as exc:
                    restored = None
                    warnings.append(
                        f"Page {idx + 1}: native text restoration failed "
                        f"({type(exc).__name__}: {exc}); provider blocks retained")
                if restored is not None:
                    blocks, created = restored
                    native_rows["pages"].append(idx + 1)
                    native_rows["blocks"] += created
        for order, block in enumerate(blocks, 1):
            raw_kind = block["type"]
            block_id = f"p{idx + 1}-b{order}"
            box = block.get("bbox")
            if native_document and "bbox" not in block:
                normalized_box = []
                missing_geometry_blocks.append(block_id)
            else:
                if (not isinstance(box, list) or len(box) != 4 or
                    not all(isinstance(v, (float, int)) and not isinstance(v, bool) and math.isfinite(v) and 0 <= v <= 1 for v in box) or
                    box[0] > box[2] or box[1] > box[3]):
                    raise MinerUTaskOutputError("Expected finite fractional [x0,y0,x1,y1] bbox; refusing guessed coordinates")
                normalized_box = [box[0]*width, box[1]*height, box[2]*width, box[3]*height]
            text, html, latex, assets, unrecognized = _content(block)
            notes = ([f"block type {raw_kind!r}"] if raw_kind not in _KNOWN_BLOCK_TYPES else []) + (
                ["content kind " + ", ".join(repr(k) for k in unrecognized)] if unrecognized else [])
            if notes:
                warnings.append(f"Page {idx + 1} block {block_id}: unrecognized " + "; ".join(notes) +
                                "; text kept as provided and the page is not treated as fully parsed")
                fallback_blocks.add(block_id)
            if raw_kind in TITLE_BLOCK_TYPES and "level" in block:
                if not _integer(block["level"]) or block["level"] < 1:
                    raise MinerUTaskOutputError("Invalid provider title level")
                heading_levels[block_id] = block["level"]
            block_source = source
            if assets:
                image_refs[block_id] = assets
            if raw_kind in VISUAL_BLOCK_TYPES:
                text = (text + "\n" if text else "") + _IMAGE_PLACEHOLDER
                block_source = "unknown"
                placeholders.append(block_id)
            elif raw_kind == "equation" and assets and not latex:
                text = (text + "\n" if text else "") + _FORMULA_PLACEHOLDER
                block_source = "unknown"
                placeholders.append(block_id)
            page.blocks.append(Block(id=f"p{idx + 1}-b{order}", type=raw_kind,
                bbox=normalized_box, reading_order=order,
                text=text or None, table_html=html, latex=latex, image_path=assets[0] if assets else None,
                source=block_source, confidence=None))
        pages.append(page)
        # An empty txt scan is NOT proof of a blank page or complete extraction.
        has_uninterpreted_image = any(b.id in placeholders for b in page.blocks)
        if has_uninterpreted_image:
            unresolved_image_pages.append(idx + 1)
        states[str(idx + 1)] = "parsed" if (
            not has_uninterpreted_image and not any(b.id in fallback_blocks for b in page.blocks) and
            mode in {"txt", "ocr", "vlm"} and
            any(b.type not in PAGE_DECORATION_BLOCK_TYPES and
                ((b.text or "").strip() or (b.table_html or "").strip() or (b.latex or "").strip())
                for b in page.blocks)
        ) else "unknown"
    pages.sort(key=lambda p: p.page_no)
    actual = [p.page_no for p in pages]
    if requested_pages is not None and actual != sorted(set(requested_pages)):
        raise MinerUTaskOutputError("Selected-page identity is ambiguous; provider indices do not match requested physical pages")
    count = (metadata.get("document") or {}).get("page_count")
    physical = not native_document and (metadata.get("document") or {}).get("page_count_kind") == "physical"
    expected = count if physical and isinstance(count, int) and not isinstance(count, bool) and count > 0 else None
    if expected is not None and actual and max(actual) > expected:
        raise MinerUTaskOutputError("Provider physical page inventory contradicts its page count")
    inventory_complete = (data.get("is_full_document") is True and expected is not None and
                          actual == list(range(1, expected + 1)))
    complete = inventory_complete and all(v == "parsed" for v in states.values())
    if image_refs:
        warnings.append("Image references are archive-local; assets are not persisted and visual content is not interpreted")
    if missing_geometry_blocks:
        warnings.append("Native page references are logical and missing geometry is recorded with empty block bounding boxes")
    native_rows["pages"].sort()
    return ParseResult(pages=pages, markdown=markdown, warnings=warnings, engine={
        "name": "mineru", "backend": "mineru-task-api", "version": (metadata.get("producer") or {}).get("version"),
        "provider_file_suffix": metadata.get("file_suffix"),
        "tier": mineru.get("tier"), "observed_parse_mode": mode,
        "normalizer": NORMALIZER_VERSION, "coordinate_conversion": "fractional-to-css-pixel-96dpi-or-normalized1000-v1",
        "native_rows": native_rows,
        "provider_block_types": raw_types, "artifact_image_refs": image_refs,
        "provider_heading_levels": heading_levels,
        "missing_geometry_blocks": missing_geometry_blocks,
        "page_reference_kind": "logical" if native_document else ("physical" if physical else "unknown"),
        "image_placeholders": placeholders, "image_assets_persisted": False,
        "coverage": {"version": 1, "provider": "docvortex.middle-2.0", "status": "complete" if complete else "incomplete",
            "reason": "all_source_pages_represented" if complete else (
                "uninterpreted_visual_content" if unresolved_image_pages else "provider_coverage_not_proven"),
            "page_inventory_complete": inventory_complete,
            "uninterpreted_image_pages": sorted(unresolved_image_pages),
            "expected_page_count": expected, "reported_pages": actual,
            "observed_page_numbers": [p.page_no for p in pages if p.blocks], "page_states": states},
    })


def normalize_task_output(directory: str, *, requested_pages=None,
                          native_text_confirmed: bool = False,
                          source_pdf: Optional[str] = None) -> ParseResult:
    root = Path(directory)
    middle = list(root.rglob("middle_json.json"))
    markdown = list(root.rglob("markdown.md"))
    if len(middle) != 1 or len(markdown) != 1:
        raise MinerUTaskOutputError("Task ZIP must contain one middle_json.json and one markdown.md")
    try:
        return normalize_task_middle(json.loads(middle[0].read_text(encoding="utf-8")),
            markdown[0].read_text(encoding="utf-8"), requested_pages=requested_pages,
            native_text_confirmed=native_text_confirmed, source_pdf=source_pdf)
    except (OSError, ValueError, TypeError, AttributeError, KeyError) as exc:
        raise MinerUTaskOutputError("Malformed task output") from exc
