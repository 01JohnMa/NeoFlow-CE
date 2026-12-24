"""证据信封与来源核验（纯函数，无 IO）。

task-context 契约使用独立的 data/evidence 信封、JSON Pointer 与实际消费块索引，
对应 helper 不以引文存在代替语义验收。
"""
from __future__ import annotations

import calendar
from collections import defaultdict
from copy import deepcopy
from decimal import Decimal
import re
from typing import Any, Container, Iterable, Mapping, NamedTuple
import unicodedata

from services.extract_schema import Draft202012Validator, FORMAT_CHECKER
from services.parse_result import PAGE_DECORATION_BLOCK_TYPES, VISUAL_BLOCK_TYPES

_MISSING = object()
# The public contract declares these states as an enum; the gateway rejects a response carrying any other value.
TASK_STATES = ("supported", "no_support", "unresolved")
_TASK_STATES = frozenset(TASK_STATES)
_TASK_REASONS = frozenset({"insufficient", "ambiguous", "conflict", "not_read"})
_COVERAGE = frozenset({"full", "partial", "not_read"})
_NON_BODY_TYPES = VISUAL_BLOCK_TYPES | PAGE_DECORATION_BLOCK_TYPES
_TASK_DECIMAL = re.compile(r"(?:(?<![0-9])[+-])?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)")
_ISO_DATE = re.compile(r"(\d{4})-(\d{2})(?:-(\d{2}))?")
_MIN_OVERLAP = 8
_DATE_VALUE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
TASK_MEMBER_SOURCE_KEY = "__from__"
_MEMBER_SOURCE_LIMIT = 5


def task_member_source_array(schema: Mapping[str, Any]) -> bool:
    """Whether this array's object members carry the model-side `__from__` block list.

    Members qualify when they declare properties and none is already a business
    field named `__from__`. Callers only pass outermost arrays: arrays inside
    another array's members never carry the marker.
    """
    kinds = schema.get("type")
    kinds = kinds if isinstance(kinds, list) else [kinds]
    if "array" not in kinds:
        return False
    items = schema.get("items")
    if not isinstance(items, Mapping):
        return False
    properties = items.get("properties")
    return isinstance(properties, Mapping) and TASK_MEMBER_SOURCE_KEY not in properties


def split_task_draft(raw: Any, *, cite_sources: bool = True) -> tuple[Any, dict[str, Any]]:
    """Parse the task draft envelope without reserving any caller field keys.

    With cite_sources=False only ``data`` is required; a stray ``evidence``
    value is accepted and dropped. With sources on, a missing ``evidence`` is an
    empty one: when every field sits in ``__from__`` members there is nothing left
    to write, and models drop the empty object; values without a record still go
    through program location and member sources.
    """
    if not isinstance(raw, dict):
        raise ValueError("Task draft must contain exactly data and evidence")
    if not cite_sources:
        if "data" not in raw or set(raw) - {"data", "evidence"}:
            raise ValueError("Task draft must contain data")
        return deepcopy(raw["data"]), {}
    if "data" not in raw or set(raw) - {"data", "evidence"}:
        raise ValueError("Task draft must contain exactly data and evidence")
    if not isinstance(raw.get("evidence", {}), dict):
        raise ValueError("Task draft evidence must be an object")
    evidence = deepcopy(raw.get("evidence", {}))
    for path, entry in evidence.items():
        if isinstance(entry, list):
            evidence[path] = {
                "state": "supported" if entry else "no_support", "reason": None,
                "supports": [{"block_id": ref} if isinstance(ref, str) else ref for ref in entry],
                "context": [],
            }
    return deepcopy(raw["data"]), evidence


def _pointer(path: str, token: str | int) -> str:
    return f"{path}/{str(token).replace('~', '~0').replace('/', '~1')}"


def _task_fields(schema: Mapping[str, Any], value: Any, path: str = ""):
    properties = schema.get("properties")
    if isinstance(properties, Mapping) and isinstance(value, Mapping):
        for key, node in properties.items():
            if isinstance(node, Mapping):
                yield from _task_fields(node, value.get(key, _MISSING), _pointer(path, key))
        if properties or not path:
            return
    items = schema.get("items")
    if isinstance(items, Mapping) and isinstance(value, list) and value:
        for index, item in enumerate(value):
            yield from _task_fields(items, item, _pointer(path, index))
        return
    yield path, value


CATALOG_KEY = "x-neoflow-catalog-key"
CATALOG_DERIVED = "x-neoflow-catalog-derived"


def _catalog_marker(keyword: str, value: Any) -> Any:
    """目录关键字在字段上的有效标注值：catalog-key 为去首尾空白的列名，catalog-derived 为 True。"""
    if keyword == CATALOG_KEY:
        return value.strip() if isinstance(value, str) and value.strip() else None
    return True if value is True else None


def _catalog_columns(schema: Mapping[str, Any], keyword: str) -> dict[str, Any]:
    """目录关键字标注的字段展示路径 → 标注值；数组下标用 * 表示。"""
    columns: dict[str, Any] = {}

    def visit(node: Any, path: str) -> None:
        if not isinstance(node, Mapping):
            return
        properties = node.get("properties")
        if isinstance(properties, Mapping):
            for key, child in properties.items():
                if isinstance(child, Mapping):
                    visit(child, _pointer(path, key))
            if properties or not path:
                return
        items = node.get("items")
        if isinstance(items, Mapping):
            visit(items, f"{path}/*")
            return
        marker = _catalog_marker(keyword, node.get(keyword))
        if marker is not None:
            columns[path] = marker

    visit(schema, "")
    return columns


def _catalog_leaves(schema: Mapping[str, Any], data: Any, keyword: str):
    """目录关键字标注的叶字段的 (路径, 标注值, 值)，数组展开到每个下标；缺槽不产出。"""
    def visit(node: Any, value: Any, path: str):
        if not isinstance(node, Mapping):
            return
        properties = node.get("properties")
        if isinstance(properties, Mapping) and isinstance(value, Mapping):
            for key, child in properties.items():
                if isinstance(child, Mapping):
                    yield from visit(child, value.get(key, _MISSING), _pointer(path, key))
            if properties or not path:
                return
        items = node.get("items")
        if isinstance(items, Mapping) and isinstance(value, list):
            for index, item in enumerate(value):
                yield from visit(items, item, _pointer(path, index))
            return
        marker = _catalog_marker(keyword, node.get(keyword))
        if marker is not None and value is not _MISSING:
            yield path, marker, value

    yield from visit(schema, data, "")


def catalog_key_columns(schema: Mapping[str, Any]) -> dict[str, str]:
    """catalog-key 字段的展示路径 → 目录列名；数组下标用 * 表示（提示词规则用，ADR-0043）。"""
    return _catalog_columns(schema, CATALOG_KEY)


def catalog_derived_paths(schema: Mapping[str, Any]) -> list[str]:
    """catalog-derived 字段的展示路径；数组下标用 * 表示（提示词规则用，ADR-0043）。"""
    return sorted(_catalog_columns(schema, CATALOG_DERIVED))


def catalog_key_leaves(schema: Mapping[str, Any], data: Any):
    """catalog-key 叶字段的 (路径, 列名, 值)，数组展开到每个下标；缺槽不产出（目录校验用，ADR-0043）。"""
    for path, column, value in _catalog_leaves(schema, data, CATALOG_KEY):
        yield path, column, value


def catalog_derived_leaves(schema: Mapping[str, Any], data: Any):
    """catalog-derived 叶字段的 (路径, 值)，数组展开到每个下标；缺槽不产出（目录校验用，ADR-0043）。"""
    for path, _, value in _catalog_leaves(schema, data, CATALOG_DERIVED):
        yield path, value


def catalog_member_path(schema: Mapping[str, Any], path: str) -> bool:
    """路径是否落在对象数组成员里（最外层对象数组，同 __from__ 的范围）。"""
    node: Any = schema
    for token in path.split("/")[1:]:
        if not isinstance(node, Mapping):
            return False
        key = token.replace("~1", "/").replace("~0", "~")
        properties = node.get("properties")
        if isinstance(properties, Mapping):
            node = properties.get(key)
            continue
        items = node.get("items")
        if isinstance(items, Mapping):
            if task_member_source_array(node):
                return True
            node = items
            continue
        return False
    return False


