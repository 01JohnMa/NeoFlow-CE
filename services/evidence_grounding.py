"""Read-time grounding: field evidence → page boxes (pure function, no IO).

The extraction engine persists compact evidence per JSON Pointer path
(`engine.evidence_by_path`, format `json_pointer_task_v1`): state, reason and
references of the form ``{page_no, block_id, start, end, granularity?}``.
The 16 KiB engine cap leaves no room for geometry, and geometry already lives
in the Job's bound ParseResult. This module joins the two at read time, so
nothing in the stored Result changes and historical results gain grounding
for free.

Coordinates are returned as page fractions ``[x0, y0, x1, y1]`` in ``[0, 1]``
with the origin at the top-left — independent of rendering scale, the shape
viewers and ExtractBench page/word grounding consume. Boxes are block-level:
the ParseResult keeps one box per block and no line or word geometry, so a
short value inside a long paragraph is boxed by its whole paragraph
(``box_precision: "block"``). The character range still pins the exact
quoted text inside that block.

Nothing here certifies field meaning; it only says where the cited source
text sits on the page.
"""
from __future__ import annotations

import re
from typing import Any, Iterable, Mapping

from services.table_records import TableParseError, chain_records, continuation_chains

GROUNDING_FORMAT = "neoflow_grounding_v1"
COORDINATE_SPACE = "page_fraction"
SNIPPET_MAX_CHARS = 300
_REF_KINDS = ("supports", "context")
_UNAVAILABLE_SPACES = frozenset({"unavailable"})


def _block_index(parse_data: Mapping[str, Any]) -> tuple[dict[str, tuple[Mapping, Mapping]], dict[int, Mapping]]:
    blocks: dict[str, tuple[Mapping, Mapping]] = {}
    pages: dict[int, Mapping] = {}
    for page in parse_data.get("pages") or []:
        if not isinstance(page, Mapping):
            continue
        page_no = page.get("page_no")
        if type(page_no) is not int:
            continue
        pages[page_no] = page
        for block in page.get("blocks") or []:
            if isinstance(block, Mapping) and isinstance(block.get("id"), str):
                blocks[block["id"]] = (page, block)
    return blocks, pages


def _fraction_box(page: Mapping[str, Any], bbox: Any) -> list[float] | None:
    """Block bbox in page space → page fractions; None when geometry is absent."""
    if page.get("coordinate_space") in _UNAVAILABLE_SPACES:
        return None
    width, height = page.get("width"), page.get("height")
    if not (isinstance(width, (int, float)) and isinstance(height, (int, float)) and width > 0 and height > 0):
        return None
    if not (isinstance(bbox, (list, tuple)) and len(bbox) == 4
            and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in bbox)):
        return None
    x0, y0, x1, y1 = (float(v) for v in bbox)
    if x1 < x0 or y1 < y0:
        return None
    clamp = lambda v: min(1.0, max(0.0, v))  # noqa: E731 - provider boxes may overshoot by rounding
    return [round(clamp(x0 / width), 5), round(clamp(y0 / height), 5),
            round(clamp(x1 / width), 5), round(clamp(y1 / height), 5)]


def block_page_boxes(parse_data: Mapping[str, Any]) -> dict[str, list[float] | None]:
    """Block id → page-fraction box at block precision; None where the page has no usable geometry."""
    blocks, _ = _block_index(parse_data)
    return {block_id: _fraction_box(page, block.get("bbox")) for block_id, (page, block) in blocks.items()}


def _refs(entry: Mapping[str, Any], kind: str) -> Iterable[Mapping[str, Any]]:
    raw = entry.get(kind)
    if isinstance(raw, list):
        return [ref for ref in raw if isinstance(ref, Mapping)]
    if kind == "supports":
        # Historical shape: {"blocks": ["p3-b2", ...], "page": 3}
        legacy = entry.get("blocks") or entry.get("block_ids")
        if isinstance(legacy, list):
            return [{"block_id": block_id} for block_id in legacy if isinstance(block_id, str)]
    return []


_ITEM_PATH = re.compile(r"^(?P<parent>(?:/[^/]*)*?)/(?P<index>\d+)(?:/.*)?$")
_MISSING = object()


def _pointer_get(data: Any, pointer: str) -> Any:
    if pointer == "":
        return data
    node = data
    for token in pointer.lstrip("/").split("/"):
        token = token.replace("~1", "/").replace("~0", "~")
        if isinstance(node, list) and token.isdigit() and int(token) < len(node):
            node = node[int(token)]
        elif isinstance(node, dict) and token in node:
            node = node[token]
        else:
            return _MISSING
    return node


