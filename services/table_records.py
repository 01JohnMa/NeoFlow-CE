"""Deterministic table → records (pure functions, stdlib only, no model calls).

The extraction prompt sees tables through ``project_table_html``: rows become
lines and cells become tabs, but ``rowspan``/``colspan`` are ignored, so a
merged cell shifts every cell after it and long tables reach the model as
ragged text. For record lists (products, sites, dose levels, line items) the
grid itself is the answer; only the mapping from column headers to schema
fields needs judgement. This module rebuilds the grid:

1. ``parse_table_grid`` expands spans into a rectangular grid and keeps which
   rows were marked as header (``<thead>`` / all-``<th>`` rows);
2. ``header_depth`` decides how many leading rows are header when the
   provider marked none (MinerU usually emits ``<td>`` only);
3. ``table_records`` joins stacked header levels (``剂量 / 第1天``) and yields
   one ``{column: value}`` record per data row;
4. ``continuation_chains`` links a table that runs on across pages — same
   column count and either a repeated header or no header at all — so a list
   split by a page break is one list.

Nothing here is wired into extraction yet: changing what the model sees is an
evidence-gated knob (ADR-0018 Decision 1). The functions are the deterministic
half of record-list extraction and feed read-time diagnostics today.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any, Iterable, Mapping, Sequence

MAX_SPAN = 200            # guard against absurd spans in provider HTML
MAX_CELLS = 200_000       # ~ a 2,000 × 100 table; larger grids are refused
HEADER_JOIN = " / "
_WS = re.compile(r"\s+")
_NUMERIC = re.compile(r"^[\s+\-−–—]*[\d.,%‰×xX~～\-–—/:()（）\s]+[a-zA-Zμµ%/²³·\s]*$")
_PAGE_DECORATIONS = frozenset({"header", "footer", "page_number", "aside_text"})


class TableParseError(ValueError):
    pass


@dataclass
class TableGrid:
    rows: list[list[str]]
    header_rows: int = 0               # rows the provider marked as header
    marked_header: bool = False

    @property
    def width(self) -> int:
        return max((len(row) for row in self.rows), default=0)


@dataclass
class _Cell:
    text: list[str] = field(default_factory=list)
    rowspan: int = 1
    colspan: int = 1
    header: bool = False


class _TableHTML(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[tuple[list[_Cell], bool]] = []
        self._row: list[_Cell] | None = None
        self._cell: _Cell | None = None
        self._in_thead = False
        self._depth = 0  # nested tables are flattened into the enclosing cell's text

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "table":
            self._depth += 1
            if self._depth > 1 and self._cell is not None:
                self._cell.text.append(" ")
            return
        if self._depth > 1:
            if tag in {"td", "th", "tr", "br"} and self._cell is not None:
                self._cell.text.append(" ")
            return
        if tag == "thead":
            self._in_thead = True
        elif tag == "tr":
            self._close_row()
            self._row = []
        elif tag in {"td", "th"}:
            if self._row is None:
                self._row = []
            self._close_cell()
            values = dict(attrs)
            self._cell = _Cell(rowspan=_span(values.get("rowspan")), colspan=_span(values.get("colspan")),
                               header=tag == "th")
        elif tag == "br" and self._cell is not None:
            self._cell.text.append("\n")
        elif tag in {"sup", "sub"} and self._cell is not None:
            self._cell.text.append("^{" if tag == "sup" else "_{")

    def handle_endtag(self, tag: str) -> None:
        if tag == "table":
            self._depth -= 1
            if self._depth == 0:
                self._close_row()
            return
        if self._depth > 1:
            return
        if tag == "thead":
            self._close_row()
            self._in_thead = False
        elif tag in {"td", "th"}:
            self._close_cell()
        elif tag == "tr":
            self._close_row()
        elif tag in {"sup", "sub"} and self._cell is not None:
            self._cell.text.append("}")

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.text.append(data)

    def _close_cell(self) -> None:
        if self._cell is not None and self._row is not None:
            self._row.append(self._cell)
        self._cell = None

    def _close_row(self) -> None:
        self._close_cell()
        if self._row is not None:
            if self._row:
                header = self._in_thead or all(cell.header for cell in self._row)
                self.rows.append((self._row, header))
            self._row = None


def _span(raw: str | None) -> int:
    try:
        value = int(str(raw).strip()) if raw is not None else 1
    except ValueError:
        return 1
    return min(MAX_SPAN, max(1, value))


def _cell_text(cell: _Cell) -> str:
    text = "".join(cell.text).replace(" ", " ")
    lines = [_WS.sub(" ", line).strip() for line in text.split("\n")]
    return "\n".join(line for line in lines if line)


def parse_table_grid(table_html: str) -> TableGrid:
    """Expand row/col spans into a rectangular grid. A spanned cell's text is
    repeated in every position it covers, which is what a reader of the
    printed table sees."""
    parser = _TableHTML()
    parser.feed(table_html or "")
    parser.close()
    parser._close_row()
    grid: list[list[str | None]] = []
    marked: list[bool] = []
    pending: dict[int, tuple[str, int]] = {}  # column -> (text, rows still covered)
    for r, (cells, header) in enumerate(parser.rows):
        row: list[str | None] = []
        col = 0

        def fill_pending() -> None:
            nonlocal col
            while col in pending:
                text, left = pending[col]
                row.append(text)
                if left > 1:
                    pending[col] = (text, left - 1)
                else:
                    del pending[col]
                col += 1

        for cell in cells:
            fill_pending()
            text = _cell_text(cell)
            for offset in range(cell.colspan):
                row.append(text)
                if cell.rowspan > 1:
                    pending[col + offset] = (text, cell.rowspan - 1)
            col += cell.colspan
        fill_pending()
        # trailing spans that start beyond this row's own cells
        for extra in sorted(c for c in pending if c >= len(row)):
            while len(row) < extra:
                row.append(None)
            text, left = pending[extra]
            row.append(text)
            if left > 1:
                pending[extra] = (text, left - 1)
            else:
                del pending[extra]
        grid.append(row)
        marked.append(header)
        if sum(len(item) for item in grid) > MAX_CELLS:
            raise TableParseError("table too large")
    # rowspans that run past the last <tr> are dropped, as browsers do
    width = max((len(row) for row in grid), default=0)
    rows = [[cell if cell is not None else "" for cell in row] + [""] * (width - len(row)) for row in grid]
    header_rows = 0
    for flag in marked:
        if not flag:
            break
        header_rows += 1
    return TableGrid(rows=rows, header_rows=header_rows, marked_header=header_rows > 0)


def _is_numeric(text: str) -> bool:
    return bool(text) and bool(_NUMERIC.match(text)) and any(ch.isdigit() for ch in text)


def header_depth(grid: TableGrid) -> int:
    """How many leading rows are header.

    Provider marks win. Otherwise the first row is header when it has no empty
    cell and no numeric cell while some later row does have numeric cells;
    a second row joins it when the first row carries horizontal spans (the
    same text in adjacent columns) — the usual two-level header shape.
    """
    if grid.marked_header:
        return grid.header_rows
    if len(grid.rows) < 2:
        return 0
    first = grid.rows[0]
    later_numeric = any(_is_numeric(cell) for row in grid.rows[1:] for cell in row)
    if any(not cell for cell in first) or any(_is_numeric(cell) for cell in first):
        return 0
    if not later_numeric and len(set(first)) < len(first) // 2:
        return 0
    depth = 1
    has_hspan = any(first[i] == first[i + 1] for i in range(len(first) - 1))
    if has_hspan and len(grid.rows) > 2:
        second = grid.rows[1]
        if all(cell and not _is_numeric(cell) for cell in second):
            depth = 2
    return depth


def column_names(grid: TableGrid, depth: int | None = None) -> list[str]:
    depth = header_depth(grid) if depth is None else depth
    names: list[str] = []
    for col in range(grid.width):
        parts: list[str] = []
        for row in grid.rows[:depth]:
            text = row[col] if col < len(row) else ""
            if text and (not parts or parts[-1] != text):
                parts.append(text)
        names.append(HEADER_JOIN.join(parts) if parts else f"column_{col + 1}")
    # make duplicates addressable without losing their text
    seen: dict[str, int] = {}
    unique = []
    for name in names:
        seen[name] = seen.get(name, 0) + 1
        unique.append(name if seen[name] == 1 else f"{name} ({seen[name]})")
    return unique


def table_records(grid: TableGrid, depth: int | None = None) -> list[dict[str, str]]:
    """One record per non-empty data row, keyed by joined header names."""
    depth = header_depth(grid) if depth is None else depth
    names = column_names(grid, depth)
    records = []
    for row in grid.rows[depth:]:
        if not any(cell for cell in row):
            continue
        records.append({names[i]: (row[i] if i < len(row) else "") for i in range(len(names))})
    return records


def _table_refs(pages: Iterable[Mapping[str, Any]]) -> list[tuple[int, list[Mapping[str, Any]]]]:
    out = []
    for page in sorted((p for p in pages if isinstance(p, Mapping)), key=lambda p: p.get("page_no") or 0):
        blocks = sorted((b for b in page.get("blocks") or [] if isinstance(b, Mapping)),
                        key=lambda b: b.get("reading_order") or 0)
        body = [b for b in blocks if str(b.get("type") or "") not in _PAGE_DECORATIONS]
        out.append((int(page.get("page_no") or 0), body))
    return out


def continuation_chains(pages: Iterable[Mapping[str, Any]]) -> list[list[str]]:
    """Group table blocks that continue a table from the previous page.

    A table that is the last body block of page *n* continues into the table
    that is the first body block of page *n + 1* when both have the same column
    count and the second either repeats the first one's header rows exactly or
    has no header of its own. Returns chains of block ids (length ≥ 1) for
    every table block, in reading order.
    """
    chains: list[list[str]] = []
    previous_last: tuple[str, TableGrid, int] | None = None
    for page_no, body in _table_refs(pages):
        tables = [(b, parse_table_grid(str(b.get("table_html") or ""))) for b in body
                  if b.get("type") == "table" and b.get("table_html")]
        first_block = body[0] if body else None
        for index, (block, grid) in enumerate(tables):
            block_id = str(block.get("id"))
            continues = False
            if (index == 0 and previous_last is not None and first_block is block
                    and previous_last[2] == page_no - 1 and grid.width == previous_last[1].width and grid.width):
                prev_grid = previous_last[1]
                prev_depth = header_depth(prev_grid)
                repeated = bool(prev_depth) and grid.rows[:prev_depth] == prev_grid.rows[:prev_depth]
                continues = repeated or header_depth(grid) == 0
            if continues and chains:
                chains[-1].append(block_id)
            else:
                chains.append([block_id])
        last_block = body[-1] if body else None
        last_table = tables[-1] if tables else None
        previous_last = ((str(last_table[0].get("id")), last_table[1], page_no)
                         if last_table is not None and last_block is last_table[0] else None)
    return chains


def chain_records(pages: Sequence[Mapping[str, Any]], chain: Sequence[str]) -> list[dict[str, str]]:
    """Records of a continuation chain; repeated header rows are dropped and the
    first table's header names every column."""
    by_id = {str(b.get("id")): b for p in pages if isinstance(p, Mapping) for b in p.get("blocks") or []
             if isinstance(b, Mapping)}
    grids = [parse_table_grid(str(by_id[block_id].get("table_html") or "")) for block_id in chain
             if block_id in by_id]
    if not grids:
        return []
    depth = header_depth(grids[0])
    rows = list(grids[0].rows)
    for grid in grids[1:]:
        repeated = depth and grid.rows[:depth] == grids[0].rows[:depth]
        rows.extend(grid.rows[depth:] if repeated else grid.rows)
    merged = TableGrid(rows=rows, header_rows=grids[0].header_rows, marked_header=grids[0].marked_header)
    return table_records(merged, depth)