def split_task_member_sources(
    schema: Mapping[str, Any], data: Any, evidence: Mapping[str, Any],
) -> tuple[Any, dict[str, Any]]:
    """Turn member `__from__` block lists into leaf source records and drop the key.

    Each valued leaf of a member without a record of its own gets a supported
    record over the member's blocks, marked `from_record` so the runner can let
    program location win and treat a failed marker like a model-written source.
    Records sit on leaf paths: dropping sibling null fields must not discard them.
    """
    result = dict(evidence)
    stripped = deepcopy(data)

    def blocks(raw: Any) -> list[str]:
        values = [raw] if isinstance(raw, str) else raw if isinstance(raw, list) else []
        kept: list[str] = []
        for value in values:
            if isinstance(value, str) and value and value not in kept:
                kept.append(value)
                if len(kept) == _MEMBER_SOURCE_LIMIT:
                    break
        return kept

    def visit(node: Any, value: Any, path: str) -> None:
        if not isinstance(node, Mapping):
            return
        kinds = node.get("type")
        kinds = kinds if isinstance(kinds, list) else [kinds]
        if "array" in kinds:
            # Arrays inside array members are not outermost, so their `__from__` is a business field.
            if not task_member_source_array(node) or not isinstance(value, list):
                return
            items = node["items"]
            for index, member in enumerate(value):
                if not isinstance(member, dict):
                    continue
                member_blocks = blocks(member.pop(TASK_MEMBER_SOURCE_KEY, _MISSING))
                if not member_blocks:
                    continue
                member_path = _pointer(path, index)
                for leaf_path, leaf in _task_fields(items, member):
                    leaf_key = f"{member_path}{leaf_path}"
                    if leaf_key in result:
                        continue
                    if leaf is _MISSING or leaf is None or leaf == "" or leaf == []:
                        continue
                    result[leaf_key] = {
                        "state": "supported", "reason": None,
                        "supports": [{"block_id": block_id} for block_id in member_blocks],
                        "context": [], "from_record": True,
                    }
            return
        properties = node.get("properties")
        if isinstance(properties, Mapping) and isinstance(value, Mapping):
            for key, child in properties.items():
                visit(child, value.get(key, _MISSING), _pointer(path, key))

    visit(schema, stripped, "")
    return stripped, result


def _field_coverage(coverage: str | Mapping[str, Any], path: str) -> str:
    if isinstance(coverage, str):
        return coverage if coverage in _COVERAGE else "not_read"
    candidate: Any = coverage
    if isinstance(coverage, Mapping) and "coverage" not in coverage:
        candidate = None
        ancestor = path
        while ancestor:
            candidate = coverage.get(ancestor, coverage.get(ancestor.lstrip("/")))
            if candidate is not None:
                break
            ancestor = ancestor.rsplit("/", 1)[0]
    if isinstance(candidate, Mapping):
        candidate = candidate.get("coverage")
    return candidate if isinstance(candidate, str) and candidate in _COVERAGE else "not_read"


def _quote_span(body: str, quote: str, *, overlap: tuple[int, int] | None = None) -> tuple[int, int] | None:
    offsets = [index for index, char in enumerate(body) if not char.isspace()]
    compact_quote = "".join(char for char in quote if not char.isspace())
    if not compact_quote:
        return None
    compact_body = "".join(body[index] for index in offsets)
    start = compact_body.find(compact_quote)
    while start >= 0:
        span = offsets[start], offsets[start + len(compact_quote) - 1] + 1
        if overlap is None or (span[0] < overlap[1] and span[1] > overlap[0]):
            return span
        start = compact_body.find(compact_quote, start + 1)
    return None


def _adjacent_task_refs(block_id: str, quote: str, visible_blocks: Mapping[str, Any]) -> list[dict]:
    ordered = [(key, block) for key, block in visible_blocks.items()
               if isinstance(block, Mapping) and block.get("type") not in PAGE_DECORATION_BLOCK_TYPES]
    index = next((index for index, (key, _) in enumerate(ordered) if key == block_id), None)
    if index is None:
        return []
    for left, right in ((index - 1, index + 1), (index, index + 2), (index - 1, index + 2)):
        if left < 0 or right > len(ordered):
            continue
        rows = ordered[left:right]
        if any(not isinstance(block.get("type"), str) or block["type"] in _NON_BODY_TYPES
               or not isinstance(block.get("body"), str)
               or type(block.get("page_no")) is not int or block["page_no"] < 1 for _, block in rows):
            continue
        if any(b[1]["page_no"] - a[1]["page_no"] not in (0, 1) for a, b in zip(rows, rows[1:])):
            continue
        starts, position = [], 0
        for _, block in rows:
            starts.append(position)
            position += len(block["body"]) + 1
        anchor = starts[index - left]
        span = _quote_span("\n".join(block["body"] for _, block in rows), quote,
                           overlap=(anchor, anchor + len(rows[index - left][1]["body"])))
        if span is None:
            continue
        refs = []
        for (key, block), start in zip(rows, starts):
            body = block["body"]
            a, b = max(0, span[0] - start), min(len(body), span[1] - start)
            while a < b and body[a].isspace():
                a += 1
            while a < b and body[b - 1].isspace():
                b -= 1
            if a < b:
                refs.append({"block_id": key, "page_no": block["page_no"],
                             "start": a, "end": b, "quote": body[a:b]})
        if any(ref["block_id"] == block_id for ref in refs):
            return refs
    return []


def _same_row_task_refs(block_id: str, row: Any, quote: str, value: str | None,
                        visible_blocks: Mapping[str, Any]) -> list[dict]:
    """Search the other blocks of the same visual row, in visible order, for the quote or value."""
    if not isinstance(row, str):
        return []
    members = [(other_id, other) for other_id, other in visible_blocks.items()
               if other_id != block_id and isinstance(other, Mapping) and other.get("row") == row
               and isinstance(other.get("body"), str) and type(other.get("page_no")) is int and other["page_no"] >= 1]
    for text, find in ((quote, _quote_span), (value, _value_span)):
        for other_id, other in members if text else ():
            span = find(other["body"], text)
            if span is not None:
                return [{"block_id": other_id, "page_no": other["page_no"], "start": span[0], "end": span[1],
                         "quote": other["body"][span[0]:span[1]]}]
    return []


def _clean_value_edges(body: str, start: int, end: int, value: str) -> bool:
    """A located value must not start or end inside a token, number or unit of the block."""
    ascii_token = lambda char: char.isascii() and char.isalnum()
    before, after = body[start - 1:start] if start else "", body[end:end + 1]
    left = not (before and ascii_token(value[0]) and ascii_token(before))
    right = not (after and ascii_token(value[-1]) and ascii_token(after))
    if value[0] in "0123456789" and before:
        left = left and before not in "+-" and not (
            before == "." and start > 1 and body[start - 2] in "0123456789")
    if value[-1] in "0123456789" and after == "." and body[end + 1:end + 2].isdigit():
        right = False
    suffix = body[end:].lstrip()
    if ascii_token(value[-1]) and (
        (after and after.isnumeric()) or (suffix and suffix[0] in "/^_⁺⁻·×")
    ):
        right = False
    return left and right


def _string_value_span(body: str, value: str) -> tuple[int, int] | None:
    if not value:
        return None
    start = body.find(value)
    while start >= 0:
        end = start + len(value)
        if _clean_value_edges(body, start, end, value):
            return start, end
        start = body.find(value, start + 1)
    return None


def _date_value_span(body: str, value: str) -> tuple[int, int] | None:
    """Locate an ISO date value written in another common form, at the value's own precision."""
    match = _ISO_DATE.fullmatch(value)
    if match is None or not 1 <= int(match.group(2)) <= 12:
        return None
    year, month = int(match.group(1)), int(match.group(2))
    patterns = (_full_date_patterns(year, month, int(match.group(3))) if match.group(3)
                else _year_month_patterns(year, month))
    for pattern in patterns:
        found = re.search(pattern, body, re.IGNORECASE)
        if found:
            return found.span()
    return None


def _spaced_value_span(body: str, value: str) -> tuple[int, int] | None:
    """Locate a string value whose whitespace differs from the block; a long value may run across the block edge."""
    offsets = [index for index, char in enumerate(body) if not char.isspace()]
    compact_body = "".join(body[index] for index in offsets)
    compact_value = "".join(char for char in value if not char.isspace())
    if not compact_value or not compact_body:
        return None
    start = compact_body.find(compact_value)
    while start >= 0:
        span = offsets[start], offsets[start + len(compact_value) - 1] + 1
        if _clean_value_edges(body, *span, compact_value):
            return span
        start = compact_body.find(compact_value, start + 1)
    if len(compact_value) < _MIN_OVERLAP or len(compact_body) < _MIN_OVERLAP:
        return None
    if compact_body in compact_value:
        return offsets[0], offsets[-1] + 1
    head, tail = compact_value[:_MIN_OVERLAP], compact_value[-_MIN_OVERLAP:]
    start = compact_body.find(head)
    while start >= 0:
        if compact_value.startswith(compact_body[start:]):
            return offsets[start], offsets[-1] + 1
        start = compact_body.find(head, start + 1)
    start = compact_body.find(tail)
    while start >= 0:
        stop = start + _MIN_OVERLAP
        if compact_value.endswith(compact_body[:stop]):
            return offsets[0], offsets[stop - 1] + 1
        start = compact_body.find(tail, start + 1)
    return None


def _value_span(body: str, value: str) -> tuple[int, int] | None:
    """Locate a string field value inside its cited block when the model gave no usable quote.

    A single non-ASCII character (是 inside 是否) cannot be placed by its text alone, so it stays block-wide.
    """
    compact = "".join(value.split())
    if len(compact) == 1 and not compact.isascii():
        return None
    return _string_value_span(body, value) or _date_value_span(body, value) or _spaced_value_span(body, value)


def locate_task_value(entry: Mapping[str, Any], value: str, visible_blocks: Mapping[str, Any]) -> dict[str, Any]:
    """Re-locate block-granularity supports after the platform changed a value (e.g. a date cut to its precision)."""
    supports = []
    for ref in entry.get("supports") or []:
        block = visible_blocks.get(ref.get("block_id"))
        body = block.get("body") if isinstance(block, Mapping) else None
        span = _value_span(body, value) if ref.get("granularity") == "block" and isinstance(body, str) else None
        supports.append(ref if span is None else {"block_id": ref["block_id"], "page_no": ref["page_no"],
                                                  "start": span[0], "end": span[1], "quote": body[span[0]:span[1]]})
    return {**entry, "supports": supports}