def table_list_checks(
    data: Any, evidence_by_path: Mapping[str, Any], parse_data: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Compare each returned list with the table(s) its items were taken from.

    For an array whose items cite table blocks, count the data rows of those
    tables — following continuation across page breaks — and report the
    returned item count beside it. Fewer items than rows is the typical sign
    of a truncated or skipped record list. A table can hold rows that do not
    belong to the list (totals, sub-headings), so this is a hint, not a verdict.
    """
    pages = [p for p in parse_data.get("pages") or [] if isinstance(p, Mapping)]
    table_blocks = {str(b.get("id")) for p in pages for b in p.get("blocks") or []
                    if isinstance(b, Mapping) and b.get("type") == "table"}
    if not table_blocks:
        return []
    cited: dict[str, set[str]] = {}
    for path, entry in evidence_by_path.items():
        match = _ITEM_PATH.match(path) if isinstance(path, str) else None
        if not match or not isinstance(entry, Mapping):
            continue
        for ref in _refs(entry, "supports"):
            block_id = str(ref.get("block_id"))
            if block_id in table_blocks:
                cited.setdefault(match.group("parent"), set()).add(block_id)
    if not cited:
        return []
    try:
        chains = continuation_chains(pages)
    except TableParseError:
        return []
    chain_of = {block_id: tuple(chain) for chain in chains for block_id in chain}
    checks = []
    for parent, blocks in sorted(cited.items()):
        value = _pointer_get(data, parent)
        if not isinstance(value, list):
            continue
        used = sorted({chain_of.get(block_id, (block_id,)) for block_id in blocks})
        try:
            rows = sum(len(chain_records(pages, chain)) for chain in used)
        except TableParseError:
            continue
        returned = len(value)
        status = ("fewer_items_than_table_rows" if returned < rows
                  else "more_items_than_table_rows" if returned > rows else "matches")
        checks.append({"path": parent, "returned_items": returned, "table_rows": rows,
                       "tables": [list(chain) for chain in used], "status": status})
    return checks


def ground_evidence(
    evidence_by_path: Mapping[str, Any],
    parse_data: Mapping[str, Any],
    *,
    block_body=None,
    data: Any = _MISSING,
) -> dict[str, Any]:
    """Join compact evidence with ParseResult geometry.

    ``block_body(block) -> str`` must be the projection the extractor rendered
    to the model (character offsets address that text); when given, each
    reference carries the cited snippet. References to blocks absent from the
    ParseResult are reported under ``unmatched`` rather than guessed. When the
    extracted ``data`` is given, ``list_checks`` compares returned record lists
    with the tables they were read from (``table_list_checks``).
    """
    blocks, pages = _block_index(parse_data)
    fields: dict[str, Any] = {}
    unmatched: list[dict[str, str]] = []
    cited_pages: set[int] = set()
    for path, entry in evidence_by_path.items():
        if not isinstance(path, str) or not isinstance(entry, Mapping):
            continue
        grounded: dict[str, Any] = {"state": entry.get("state"), "reason": entry.get("reason")}
        for kind in _REF_KINDS:
            out = []
            for ref in _refs(entry, kind):
                block_id = ref.get("block_id")
                located = blocks.get(block_id) if isinstance(block_id, str) else None
                if located is None:
                    unmatched.append({"path": path, "block_id": str(block_id)})
                    continue
                page, block = located
                page_no = page["page_no"]
                item: dict[str, Any] = {
                    "page_no": page_no,
                    "block_id": block_id,
                    "block_type": block.get("type"),
                    "bbox": _fraction_box(page, block.get("bbox")),
                    "box_precision": "block",
                    "granularity": ref.get("granularity") or ("span" if "start" in ref else "block"),
                }
                start, end = ref.get("start"), ref.get("end")
                if type(start) is int and type(end) is int and 0 <= start < end:
                    item["start"], item["end"] = start, end
                if block_body is not None:
                    body = block_body(block)
                    if isinstance(body, str) and body:
                        lo, hi = item.get("start", 0), item.get("end", len(body))
                        snippet = body[lo:hi] if hi <= len(body) else body
                        item["text"] = snippet[:SNIPPET_MAX_CHARS]
                        item["text_truncated"] = len(snippet) > SNIPPET_MAX_CHARS
                out.append(item)
                cited_pages.add(page_no)
            if out:
                grounded[kind] = out
        fields[path] = grounded
    page_info = {
        str(page_no): {
            "width": pages[page_no].get("width"),
            "height": pages[page_no].get("height"),
            "coordinate_space": pages[page_no].get("coordinate_space"),
        }
        for page_no in sorted(cited_pages)
    }
    supported = [p for p, f in fields.items() if f.get("state") == "supported"]
    boxed = [p for p in supported if any(ref.get("bbox") for ref in fields[p].get("supports", []))]
    result = {
        "format": GROUNDING_FORMAT,
        "coordinate_space": COORDINATE_SPACE,
        "box_precision": "block",
        "fields": fields,
        "pages": page_info,
        "unmatched": unmatched,
        "summary": {
            "paths": len(fields),
            "supported": len(supported),
            "supported_with_box": len(boxed),
            "unmatched_refs": len(unmatched),
        },
    }
    if data is not _MISSING:
        result["list_checks"] = table_list_checks(data, evidence_by_path, parse_data)
    return result
