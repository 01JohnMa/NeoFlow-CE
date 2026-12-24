"""按坐标把同一视觉行的短块拼回一行（纯函数，无 IO）。

没有边框的表单会被解析成一个个独立单元格块；逐块换行输出时，模型看到的
是一串竖排短词，无法判断同一行中各值属于哪一列。本模块只依据块坐标分组
并按横向位置排版，不重建表格结构。
"""

from __future__ import annotations

import math
import unicodedata
from typing import Any, Mapping, Sequence

ROW_LOOKBACK = 4           # 只与最近创建的四行比较
ROW_MAX_BODY = 60          # 可进行的正文长度上限（字符）
ROW_OVERLAP_TOLERANCE = 2  # 横向重叠容差
ROW_COLUMNS = 110          # 横向 110 列的分栏坐标
TAG_WIDTH = 9              # 行首块编号补齐宽度


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value):
        return None
    return float(value)


def _bbox(block: Mapping[str, Any]) -> tuple[float, float, float, float] | None:
    box = block.get("bbox")
    if not isinstance(box, (list, tuple)) or len(box) != 4:
        return None
    values = tuple(_number(value) for value in box)
    if any(value is None for value in values):
        return None
    x0, y0, x1, y1 = values
    if x1 <= x0 or y1 <= y0:
        return None
    return x0, y0, x1, y1


def is_short(block: Mapping[str, Any]) -> bool:
    """A block may join a visual row: non-table, valid box, single-line body of at most 60 chars."""
    body = block.get("body")
    return (
        block.get("type") != "table"
        and _bbox(block) is not None
        and isinstance(body, str)
        and "\n" not in body
        and "\r" not in body
        and len(body) <= ROW_MAX_BODY
    )


def _vertical_match(block: Mapping[str, Any], anchor: Mapping[str, Any]) -> bool:
    """One block's vertical middle falls between the other block's top and bottom edges."""
    _, y0, _, y1 = _bbox(block)
    _, a0, _, a1 = _bbox(anchor)
    return a0 <= (y0 + y1) / 2 <= a1 or y0 <= (a0 + a1) / 2 <= y1


def _horizontal_free(block: Mapping[str, Any], members: Sequence[Mapping[str, Any]]) -> bool:
    x0, _, x1, _ = _bbox(block)
    for other in members:
        o0, _, o1, _ = _bbox(other)
        if x0 < o1 - ROW_OVERLAP_TOLERANCE and x1 > o0 + ROW_OVERLAP_TOLERANCE:
            return False
    return True


def group_rows(blocks: Sequence[Mapping[str, Any]], page_width: Any) -> list[dict]:
    """Group blocks into visual rows, in reading order, then sort each row by x0.

    Every row is ``{"blocks": [...], "row": str | None}``; ``row`` is the id of the
    row's leftmost block when the row holds at least two short blocks, else None.
    A missing or non-positive page width disables grouping (every block is its own row).
    """
    width = _number(page_width)
    usable = width if width is not None and width > 0 else None
    rows: list[dict] = []
    for block in blocks:
        if not isinstance(block, Mapping):
            continue
        home = None
        if usable is not None and is_short(block):
            for row in reversed(rows[-ROW_LOOKBACK:]):
                anchor = row["blocks"][0]
                if not is_short(anchor):
                    continue
                if _vertical_match(block, anchor) and _horizontal_free(block, row["blocks"]):
                    home = row
                    break
        if home is None:
            rows.append({"blocks": [block], "row": None})
        else:
            home["blocks"].append(block)
    for row in rows:
        members = row["blocks"]
        if len(members) >= 2:
            members = sorted(members, key=lambda member: _bbox(member)[0])
            row["blocks"] = members
        leader = members[0].get("id") if len(members) >= 2 else None
        row["row"] = leader if isinstance(leader, str) else None
    return rows


def display_width(text: str) -> int:
    """Terminal columns: East Asian wide/fullwidth characters take two columns."""
    return sum(2 if unicodedata.east_asian_width(char) in ("W", "F") else 1 for char in text)


def _tag(block_id: str) -> str:
    return f"[{block_id}]".ljust(TAG_WIDTH) + " "


def _column(block: Mapping[str, Any], page_width: float) -> int:
    return max(0, round(_bbox(block)[0] / page_width * ROW_COLUMNS))


def _row_line(members: Sequence[Mapping[str, Any]], page_width: float) -> str:
    line = ""
    column = 0
    for block in members:
        body = block["body"]
        at = _column(block, page_width)
        if line:
            if column < at:
                line += " " * (at - column)
                column = at
            else:
                line += "  "
                column += 2
        elif at:
            line += " " * at
            column = at
        line += body
        column += display_width(body)
    return line


def render_rows(rows: Sequence[Mapping[str, Any]], page_width: Any) -> list[str]:
    """Render rows to source lines.

    A page with no multi-block row keeps the existing ``[id] body`` form byte for
    byte. On a page with at least one multi-block row, tags are padded to 9 columns
    plus one space, short blocks start at their x column, and long paragraphs and
    tables are not indented.
    """
    width = _number(page_width)
    usable = width if width is not None and width > 0 else None
    rows = list(rows)
    multi = usable is not None and any(row.get("row") for row in rows)
    lines: list[str] = []
    for row in rows:
        if row.get("row"):
            lines.append(_tag(row["row"]) + _row_line(row["blocks"], usable))
            continue
        block = row["blocks"][0]
        if not multi:
            lines.append(f"[{block['id']}] {block['body']}")
        elif is_short(block):
            lines.append(_tag(block["id"]) + " " * _column(block, usable) + block["body"])
        else:
            lines.append(_tag(block["id"]) + block["body"])
    return lines