def _locate_normalize(text: str) -> tuple[str, list[int]]:
    """Fold a string for program location and map each kept char back to its source offset.

    Per char: NFKC, casefold, drop whitespace. Unicode punctuation (P*) is dropped
    except %, /, a . between two digits and a - that signs the number after it
    (nothing alphanumeric before it); symbols (S*) are kept so comparison marks,
    decimal points and percent signs stay distinct.
    """
    chars: list[str] = []
    offsets: list[int] = []
    for index, raw in enumerate(text):
        for char in unicodedata.normalize("NFKC", raw).casefold():
            if char.isspace():
                continue
            if unicodedata.category(char).startswith("P"):
                if char in ("%", "/"):
                    pass
                elif char == "." and 0 < index < len(text) - 1 \
                        and text[index - 1].isdigit() and text[index + 1].isdigit():
                    pass
                elif char == "-" and text[index + 1:index + 2].isdigit() \
                        and not text[index - 1:index].isalnum():
                    pass
                else:
                    continue
            chars.append(char)
            offsets.append(index)
    return "".join(chars), offsets


def _locate_ascii_word(char: str) -> bool:
    return char.isascii() and char.isalnum()


def _locate_edges_ok(text: str, norm: str, start: int, refs: list[tuple[str, int, int]],
                     bodies: Mapping[str, str]) -> bool:
    """A located span must not cut an English word or a number in half.

    The word boundary is only enforced where the source is contiguous: dropped
    whitespace or punctuation between the span and its neighbor keeps that side
    safe, and CJK has no word boundary to cut. Numbers are checked against the
    source text, so 234 is not found inside 1,234 nor 15 inside 15.5.
    """
    end = start + len(norm)
    for at, char in ((start, norm[0]), (end - 1, norm[-1])):
        if not char.isdigit():
            continue
        block_id, _, offset = refs[at]
        body = bodies[block_id]
        left = offset
        while left and body[left - 1] in "0123456789.,":
            left -= 1
        for token in _LOCATE_NUMBER.finditer(body[left:offset + 24]):
            first, last = left + token.start(), left + token.end() - 1
            if (body[first] == "." and body[first - 1:first].isdigit()) or (
                    body[last + 1:last + 2] == "." and body[last + 2:last + 3].isdigit()):
                continue  # 2017.12.31 and 5.1.2 are parts in sequence, not one number
            if body[first] == "." and body[first - 1:first].isalpha():
                first += 1  # NO.142081: after a letter the dot is an abbreviation period
            if body[first] in "+-":
                first += 1
            if first <= offset <= last and offset != (first if at == start else last):
                return False
    if start and refs[start][2] == refs[start - 1][2] + 1 \
            and _locate_ascii_word(norm[0]) and _locate_ascii_word(text[start - 1]):
        return False
    if end < len(text) and refs[end][2] == refs[end - 1][2] + 1 \
            and _locate_ascii_word(norm[-1]) and _locate_ascii_word(text[end]):
        return False
    return True


_LOCATE_NUMBER = re.compile(r"(?<![0-9])[+-]?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+)(?![0-9])")


def _locate_number_edges_ok(text: str, start: int, end: int) -> bool:
    """A number token must not be part of a longer number or a decimal point pair (12 inside 12.5)."""
    before = text[start - 1] if start else ""
    after = text[end] if end < len(text) else ""
    if before.isdigit() or (before == "." and start > 1 and text[start - 2].isdigit()):
        return False
    if after.isdigit() or (after == "." and end + 1 < len(text) and text[end + 1].isdigit()):
        return False
    return True


def _locate_lines(visible_blocks: Mapping[str, Any]) -> tuple[list[dict], list[dict], dict[str, str]]:
    """Split consumed block bodies into lines; decoration lines are indexed apart and used only as fallback."""
    body_lines: list[dict] = []
    decoration_lines: list[dict] = []
    bodies: dict[str, str] = {}
    for block_id, block in visible_blocks.items():
        if not isinstance(block, Mapping):
            continue
        page_no, block_type, body = block.get("page_no"), block.get("type"), block.get("body")
        if type(page_no) is not int or page_no < 1 or not isinstance(body, str) \
                or not isinstance(block_type, str):
            continue
        bodies[block_id] = body
        row = block.get("row")
        row = row if isinstance(row, str) else None
        lines = decoration_lines if block_type in PAGE_DECORATION_BLOCK_TYPES else body_lines
        position = 0
        for raw in body.split("\n"):
            norm, offsets = _locate_normalize(raw)
            if norm:
                lines.append({"block_id": block_id, "page_no": page_no, "line_start": position,
                              "raw": raw, "norm": norm, "offsets": offsets, "row": row})
            position += len(raw) + 1
    return body_lines, decoration_lines, bodies


def _locate_global_index(lines: list[dict], first_line: int = 0
                         ) -> tuple[str, list[int], list[tuple[str, int, int]]]:
    """Concatenate normalized lines so a long value can span adjacent blocks; lines are numbered from ``first_line``."""
    chars: list[str] = []
    line_ids: list[int] = []
    refs: list[tuple[str, int, int]] = []
    for line_no, item in enumerate(lines, first_line):
        line_no = item.get("line_no", line_no)
        for offset, char in zip(item["offsets"], item["norm"]):
            chars.append(char)
            line_ids.append(line_no)
            refs.append((item["block_id"], item["page_no"], item["line_start"] + offset))
    return "".join(chars), line_ids, refs


def _locate_number_sign(nfc_line: str, start: int) -> bool:
    """A minus sign directly before a number token, with only whitespace or currency symbols in between."""
    index = start
    while index and (nfc_line[index - 1].isspace() or unicodedata.category(nfc_line[index - 1]) == "Sc"):
        index -= 1
    return nfc_line[index - 1:index] == "-" and not (
        index >= 2 and nfc_line[index - 2:index - 1].isalnum())


def _locate_number_parens(nfc_line: str, start: int, end: int) -> bool:
    """A number token wrapped in parentheses, with only whitespace or currency symbols inside."""
    index = start
    while index and (nfc_line[index - 1].isspace() or unicodedata.category(nfc_line[index - 1]) == "Sc"):
        index -= 1
    if nfc_line[index - 1:index] != "(":
        return False
    index = end
    while index < len(nfc_line) and (nfc_line[index].isspace() or unicodedata.category(nfc_line[index]) == "Sc"):
        index += 1
    return nfc_line[index:index + 1] == ")"


def _locate_number_index(lines: list[dict], first_line: int = 0) -> dict[Decimal, list[tuple[int, int, int]]]:
    """Index number tokens (thousand separators, leading sign, decimals) by Decimal value.

    A minus sign may sit on the far side of a currency symbol ("- $ 936", "-$936"), and a
    parenthesized token negates the value too ("($936.00)", "(936)"). A dot after a letter is
    an abbreviation period, not a decimal point: NO.142081 indexes 142081, never 0.142081.
    """
    index: dict[Decimal, list[tuple[int, int, int]]] = defaultdict(list)
    for line_no, item in enumerate(lines, first_line):
        nfc_chars: list[str] = []
        nfc_offsets: list[int] = []
        for offset, raw in enumerate(item["raw"]):
            for char in unicodedata.normalize("NFKC", raw):
                nfc_chars.append(char)
                nfc_offsets.append(offset)
        nfc_line = "".join(nfc_chars)
        for match in _LOCATE_NUMBER.finditer(nfc_line):
            start, end = match.span()
            if not _locate_number_edges_ok(nfc_line, start, end):
                continue
            span = (line_no, nfc_offsets[start], nfc_offsets[end - 1] + 1)
            token = match.group()
            if nfc_line[start] == "." and nfc_line[start - 1:start].isalpha():
                index[Decimal(token[1:].replace(",", ""))].append(
                    (line_no, nfc_offsets[start + 1], nfc_offsets[end - 1] + 1))
                continue
            magnitude = token.replace(",", "")
            if token[0] in "+-":
                index[Decimal(magnitude)].append(span)
                continue
            index[Decimal(magnitude)].append(span)
            if _locate_number_sign(nfc_line, start) or _locate_number_parens(nfc_line, start, end):
                index[Decimal("-" + magnitude)].append(span)
    return index


_GLUED_MIN = 6
_GLUED_DATE = re.compile(r"\d{1,2}/\d{1,2}/\d{4}|\d{4}/\d{1,2}/\d{1,2}")
_GLUED_CODE = re.compile(r"(?=.*\d)[0-9a-z]{8,}")


def _locate_glued_ok(text: str, norm: str, start: int, refs: list[tuple[str, int, int]],
                     bodies: Mapping[str, str]) -> bool:
    """Scans drop the gap between neighboring values; tell that apart from half of a longer word or number.

    Letters may touch a digit or a change of case (IncPO, 1299Gainesville), so compliant is not
    found inside noncompliant. Digits may touch digits only when the value is a whole date or a
    long code the source writes without separators, so 1.5mg/kg is not found inside 11.5mg/kg.
    """
    end = start + len(norm)
    unbroken = refs[start][0] == refs[end - 1][0] and refs[end - 1][2] - refs[start][2] == len(norm) - 1
    whole = unbroken and bool(_GLUED_DATE.fullmatch(norm) or _GLUED_CODE.fullmatch(norm))
    for inner, outer in ((start, start - 1), (end - 1, end)):
        if not 0 <= outer < len(text) or refs[inner][0] != refs[outer][0]:
            continue
        body = bodies[refs[inner][0]]
        left, right = sorted((refs[inner][2], refs[outer][2]))
        if norm[inner - start].isdigit() and text[outer].isdigit():
            if not whole and not any(char.isspace() for char in body[left + 1:right]):
                return False
        elif right == left + 1 and _locate_ascii_word(text[inner]) and _locate_ascii_word(text[outer]) \
                and text[inner].isalpha() and text[outer].isalpha() \
                and not (body[left].islower() and body[right].isupper()):
            return False
    return True


def _locate_number_prefix_index(lines: list[dict], first_line: int = 0
                                ) -> dict[Decimal, list[tuple[int, int, int]]]:
    """Index decimal prefixes of unsigned tokens, for scan lines that glue a number to its neighbor.

    "35.0000268648102" writes shares "35.0000" right before the CUSIP: a value equal to any
    decimal prefix of the token (35.0, 35.00, ...) matches at the prefix's own span. The digits
    left over must be long enough to be a neighboring value, so 15.5 is not found inside 15.55,
    and integers never contribute prefixes, so 2 is not found inside 2012.
    """
    index: dict[Decimal, list[tuple[int, int, int]]] = defaultdict(list)
    for line_no, item in enumerate(lines, first_line):
        nfc_chars: list[str] = []
        nfc_offsets: list[int] = []
        for offset, raw in enumerate(item["raw"]):
            for char in unicodedata.normalize("NFKC", raw):
                nfc_chars.append(char)
                nfc_offsets.append(offset)
        nfc_line = "".join(nfc_chars)
        for match in _LOCATE_NUMBER.finditer(nfc_line):
            start, end = match.span()
            if not _locate_number_edges_ok(nfc_line, start, end):
                continue
            token = match.group()
            if "." not in token or token[0] in "+-" \
                    or (nfc_line[start] == "." and nfc_line[start - 1:start].isalpha()):
                continue
            integer, fraction = token.split(".", 1)
            for kept in range(1, len(fraction) - _GLUED_MIN + 1):
                digits = f"{integer.replace(',', '')}.{fraction[:kept]}"
                prefix_end = nfc_offsets[start + len(integer) + 1 + kept - 1] + 1
                index[Decimal(digits)].append((line_no, nfc_offsets[start], prefix_end))
    return index


class _LocatedHit(NamedTuple):
    lines: tuple[int, ...]
    supports: tuple[dict, ...]


def _located_hit_from_span(start: int, end: int, line_ids: list[int], refs: list[tuple[str, int, int]],
                           bodies: dict[str, str]) -> _LocatedHit:
    """Split a global span into one support per covered block, each an exact body slice."""
    covered: list[int] = []
    spans: dict[str, list] = {}
    for index in range(start, end):
        line_no = line_ids[index]
        if not covered or covered[-1] != line_no:
            covered.append(line_no)
        block_id, page_no, offset = refs[index]
        span = spans.setdefault(block_id, [offset, offset, page_no])
        span[0] = min(span[0], offset)
        span[1] = max(span[1], offset)
    supports = tuple({"block_id": block_id, "page_no": span[2], "start": span[0], "end": span[1] + 1,
                      "quote": bodies[block_id][span[0]:span[1] + 1]}
                     for block_id, span in spans.items())
    return _LocatedHit(tuple(covered), supports)


def _located_single_line_hit(start: int, end: int, line_ids: list[int], refs: list[tuple[str, int, int]],
                             bodies: dict[str, str]) -> _LocatedHit:
    """Fast path for a hit inside one line: refs already carry absolute body offsets."""
    block_id, page_no, offset = refs[start]
    return _LocatedHit((line_ids[start],), ({"block_id": block_id, "page_no": page_no,
                                             "start": offset, "end": refs[end - 1][2] + 1,
                                             "quote": bodies[block_id][offset:refs[end - 1][2] + 1]},))


def _located_hits_and_lines(by_line: dict[int, _LocatedHit], total: int
                            ) -> tuple[list[_LocatedHit], dict[int, _LocatedHit], int]:
    hits = [by_line[line] for line in sorted(by_line)]
    return hits, by_line, total


def _locate_string_hits(norm: str, text: str, line_ids: list[int], refs: list[tuple[str, int, int]],
                        bodies: dict[str, str], *, cross_lines: bool, loose: bool = False
                        ) -> tuple[list[_LocatedHit], dict[int, _LocatedHit], int]:
    """Find folded-value occurrences; one representative hit per line is enough for voting.

    ``loose`` accepts edges glued to a neighboring value: it is the second tier for values of at
    least six folded characters whose clean search found nothing. Shorter values stay strict.
    """
    by_line: dict[int, _LocatedHit] = {}
    total = 0
    start = text.find(norm)
    while start >= 0:
        end = start + len(norm)
        if (cross_lines or line_ids[start] == line_ids[end - 1]) \
                and (_locate_glued_ok if loose else _locate_edges_ok)(text, norm, start, refs, bodies):
            total += 1
            if line_ids[start] == line_ids[end - 1]:
                by_line.setdefault(line_ids[start], _located_single_line_hit(start, end, line_ids, refs, bodies))
            else:
                by_line.setdefault(line_ids[start], _located_hit_from_span(start, end, line_ids, refs, bodies))
        start = text.find(norm, start + 1)
    return _located_hits_and_lines(by_line, total)


def _locate_number_hits(value: int | float | Decimal, index: dict[Decimal, list[tuple[int, int, int]]],
                        lines: list[dict], bodies: dict[str, str]
                        ) -> tuple[list[_LocatedHit], dict[int, _LocatedHit], int]:
    by_line: dict[int, _LocatedHit] = {}
    total = 0
    for line_no, start, end in index.get(Decimal(str(value)), ()):
        total += 1
        if line_no in by_line:
            continue
        item = lines[line_no]
        by_line[line_no] = _LocatedHit((line_no,), ({"block_id": item["block_id"], "page_no": item["page_no"],
                                                    "start": item["line_start"] + start,
                                                    "end": item["line_start"] + end,
                                                    "quote": item["raw"][start:end]},))
    return _located_hits_and_lines(by_line, total)


def _locate_date_hits(value: str, norm: str, text: str, line_ids: list[int],
                      refs: list[tuple[str, int, int]], bodies: dict[str, str],
                      lines: list[dict], first_line: int = 0
                      ) -> tuple[list[_LocatedHit], dict[int, _LocatedHit], int]:
    """An ISO date first tries the folded text; other common forms run per line filtered by year.

    A full date the source writes only to the month is located at that month;
    ``task_date_precision`` then returns it at the precision of the source.
    """
    hits, by_line, total = _locate_string_hits(norm, text, line_ids, refs, bodies, cross_lines=False)
    if not hits and len(norm) >= 6:
        hits, by_line, total = _locate_string_hits(norm, text, line_ids, refs, bodies,
                                                   cross_lines=False, loose=True)
    if hits:
        return hits, by_line, total
    match = _ISO_DATE.fullmatch(value)
    if match is None or not 1 <= int(match.group(2)) <= 12:
        return [], {}, 0
    dated = [(line_no, item) for line_no, item in enumerate(lines, first_line) if match.group(1) in item["raw"]]
    for wanted in dict.fromkeys((value, value[:7])):
        for line_no, item in dated:
            span = _date_value_span(item["raw"], wanted)
            if span is not None:
                total += 1
                by_line.setdefault(line_no, _LocatedHit((line_no,), (
                    {"block_id": item["block_id"], "page_no": item["page_no"],
                     "start": item["line_start"] + span[0], "end": item["line_start"] + span[1],
                     "quote": item["raw"][span[0]:span[1]]},)))
        if by_line:
            break
    return _located_hits_and_lines(by_line, total)


def _locate_value_words(value: str) -> list[str]:
    """Split a value into words: whitespace and punctuation separate; a run of CJK stays one
    word, and a . or , between two digits belongs to its number (52.217-7 is not three words)."""
    words: list[str] = []
    buffer: list[str] = []
    value = unicodedata.normalize("NFKC", value)  # … and ℃ expand to several characters
    for index, char in enumerate(value):
        separator = char.isspace() or unicodedata.category(char).startswith("P")
        if char in ".," and 0 < index < len(value) - 1 \
                and value[index - 1].isdigit() and value[index + 1].isdigit():
            separator = False
        if separator:
            if buffer:
                words.append("".join(buffer))
                buffer = []
            continue
        buffer.append(char)
    if buffer:
        words.append("".join(buffer))
    folded = []
    for word in words:
        norm, _ = _locate_normalize(word)
        if norm:
            folded.append(norm)
    return folded


def _locate_word_hits(value: str, lines: list[dict], bodies: dict[str, str]
                      ) -> tuple[list[_LocatedHit], dict[int, _LocatedHit], int]:
    """Last resort for a copied value that has words in between: every word of the value must
    appear, in order, inside one block, and the span from the first word to the last must not
    exceed twice the value length. Fewer than three words stay out; the quote runs from the
    first word to the last.
    """
    words = _locate_value_words(value)
    if len(words) < 3:
        return [], {}, 0
    limit = 2 * len(value)
    by_line: dict[int, _LocatedHit] = {}
    total = 0
    block_id = None
    block_lines: list[dict] = []
    for item in [*lines, None]:
        if item is not None and (block_id is None or item["block_id"] == block_id):
            block_id = item["block_id"]
            block_lines.append(item)
            continue
        if block_lines:
            block_text, block_ids, block_refs = _locate_global_index(block_lines)
            position, first_start, span_end, found_all = 0, None, None, False
            for word in words:
                found = block_text.find(word, position)
                while found >= 0 and not _locate_edges_ok(block_text, word, found, block_refs, bodies):
                    found = block_text.find(word, found + 1)
                if found < 0:
                    break
                if first_start is None:
                    first_start = found
                position = found + len(word)
                span_end = position
            else:
                found_all = True
            if found_all and first_start is not None and span_end is not None \
                    and span_end - first_start <= limit:
                total += 1
                by_line.setdefault(block_ids[first_start],
                                   _located_hit_from_span(first_start, span_end, block_ids, block_refs, bodies))
        if item is None:
            break
        block_id, block_lines = item["block_id"], [item]
    return _located_hits_and_lines(by_line, total)


def _locate_split_segments(value: str) -> list[tuple[str, str]] | None:
    """Split a value assembled from several source passages on ；, ; or newlines. A segment below
    four folded characters is too short to certify, so such a value is not located at all."""
    segments = [(segment, _locate_normalize(segment)[0]) for segment in re.split(r"[；;\n]", value)]
    segments = [(segment, norm) for segment, norm in segments if norm]
    if len(segments) < 2 or any(len(norm) < 4 for _, norm in segments):
        return None
    return segments


def _locate_leaf_record(path: str) -> str | None:
    """The nearest indexed ancestor is the record: /a/0/b/2/c and /a/0/b/2/c/d belong to /a/0/b/2, /tags/3 to /tags."""
    tokens = path.split("/")
    if tokens[-1].isdigit():
        return "/".join(tokens[:-1]) or None
    for last in range(len(tokens) - 1, 0, -1):
        if tokens[last].isdigit():
            return "/".join(tokens[:last + 1])
    return None


def _locate_record_sort_key(path: str):
    return tuple((0, int(token)) if token.isdigit() else (1, token) for token in path.split("/")[1:])


def _locate_field_names(schema: Mapping[str, Any], path: str) -> list[str]:
    """Normalized names a leaf may carry in the source line: its key (underscores as spaces) and description."""
    chain = _schema_chain(schema, path)
    node = chain[-1] if chain else None
    key = path.rsplit("/", 1)[-1].replace("~1", "/").replace("~0", "~").replace("_", " ")
    names = []
    for name in (key, str((node or {}).get("description") or "")):
        norm, _ = _locate_normalize(name)
        if norm:
            names.append(norm)
    return names


def _locate_mentions_name(hit: _LocatedHit, names: list[str], lines: list[dict]) -> bool:
    if not names:
        return False
    first = hit.lines[0]
    for line_no in (first, first - 1):
        if 0 <= line_no < len(lines):
            norm = lines[line_no]["norm"]
            if any(name in norm for name in names):
                return True
    return False


def _locate_entry(hit: _LocatedHit) -> dict[str, Any]:
    return {"state": "supported", "reason": None, "supports": list(hit.supports), "context": []}


def _locate_block_entry(block_id: str, page_no: int, bodies: dict[str, str]) -> dict[str, Any]:
    """Whole-block reference: the block is certain, the exact occurrence inside it is not."""
    body = bodies[block_id]
    return {"state": "supported", "reason": None, "supports": [{
        "block_id": block_id, "page_no": page_no, "start": 0, "end": len(body),
        "quote": body, "granularity": "block"}], "context": []}


def _locate_single(value: Any, hits: list[_LocatedHit], short: bool, total: int, names: list[str],
                   lines: list[dict], bodies: dict[str, str]) -> dict[str, Any] | None:
    """Pick one hit for a leaf outside arrays: one hit always wins; repeated short values need a
    field name nearby, or, when every hit stays in one block, keep the whole block."""
    if not hits:
        return None
    if total == 1:
        return _locate_entry(hits[0])
    if short:
        named = [hit for hit in hits if _locate_mentions_name(hit, names, lines)]
        if named:
            return _locate_entry(named[0])
        blocks = {support["block_id"] for hit in hits for support in hit.supports}
        if len(blocks) == 1:
            return _locate_block_entry(next(iter(blocks)), hits[0].supports[0]["page_no"], bodies)
        return None
    corroborated = [hit for hit in hits if _locate_mentions_name(hit, names, lines)]
    return _locate_entry((corroborated or hits)[0])


_RECORD_CANDIDATES = 10
_RECORD_VOTE = 1_000_000  # whole numbers, so equal totals compare equal


def _locate_record_votes(fields: list[tuple[str, Any, dict[int, _LocatedHit], frozenset, bool, int]]
                         ) -> dict[int, int]:
    votes: dict[int, int] = defaultdict(int)
    for _, _, _, covered, _, _ in fields:
        for line in covered:
            votes[line] += _RECORD_VOTE // len(covered)
    return votes


def _locate_record_fields(fields: list[tuple[str, Any, dict[int, _LocatedHit], frozenset, bool, int]],
                          record_line: int, all_lines: list[dict], bodies: dict[str, str]
                          ) -> dict[str, dict[str, Any] | None]:
    """Assign each member its hit closest to the record line; a short value found only in the
    record's block (not on the line itself) keeps the whole block."""
    record_item = all_lines[record_line]
    located: dict[str, dict[str, Any] | None] = {}
    for path, value, by_line, covered, short, total in fields:
        if not by_line:
            continue
        if total == 1:
            located[path] = _locate_entry(next(iter(by_line.values())))
            continue
        if short:
            row = record_item.get("row")
            same_row = ([by_line[line] for line in sorted(by_line)
                         if all_lines[line].get("row") == row] if isinstance(row, str) else [])
            if same_row:
                located[path] = _locate_entry(
                    min(same_row, key=lambda hit: min(abs(line - record_line) for line in hit.lines)))
                continue
            candidates = [by_line[line] for line in (record_line - 1, record_line, record_line + 1)
                          if line in by_line]
            if candidates:
                located[path] = _locate_entry(
                    min(candidates, key=lambda hit: min(abs(line - record_line) for line in hit.lines)))
                continue
            same_block = [hit for hit in by_line.values()
                          if all(support["block_id"] == record_item["block_id"] for support in hit.supports)]
            if same_block:
                located[path] = _locate_block_entry(
                    record_item["block_id"], record_item["page_no"], bodies)
            continue
        located[path] = _locate_entry(
            min(by_line.values(), key=lambda hit: min(abs(line - record_line) for line in hit.lines)))
    return located


def _locate_record_chain(
    chain: list[tuple[str, list[tuple[str, Any, dict[int, _LocatedHit], frozenset, bool, int]]]],
    all_lines: list[dict], bodies: dict[str, str],
) -> tuple[dict[str, dict[str, Any] | None], dict[str, int]]:
    """Place the records of one array together: each keeps its highest-vote candidate lines, and
    dynamic programming picks the path with the largest total vote. Records usually follow the
    source, so moving backward costs one full vote; equal totals prefer the path whose records
    sit closest to the line after the previous record, then the earlier line.
    """
    placed = []
    for record, fields in chain:
        votes = _locate_record_votes(fields)
        if votes:
            lines = sorted(votes, key=lambda line: (-votes[line], line))[:_RECORD_CANDIDATES]
            placed.append((record, fields, {line: votes[line] for line in lines}))
    # line -> (total vote, minus the distance from the expected lines, previous line)
    steps: list[dict[int, tuple[int, int, int | None]]] = []
    for _, _, votes in placed:
        if not steps:
            steps.append({line: (vote, 0, None) for line, vote in votes.items()})
            continue
        steps.append({line: max(
            (total + vote - (_RECORD_VOTE if line < previous else 0),
             near - abs(line - previous - 1), previous)
            for previous, (total, near, _) in steps[-1].items()) for line, vote in votes.items()})
    located: dict[str, dict[str, Any] | None] = {}
    record_lines: dict[str, int] = {}
    line = max(steps[-1], key=lambda item: (*steps[-1][item][:2], -item)) if steps else None
    for (record, fields, _), states in zip(reversed(placed), reversed(steps)):
        record_lines[record] = line
        located.update(_locate_record_fields(fields, line, all_lines, bodies))
        line = states[line][2]
    return located, record_lines


def locate_task_evidence(schema: Mapping[str, Any], data: Any, evidence: Mapping[str, Any],
                         visible_blocks: Mapping[str, Any]) -> dict[str, Any]:
    """Fill source records for leaf values the model did not cite.

    Values copied from the source (strings, numbers, dates) are located back into
    the read blocks by the program; judged, classified, converted or merged values
    are not. Missing, null, empty-string and empty-array leaves get a no_support
    record; booleans are left to the model. Existing records are kept as they are.
    Search is per line; long values may span adjacent blocks. A hit must not cut
    an English word or number, and repeated short values need a unique anchor:
    the voting line of their array record, the field name on the line itself, or,
    when every hit stays in one block, the whole block. Array records are assigned
    lines together, in source order unless the votes justify a backward move.
    """
    result: dict[str, Any] = dict(evidence) if isinstance(evidence, Mapping) else {}
    body_lines, decoration_lines, bodies = _locate_lines(visible_blocks)
    body_text, body_ids, body_refs = _locate_global_index(body_lines)
    decoration_text, decoration_ids, decoration_refs = _locate_global_index(decoration_lines, len(body_lines))
    body_numbers = _locate_number_index(body_lines)
    decoration_numbers = _locate_number_index(decoration_lines, len(body_lines))
    prefix_numbers = _locate_number_prefix_index(body_lines)
    no_support = {"state": "no_support", "reason": None, "supports": [], "context": []}
    all_lines = [*body_lines, *decoration_lines]
    for line_no, item in enumerate(all_lines):
        item["line_no"] = line_no

    # Values repeat across leaves (a table column), so share each folded value's hits and covered lines.
    string_cache: dict[str, tuple[list[_LocatedHit], dict[int, _LocatedHit], frozenset, bool, int]] = {}
    number_cache: dict[Decimal, tuple[list[_LocatedHit], dict[int, _LocatedHit], frozenset, bool, int]] = {}

    def string_hits(value: str, norm: str):
        cross_lines = len(norm) >= _MIN_OVERLAP
        if _ISO_DATE.fullmatch(value):
            hits, by_line, total = _locate_date_hits(
                value, norm, body_text, body_ids, body_refs, bodies, body_lines)
            if not hits:
                hits, by_line, total = _locate_date_hits(
                    value, norm, decoration_text, decoration_ids, decoration_refs, bodies,
                    decoration_lines, len(body_lines))
            return hits, by_line, total
        # First tier: clean boundaries. Second tier: values of at least six folded
        # characters may sit glued to letters or digits of a broken scan line.
        hits, by_line, total = _locate_string_hits(
            norm, body_text, body_ids, body_refs, bodies, cross_lines=cross_lines)
        if not hits:
            hits, by_line, total = _locate_string_hits(
                norm, decoration_text, decoration_ids, decoration_refs, bodies, cross_lines=cross_lines)
        if not hits and len(norm) >= 6:
            hits, by_line, total = _locate_string_hits(
                norm, body_text, body_ids, body_refs, bodies, cross_lines=cross_lines, loose=True)
            if not hits:
                hits, by_line, total = _locate_string_hits(
                    norm, decoration_text, decoration_ids, decoration_refs, bodies,
                    cross_lines=cross_lines, loose=True)
        return hits, by_line, total

    def string_lookup(value: str, norm: str):
        cached = string_cache.get(norm)
        if cached is None:
            hits, by_line, total = string_hits(value, norm)
            if not hits:
                hits, by_line, total = _locate_word_hits(value, body_lines, bodies)
                if not hits:
                    hits, by_line, total = _locate_word_hits(value, decoration_lines, bodies)
            covered = frozenset(line for hit in hits for line in hit.lines)
            cached = (hits, by_line, covered, len(norm) <= 2, total)
            string_cache[norm] = cached
        return cached

    def number_lookup(value: int | float | Decimal):
        key = Decimal(str(value))
        cached = number_cache.get(key)
        if cached is None:
            hits, by_line, total = _locate_number_hits(value, body_numbers, all_lines, bodies)
            if not hits:
                hits, by_line, total = _locate_number_hits(value, decoration_numbers, all_lines, bodies)
            if not hits:
                hits, by_line, total = _locate_number_hits(value, prefix_numbers, all_lines, bodies)
            covered = frozenset(line for hit in hits for line in hit.lines)
            cached = (hits, by_line, covered, isinstance(value, int) and abs(value) < 100, total)
            number_cache[key] = cached
        return cached

    records: dict[str, list[tuple[str, Any, dict[int, _LocatedHit], frozenset, bool, int]]] = {}
    symbol_leaves: list[tuple[str, str]] = []
    for path, value in _task_fields(schema, data):
        if path in result:
            continue
        if value is None or value is _MISSING or value == "" or value == []:
            result[path] = dict(no_support)
            continue
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float, Decimal)):
            hits, by_line, covered, short, total = number_lookup(value)
        elif isinstance(value, str):
            norm, _ = _locate_normalize(value)
            if not norm:
                symbol_leaves.append((path, value))
                continue
            hits, by_line, covered, short, total = string_lookup(value, norm)
        else:
            continue
        record = _locate_leaf_record(path)
        if record is not None:
            records.setdefault(record, []).append((path, value, by_line, covered, short, total))
        else:
            entry = _locate_single(value, hits, short, total, _locate_field_names(schema, path),
                                   all_lines, bodies)
            if entry is not None:
                result[path] = entry

    # A symbol-only leaf (like *) belongs to the deepest ancestor that is a located record,
    # e.g. /holdings/1/marks/0 rides on the /holdings/1 row.
    symbol_records: dict[str, list[tuple[str, str]]] = {}
    for path, value in symbol_leaves:
        ancestor = path.rsplit("/", 1)[0]
        while ancestor and ancestor not in records:
            ancestor = ancestor.rsplit("/", 1)[0]
        if ancestor:
            symbol_records.setdefault(ancestor, []).append((path, value))

    arrays: dict[str, list[str]] = defaultdict(list)
    for record in records:
        array, _, index = record.rpartition("/")
        arrays[array if index.isdigit() else record].append(record)  # a list of plain values is one record
    record_lines: dict[str, int] = {}
    for members in arrays.values():
        members.sort(key=_locate_record_sort_key)
        located, lines = _locate_record_chain([(record, records[record]) for record in members],
                                              all_lines, bodies)
        for path, entry in located.items():
            if entry is not None:
                result[path] = entry
        record_lines.update(lines)

    # Symbol-only values (like *) fold to nothing: find them by their raw text on the record's line.
    for record, entries in symbol_records.items():
        line = record_lines.get(record)
        if line is None:
            continue
        item = all_lines[line]
        for path, value in entries:
            offset = item["raw"].find(value)
            if offset < 0:
                continue
            result[path] = {"state": "supported", "reason": None, "supports": [{
                "block_id": item["block_id"], "page_no": item["page_no"],
                "start": item["line_start"] + offset, "end": item["line_start"] + offset + len(value),
                "quote": item["raw"][offset:offset + len(value)]}], "context": []}

    # A value assembled from several source passages keeps one support per passage.
    for path, value in _task_fields(schema, data):
        if path in result or not isinstance(value, str):
            continue
        segments = _locate_split_segments(value)
        if segments is None:
            continue
        supports = []
        for segment, norm in segments:
            hits, _, _ = string_hits(segment, norm)
            if not hits:
                supports = None
                break
            for ref in hits[0].supports:
                if ref not in supports:
                    supports.append(ref)
        if supports:
            result[path] = {"state": "supported", "reason": None, "supports": supports, "context": []}
    return result


def _checked_task_refs(
    raw: Any, visible_blocks: Mapping[str, Any], *, value: str | None = None,
) -> tuple[list[dict], bool]:
    if not isinstance(raw, list):
        return [], raw is not None
    checked: list[dict] = []
    invalid = False
    for ref in raw:
        block_id = ref.get("block_id") if isinstance(ref, Mapping) else None
        quote = ref.get("quote") if isinstance(ref, Mapping) else None
        block = visible_blocks.get(block_id) if isinstance(block_id, str) else None
        body = block.get("body") if isinstance(block, Mapping) else None
        page_no = block.get("page_no") if isinstance(block, Mapping) else None
        if not isinstance(body, str) or not body.strip() or type(page_no) is not int or page_no < 1:
            invalid = True
            continue
        items = []
        if ref.get("granularity") != "block":
            quote = quote if isinstance(quote, str) else ""
            start, end = ref.get("start"), ref.get("end")
            if (ref.get("page_no") == page_no and type(start) is int and type(end) is int
                    and 0 <= start < end <= len(body) and _quote_span(body[start:end], quote) == (0, end - start)):
                span = start, end
            else:
                span = _quote_span(body, quote)
            items = ([{"block_id": block_id, "page_no": page_no, "start": span[0], "end": span[1], "quote": quote}]
                     if span is not None else _adjacent_task_refs(block_id, quote, visible_blocks))
            if not items and value is not None:
                span = _value_span(body, value)
                if span is not None:
                    items = [{"block_id": block_id, "page_no": page_no, "start": span[0], "end": span[1],
                              "quote": body[span[0]:span[1]]}]
            if not items:
                items = _same_row_task_refs(block_id, block.get("row"), quote, value, visible_blocks)
        if not items:
            items = [{"block_id": block_id, "page_no": page_no, "start": 0, "end": len(body),
                      "quote": body, "granularity": "block"}]
        for item in items:
            if item not in checked:
                checked.append(item)
    return checked, invalid


def verify_task_evidence(
    schema: Mapping[str, Any],
    data: Any,
    evidence: Mapping[str, Any],
    visible_blocks: Mapping[str, Any],
    *,
    coverage: str | Mapping[str, Any],
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Check schema paths and locate references in consumed blocks.

    Offsets address actual block bodies. A continuous quote may cover the
    declared body block and its immediate neighbors. Whitespace may differ;
    Unicode symbols, digits, units and punctuation remain exact.
    An invalid quote may be relocated using a string value in its declared
    block: the exact text, a date written in another common form at the
    value's own precision, the text with different whitespace, or the part of
    a long value that runs across the block edge. Located values never start
    or end inside a token or number. Otherwise the support is retained at
    explicit block granularity. Unread, missing or empty blocks are discarded; at least
    one valid support is required. Supported remains the model's assertion;
    source location does not certify field meaning, numbers or completeness.
    """
    checked: dict[str, dict[str, Any]] = {}
    issues: list[dict[str, Any]] = []
    schema_paths: set[str] = set()
    for error in Draft202012Validator(schema, format_checker=FORMAT_CHECKER).iter_errors(data):
        path = ""
        for token in error.absolute_path:
            path = _pointer(path, token)
        if path not in schema_paths:
            issues.append({"path": path, "reason": "schema", "refs": []})
            schema_paths.add(path)

    for path, value in _task_fields(schema, data):
        entry = evidence.get(path) if isinstance(evidence, Mapping) else None
        entry = entry if isinstance(entry, Mapping) else {}
        supports, _ = _checked_task_refs(
            entry.get("supports"), visible_blocks, value=value if isinstance(value, str) else None,
        )
        context, _ = _checked_task_refs(entry.get("context"), visible_blocks)
        raw_state, raw_reason = entry.get("state"), entry.get("reason")
        state = raw_state if isinstance(raw_state, str) and raw_state in _TASK_STATES else "unresolved"
        reason = raw_reason if isinstance(raw_reason, str) and raw_reason in _TASK_REASONS else None
        invalid_reason = raw_reason is not None and reason is None
        field_coverage = _field_coverage(coverage, path)
        schema_invalid = any(path == parent or path.startswith(f"{parent}/") for parent in schema_paths)
        absent_value = value is None or value is _MISSING or (isinstance(value, list) and not value)

        if schema_invalid:
            state, reason = "unresolved", "insufficient"
        elif (isinstance(raw_reason, str)
              and (raw_reason == "catalog" or raw_reason.startswith("catalog:"))
              and raw_state == "supported"):
            # ADR-0043：目录支撑的值（catalog-key 或 catalog-derived）已由目录校验，出处不看原文是否找得到。
            state, reason = "supported", raw_reason
        elif reason in {"ambiguous", "conflict"}:
            state = "unresolved"
        elif absent_value and field_coverage != "full":
            state, reason = "unresolved", "not_read"
        elif invalid_reason:
            state, reason = "unresolved", "insufficient"
        elif state == "supported" and supports and reason is None:
            reason = None
        elif absent_value:
            if state == "no_support" and reason is None:
                reason = None
            else:
                state = "unresolved"
                reason = "not_read" if field_coverage != "full" else "insufficient"
        else:
            state = "unresolved"
            reason = "not_read" if reason == "not_read" and field_coverage != "full" else "insufficient"

        checked[path] = {"state": state, "reason": reason, "supports": supports, "context": context}
        if state == "unresolved" and not schema_invalid:
            refs = supports + [ref for ref in context if ref not in supports]
            issues.append({"path": path, "reason": reason, "refs": refs})
    return checked, issues



def task_value_issues(schema: Mapping[str, Any], data: Any, issues: list[dict]) -> list[dict]:
    """Select failures affecting returned values; absent optional leaves keep their diagnostics."""
    values = dict(_task_fields(schema, data))
    return [issue for issue in issues if issue["reason"] == "schema" or (
        values.get(issue["path"], _MISSING) is not _MISSING
        and not _empty_task_value(values[issue["path"]])
    )]


def task_suspect_causes(
    issues: list[dict], draft: Mapping[str, Any], checked: Mapping[str, Any],
) -> dict[str, dict[str, int]]:
    """Count per top-level field why a value failed: no source record (the model wrote none and program
    location did not find the value), a reference outside the consumed blocks, or the model's own
    unresolved state.

    Drafts are not persisted, so these counts are the only way to tell the causes apart after a run.
    Root-level failures belong to no field and are not counted.
    """
    causes: dict[str, dict[str, int]] = {}
    for issue in issues:
        path = issue["path"]
        if not path.startswith("/"):
            continue
        before = draft.get(path)
        if issue["reason"] == "schema":
            cause = "schema"
        elif not isinstance(before, Mapping):
            cause = "no_source_record"
        elif before.get("supports") and not checked[path].get("supports"):
            cause = "reference_not_found"
        else:
            cause = "model_unresolved"
        field = path.split("/", 2)[1].replace("~1", "/").replace("~0", "~")
        causes.setdefault(field, {})
        causes[field][cause] = causes[field].get(cause, 0) + 1
    return causes


def _task_numbers(value: str | int | float | Decimal) -> set[Decimal]:
    if isinstance(value, str):
        return {Decimal(match.group()) for match in _TASK_DECIMAL.finditer(value)}
    return {Decimal(str(value))}


def _task_number_text(number: Decimal) -> str:
    if number == 0:
        return "0"
    text = format(number, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def task_review_issues(
    schema: Mapping[str, Any], data: Any, checked: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Advise the initial bounded reread; never invalidate values or final absence.

    Numbers found only in a support quote may be unrelated to this field.
    Block quotes are excluded from this signal. The reread decides whether
    finer quotes contain required numbers and preserves correct data.
    """
    issues = []
    for path, value in _task_fields(schema, data):
        entry = checked.get(path)
        if not isinstance(entry, Mapping):
            continue
        supports, context = entry.get("supports", []), entry.get("context", [])
        refs = deepcopy(supports + [ref for ref in context if ref not in supports])
        if entry.get("state") == "no_support":
            issues.append({"path": path, "reason": "verify_absence", "refs": refs})
        elif (entry.get("state") == "supported" and not isinstance(value, bool)
              and isinstance(value, (str, int, float, Decimal))):
            source_numbers = {number for ref in supports if ref.get("granularity") != "block"
                              for number in _task_numbers(ref["quote"])}
            missing = source_numbers - _task_numbers(value)
            if missing:
                issues.append({"path": path, "reason": "numeric_coverage", "refs": refs,
                               "missing_numbers": [_task_number_text(number) for number in sorted(missing)]})
    return issues


def _schema_chain(schema: Mapping[str, Any], path: str) -> list[Mapping[str, Any]]:
    """Schema nodes from the root to the leaf addressed by a task path."""
    chain, node = [schema], schema
    for token in path.split("/")[1:]:
        key = token.replace("~1", "/").replace("~0", "~")
        properties = node.get("properties")
        if isinstance(properties, Mapping) and isinstance(properties.get(key), Mapping):
            node = properties[key]
        elif isinstance(node.get("items"), Mapping):
            node = node["items"]
        else:
            return []
        chain.append(node)
    return chain


def task_member_to_remove(schema: Mapping[str, Any], path: str) -> str | None:
    """Pointer of the array member that cannot stay valid once ``path`` is cleared, else None.

    Clearing nulls the value and the null policy then drops it, which is valid for an optional or
    nullable property. A required non-nullable property inside an array member would stay null, so
    the member goes instead. A top-level field has no member to give up: that stays a validation failure.
    """
    chain, tokens = _schema_chain(schema, path), path.split("/")[1:]
    if not tokens or len(chain) != len(tokens) + 1:
        return None
    keys = [token.replace("~1", "/").replace("~0", "~") for token in tokens]
    is_property = [isinstance(container.get("properties"), Mapping) and key in container["properties"]
                   for container, key in zip(chain, keys)]
    if not is_property[-1] or keys[-1] not in (chain[-2].get("required") or ()) \
            or Draft202012Validator(chain[-1]).is_valid(None):
        return None
    for depth in range(len(tokens) - 2, -1, -1):
        if not is_property[depth]:
            return "/" + "/".join(tokens[:depth + 1])
    return None


def _full_date_patterns(year: int, month: int, day: int) -> tuple[str, ...]:
    """This exact date with a day: 2017年12月31日, 2017-12-31, 31/12/2017, Dec 31, 2017."""
    m, d = rf"0?{month}", rf"0?{day}"
    name = rf"{calendar.month_abbr[month]}[a-z]*\.?"
    return (
        rf"(?<!\d){year}\s*[年./\-]\s*{m}\s*[月./\-]\s*{d}(?!\d)(?:\s*[日号])?",
        rf"(?<!\d){d}\s*[./\-]\s*{m}\s*[./\-]\s*{year}(?!\d)",
        rf"(?<!\d){m}\s*[./\-]\s*{d}\s*[./\-]\s*{year}(?!\d)",
        rf"(?<!\d){d}(?:st|nd|rd|th)?[\s\-.]*{name}[\s\-.,]*{year}(?!\d)",
        rf"{name}\s*{d}(?:st|nd|rd|th)?\s*,?\s*{year}(?!\d)",
    )


def _year_month_patterns(year: int, month: int) -> tuple[str, ...]:
    """This year and month together: 2017年12月, 2017-12, 12/2017, December 2017."""
    m = rf"0?{month}"
    name = rf"{calendar.month_abbr[month]}[a-z]*\.?"
    return (
        rf"(?<!\d){year}\s*[年./\-]\s*{m}(?!\d)(?:\s*月)?",
        rf"(?<!\d){m}\s*[./\-]\s*{year}(?!\d)",
        rf"{name}[\s\-.,]*{year}(?!\d)",
    )


def _states_full_date(text: str, year: int, month: int, day: int) -> bool:
    return any(re.search(pattern, text, re.IGNORECASE) for pattern in _full_date_patterns(year, month, day))


def _states_year_month(text: str, year: int, month: int) -> bool:
    return any(re.search(pattern, text, re.IGNORECASE) for pattern in _year_month_patterns(year, month))


def task_date_precision(
    schema: Mapping[str, Any], data: Any, checked: Mapping[str, Any], visible_blocks: Mapping[str, Any],
) -> dict[str, str]:
    """Map full dates whose day the source does not state to the precision it does state.

    The task rules say a date is output as far as the source writes it
    (YYYY-MM or YYYY) unless the field guidance says otherwise. Guidance on the
    field, its parents or the root that mentions months is left to the model. A
    value stays when its year is not in the cited quotes or any read block writes
    the full date. A bare day number elsewhere in a cited block (a version "V1.0",
    a page number) does not count as the source stating the day. The month is kept
    when any read block writes it with the year.
    """
    precise = {}
    bodies = [unicodedata.normalize("NFKC", str(block.get("body") or ""))
              for block in visible_blocks.values() if isinstance(block, Mapping)]
    for path, value in _task_fields(schema, data):
        chain = _schema_chain(schema, path)
        match = _DATE_VALUE.fullmatch(value) if isinstance(value, str) else None
        entry = checked.get(path)
        if (not chain or chain[-1].get("format") != "date" or match is None
                or not isinstance(entry, Mapping) or entry.get("state") != "supported"):
            continue
        guidance = " ".join(str(node.get("description") or "") for node in chain)
        if "月" in guidance or "month" in guidance.casefold():
            continue
        year, month, day = (int(part) for part in match.groups())
        supports = entry.get("supports") or []
        numbers = {int(number) for ref in supports
                   for number in re.findall(r"\d+", unicodedata.normalize("NFKC", str(ref.get("quote") or "")))}
        if not supports or year not in numbers:
            continue
        if any(_states_full_date(body, year, month, day) for body in bodies):
            continue
        month_stated = any(_states_year_month(body, year, month) for body in bodies)
        precise[path] = f"{year:04d}-{month:02d}" if month_stated else f"{year:04d}"
    return precise


def _same_task_value(before: Any, after: Any) -> bool:
    if type(before) is not type(after):
        return False
    if isinstance(before, dict):
        return before.keys() == after.keys() and all(_same_task_value(item, after[key]) for key, item in before.items())
    if isinstance(before, list):
        return len(before) == len(after) and all(_same_task_value(a, b) for a, b in zip(before, after))
    return before == after


def _empty_task_value(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip()) or value == []


def _valueless_task_value(value: Any) -> bool:
    """No leaf holds a value: null, blank text, or containers holding only such leaves."""
    if isinstance(value, Mapping):
        return all(_valueless_task_value(item) for item in value.values())
    if isinstance(value, list):
        return all(_valueless_task_value(item) for item in value)
    return _empty_task_value(value)


def emptied_task_fields(
    fields: Iterable[str], before: Mapping[str, Any], after: Mapping[str, Any], *, skip: Container[str] = (),
) -> list[str]:
    """Top-level fields a reread returned empty although the first pass held a value.

    An empty answer is not proof that the source lacks the value, so the caller keeps the
    first-pass value and its evidence and lets the normal source check decide. Fields in
    ``skip`` (the reread flagged them ambiguous or conflicting) are left to that flag.
    """
    return [key for key in fields if key not in skip
            and _valueless_task_value(after.get(key)) and not _valueless_task_value(before.get(key))]


def _null_normalized_task_value(before: Any, after: Any) -> bool:
    if _same_task_value(before, after):
        return True
    if isinstance(before, dict) and isinstance(after, dict):
        return all(
            (key in after and _null_normalized_task_value(item, after[key]))
            or (key not in after and _empty_task_value(item))
            for key, item in before.items()
        ) and not (after.keys() - before.keys())
    if isinstance(before, list) and isinstance(after, list):
        index = 0
        for new in after:
            while index < len(before) and not _null_normalized_task_value(before[index], new):
                if not _empty_task_value(before[index]):
                    return False
                index += 1
            if index == len(before):
                return False
            index += 1
        return all(_empty_task_value(old) for old in before[index:])
    return _empty_task_value(before) and after is None


def project_task_evidence(before_data: Any, after_data: Any, evidence: Mapping[str, Any]) -> dict[str, Any]:
    """Keep proof only for unchanged values and unambiguous array members.

    Null omission may change an object's shape. Other changes to a containing
    object discard its child proof, so a repeated scalar cannot move to a
    different entity. Equal duplicate array members are remapped only when
    the array itself is unchanged.
    """
    projected: dict[str, Any] = {}
    if not isinstance(evidence, Mapping):
        return projected

    def visit(before: Any, after: Any, old_path: str, new_path: str, *, root: bool = False) -> None:
        same = _same_task_value(before, after)
        entry = evidence.get(old_path)
        if same and isinstance(entry, Mapping):
            projected[new_path] = deepcopy(entry)
        if isinstance(before, dict) and isinstance(after, dict):
            if not root and not _null_normalized_task_value(before, after):
                return
            prefix = f"{old_path}/"
            for path, absent in evidence.items():
                if not isinstance(path, str) or not path.startswith(prefix):
                    continue
                token = path[len(prefix):]
                key = token.replace("~1", "/").replace("~0", "~")
                if ("/" not in token and key not in before and key not in after
                        and isinstance(absent, Mapping) and absent.get("state") in ("no_support", "unresolved")):
                    projected[f"{new_path}/{token}"] = deepcopy(absent)
            for key, item in before.items():
                old_child, new_child = _pointer(old_path, key), _pointer(new_path, key)
                if key in after:
                    visit(item, after[key], old_child, new_child)
                elif _empty_task_value(item):
                    absent = evidence.get(old_child)
                    if isinstance(absent, Mapping) and absent.get("state") != "supported":
                        projected[new_child] = deepcopy(absent)
        elif isinstance(before, list) and isinstance(after, list):
            if same:
                pairs = enumerate(range(len(before)))
            else:
                candidates = [
                    [index for index, old in enumerate(before) if _null_normalized_task_value(old, new)]
                    for new in after
                ]
                pairs = (
                    (new_index, matches[0]) for new_index, matches in enumerate(candidates)
                    if len(matches) == 1 and sum(matches[0] in other for other in candidates) == 1
                )
            for new_index, old_index in pairs:
                visit(before[old_index], after[new_index], _pointer(old_path, old_index), _pointer(new_path, new_index))

    visit(before_data, after_data, "", "", root=True)
    return projected


def compact_task_evidence(checked: Mapping[str, Any]) -> dict[str, Any]:
    """Persist field states and source coordinates without repeating source text."""
    return {
        path: {
            "state": entry["state"],
            "reason": entry["reason"],
            **{
                kind: [{key: ref[key] for key in ("page_no", "block_id", "start", "end", "granularity") if key in ref}
                       for ref in entry[kind]]
                for kind in ("supports", "context") if entry[kind]
            },
            **({"removed_members": entry["removed_members"]} if entry.get("removed_members") else {}),
        }
        for path, entry in checked.items()
    }


def public_task_evidence(
    checked: Mapping[str, Any], visible_blocks: Mapping[str, Any], boxes: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Project stored proof for callers: state, reason, page numbers, the cited block text and its page box.

    ``boxes`` maps block id to the block's page-fraction box (``block_page_boxes``); a quote
    whose block has no box carries ``bbox: None``.

    Offsets address the same block bodies the run verified against. An entry stored in a
    state this version does not declare is left out rather than returned as an undeclared value.
    """
    public: dict[str, Any] = {}
    for path, entry in checked.items():
        state = entry.get("state") if isinstance(entry, Mapping) else None
        if state not in _TASK_STATES:
            continue
        pages, quotes = set(), []
        for ref in entry.get("supports") or []:
            if not isinstance(ref, Mapping):
                continue
            page_no, block_id = ref.get("page_no"), ref.get("block_id")
            if type(page_no) is not int or page_no < 1 or not isinstance(block_id, str):
                continue
            pages.add(page_no)
            body = (visible_blocks.get(block_id) or {}).get("body")
            if isinstance(body, str) and body:
                start, end = ref.get("start"), ref.get("end")
                text = body[start:end] if type(start) is int and type(end) is int and 0 <= start < end <= len(body) else body
                quotes.append({"page_no": page_no, "block_id": block_id, "text": text,
                               "bbox": (boxes or {}).get(block_id)})
        public[path] = {"state": state, "reason": entry.get("reason"), "pages": sorted(pages), "quotes": quotes}
        if entry.get("removed_members"):
            public[path]["removed_members"] = entry["removed_members"]
    return public
