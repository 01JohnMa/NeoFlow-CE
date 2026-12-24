"""Retrieval tools the extraction agent uses over a parsed document's blocks.

The extraction flow shows a document as numbered blocks: ``visible_blocks``
from ``render_document_source_with_blocks``, addressed as ``[pN-bM]``. This
module offers grep/search/outline to locate blocks and read/table to read them
in full, all returning those same addresses so a hit can be cited directly.

Retrieval reuses the lexical machinery of ``extract_context`` (CJK bigrams,
BM25, literal phrase idf, rank fusion) and applies it per block. A sent
registry remembers blocks already shown in full; later hits collapse to their
id instead of resending the text.

``grep`` is literal, not a regex: Python ``re`` has no timeout, so a pattern
written by a model could wedge the worker process. ``|`` only separates
several literal spellings.
"""

import json
import math
import re
import unicodedata
from collections import defaultdict
from typing import Any, Iterable, Mapping, Sequence

from services.extract_context import (
    RANK_FUSION_OFFSET,
    TITLE_HIT_WEIGHT,
    _FALLBACK_OPTIONS,
    _PHRASE_SEPARATOR,
    _bm25,
    _idf,
    _squeezed,
    _terms,
)
from services.extract_prompt import estimate_tokens
from services.parse_result import PAGE_DECORATION_BLOCK_TYPES, TITLE_BLOCK_TYPES, VISUAL_BLOCK_TYPES
from services.source_page_index import compact_page_ranges
from services.table_records import TableParseError, chain_records, continuation_chains

SOURCE_TOOLS_VERSION = "source-tools-v1"
GREP_LIMIT = 30
GREP_MAX_LIMIT = 50
GREP_MAX_ALTERNATIVES = 12
SEARCH_TOP = 12
SEARCH_MAX_TOP = 50
SEARCH_MAX_QUERIES = 5
SNIPPET_BEFORE = 40
SNIPPET_AFTER = 100
READ_MAX_ANCHORS = 20
READ_MAX_PAGES = 8
READ_NEIGHBORS = 2
READ_MAX_NEIGHBORS = 10
READ_BUDGET_TOKENS = 12000
TABLE_ROWS = 60
OUTLINE_BUDGET_TOKENS = 8000
LOOKUP_TOP = 8
LOOKUP_MAX_TOP = 20
LOOKUP_MAX_QUERIES = 50

_DUPLICATE = "同样的调用前面已经做过，结果见前文；换个写法，或直接用已有结果。"
DUPLICATE_RESULT_TEXT = _DUPLICATE
_MISSING = object()
_PAGE_SPAN = re.compile(r"(\d+)(?:\s*[-–—－~～至]\s*(\d+))?")


class SourceToolError(ValueError):
    """A bad tool argument; ``call`` turns it into text for the model."""


def _compact(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _folded(text: str) -> str:
    return _compact(unicodedata.normalize("NFKC", text).casefold())


def _snippet(block: "_Block", start: int, length: int) -> str:
    """A folded window around a squeezed hit; ``start`` is a folded index."""
    left = max(0, start - SNIPPET_BEFORE)
    right = min(len(block.folded), start + length + SNIPPET_AFTER)
    text = block.folded[left:right]
    if left:
        text = "…" + text
    if right < len(block.folded):
        text += "…"
    return text


def _page_filter(value: str | None) -> set[int] | None:
    """Pages named by ``"10-40"`` or ``"3, 7-9"``; out-of-range pages are filtered later."""
    if not value:
        return None
    numbers: set[int] = set()
    for first, last in _PAGE_SPAN.findall(value):
        start = int(first)
        end = int(last or first)
        if end < start:
            start, end = end, start
        numbers.update(range(start, end + 1))
    return numbers


def _tool(name: str, description: str, properties: Mapping[str, Any], required: list[str]) -> dict:
    return {"type": "function", "function": {
        "name": name,
        "description": description,
        "parameters": {"type": "object", "properties": dict(properties), "required": list(required)},
    }}


TOOLS = [
    _tool(
        "outline",
        "看文档目录：每页的标题块和表格，带块编号。文档太长、首轮没有全文时先看它，"
        "再用 read 读相关章节。目录太长会截断，用 pages 分段看。",
        {"pages": {"type": "string"}},
        [],
    ),
    _tool(
        "grep",
        "逐字查找：pattern 里用 | 分隔多个写法，如 \"注册资本|注册资金\"；忽略大小写、全半角和空白；"
        "不支持正则。按阅读顺序返回命中的块和片段，最多 limit 块（默认 30）。"
        "用来找确切的编号、名称、原话，或列出一个词在全文的全部出现处。",
        {"pattern": {"type": "string"}, "limit": {"type": "integer"}},
        ["pattern"],
    ),
    _tool(
        "search",
        "按相关度查找：queries 给 1–5 个查询，每个单独打分后合并；词越少见、块越短、命中越多越靠前。"
        "返回最相关的 top 块（默认 12）和片段。原文可能换了说法时用它。",
        {"queries": {"type": "array", "items": {"type": "string"}}, "top": {"type": "integer"}},
        ["queries"],
    ),
    _tool(
        "read",
        "细读原文：blocks 给块编号（来自 search、grep、outline），连同前后 neighbors 块（默认 2）一起返回；"
        "pages 给整页，一次最多 8 页。片段只用来定位，取值必须以 read 读到的原文为准。读过的块只显示编号。",
        {"blocks": {"type": "array", "items": {"type": "string"}},
         "pages": {"type": "array", "items": {"type": "integer"}},
         "neighbors": {"type": "integer"}},
        [],
    ),
    _tool(
        "table",
        "展开一张表：按合并单元格还原行列，接上跨页续表，返回列名和每行的值。"
        "block 是表格块编号；表很长时用 start_row 翻页。",
        {"block": {"type": "string"}, "start_row": {"type": "integer"}},
        ["block"],
    ),
]

LOOKUP_TOOL = _tool(
    "lookup",
    "查调用方随请求附带的目录（catalog），不是原文。queries 一次给 1–50 个名称，每个单独查，"
    "按名称相关度返回目录记录（默认 top 8 条，最多 20），每条含目录的全部字段。"
    "同一家机构先用原文写法查一次，再用你判断的正式全称查一次，两边结果都看。",
    {"queries": {"type": "array", "items": {"type": "string"}}, "top": {"type": "integer"}},
    ["queries"],
)


class CatalogIndex:
    """调用方目录的按名称检索索引（ADR-0043 的 lookup 工具）。

    每条记录预先算好检索文本（非空值用空格拼接）、CJK 二元组 BM25 和去重后的
    非空白字符集合。两条排名融合：BM25 名次和字符覆盖率名次（查询里去重后的
    非空白字符出现在记录检索文本里的比例），各自只在得分 > 0 的记录里排名，
    名次从 1 起，融合分 = Σ 1/(RANK_FUSION_OFFSET + 名次)。两项得分都为 0 的
    记录不返回。结果确定：同分时检索文本短的在前，再按目录原顺序。
    """

    def __init__(self, records: Sequence[Mapping[str, Any]]):
        self.records = [dict(record) for record in records]
        self.search_texts = [
            " ".join(str(value) for value in record.values()
                     if isinstance(value, str) and value.strip())
            for record in self.records
        ]
        self._bm25 = _bm25(self.search_texts)
        self._squeezed = [_squeezed(text) for text in self.search_texts]
        self._char_sets = [set(text) for text in self._squeezed]

    def _ranked_indices(self, scores: list[float]) -> list[int]:
        """得分 > 0 的记录按 (-得分, 检索文本长度, 目录原顺序) 排序，名次从 1 起。"""
        return sorted((index for index, score in enumerate(scores) if score > 0),
                      key=lambda index: (-scores[index], len(self.search_texts[index]), index))

    def _coverage(self, query_chars: set[str]) -> list[float]:
        if not query_chars:
            return [0.0] * len(self.records)
        return [len(query_chars & chars) / len(query_chars) for chars in self._char_sets]

    def _ranked(self, queries: list[str]) -> list[list[int]]:
        ranked_per_query: list[list[int]] = []
        for query in queries:
            terms = set(_terms(query))
            bm25_scores = self._bm25(terms)
            coverage = self._coverage(set(_squeezed(query)))
            totals: dict[int, float] = {}
            for scores in (bm25_scores, coverage):
                for rank, index in enumerate(self._ranked_indices(scores), start=1):
                    totals[index] = totals.get(index, 0.0) + 1 / (RANK_FUSION_OFFSET + rank)
            ranked_per_query.append(sorted(
                totals,
                key=lambda index: (-totals[index], len(self.search_texts[index]), index),
            ))
        return ranked_per_query

    def lookup(self, queries: Any, top: int = LOOKUP_TOP) -> str:
        return self.lookup_with_indices(queries, top)[0]

    def lookup_with_indices(self, queries: Any, top: int = LOOKUP_TOP) -> tuple[str, list[int]]:
        """返回 lookup 结果文本，以及这次返回的目录记录下标（按输出顺序，同一记录可出现多次）。"""
        if isinstance(queries, str) or not isinstance(queries, (list, tuple)):
            raise SourceToolError("queries 的类型不对")
        if not 1 <= len(queries) <= LOOKUP_MAX_QUERIES:
            raise SourceToolError(f"queries 要给 1–{LOOKUP_MAX_QUERIES} 个查询")
        if any(not isinstance(query, str) or not query.strip() for query in queries):
            raise SourceToolError("queries 里每个查询都要是非空字符串")
        if type(top) is not int:
            raise SourceToolError("top 的类型不对")
        top = min(max(top, 1), LOOKUP_MAX_TOP)
        sections = []
        indices: list[int] = []
        for query, ranked in zip(queries, self._ranked(queries)):
            if not ranked:
                sections.append(f"【{query}】目录里没有相近的记录")
                continue
            lines = [f"【{query}】"]
            for index in ranked[:top]:
                lines.append(json.dumps(self.records[index], ensure_ascii=False, separators=(",", ":")))
                indices.append(index)
            sections.append("\n".join(lines))
        return "\n".join(sections), indices


class _Block:
    """One visible block plus its folded search text and squeezed→folded positions."""

    __slots__ = ("id", "page_no", "type", "body", "row", "folded", "squeezed", "positions")

    def __init__(self, block_id: str, entry: Mapping[str, Any]):
        self.id = block_id
        self.page_no = entry.get("page_no")
        self.type = str(entry.get("type") or "")
        self.body = str(entry.get("body") or "")
        row = entry.get("row")
        self.row = row if isinstance(row, str) and row else None
        self.folded = _folded(self.body)
        chars = []
        positions = []
        for index, char in enumerate(self.folded):
            if char.isspace():
                continue
            chars.append(char)
            positions.append(index)
        self.squeezed = "".join(chars)
        self.positions = positions


class SourceWorkspace:
    """Tools over one document's ``visible_blocks``; block ids are the citation addresses.

    ``catalog`` is the caller catalog (ADR-0043): when given, the ``lookup`` tool
    searches it by name, and the workspace offers it alongside the document tools.
    """

    def __init__(self, parse_data: Mapping[str, Any], visible_blocks: Mapping[str, Mapping[str, Any]], *,
                 sent: Iterable[str] = (), catalog: Sequence[Mapping[str, Any]] | None = None,
                 allow_whole_source_tools: bool = False):
        self._pages = [page for page in parse_data.get("pages") or [] if isinstance(page, Mapping)]
        placeholders = (parse_data.get("engine") or {}).get("image_placeholders") or []
        self._placeholders = {str(block_id) for block_id in placeholders}
        self._source: dict[str, tuple[Mapping[str, Any], Any]] = {}
        page_numbers: set[int] = set()
        for page in self._pages:
            page_no = page.get("page_no")
            if type(page_no) is int:
                page_numbers.add(page_no)
            ordered = sorted((block for block in page.get("blocks") or [] if isinstance(block, Mapping)),
                             key=lambda block: block.get("reading_order") or 0)
            for position, block in enumerate(ordered, 1):
                block_id = block.get("id") or f"p{page_no}-b{position}"
                self._source.setdefault(str(block_id), (block, page_no))
        self.blocks: dict[str, _Block] = {}
        for block_id, entry in visible_blocks.items():
            if isinstance(entry, Mapping):
                key = str(block_id)
                self.blocks[key] = _Block(key, entry)
        self.order = list(self.blocks)
        self._position = {block_id: index for index, block_id in enumerate(self.order)}
        self._page_order: list[Any] = []
        self._page_blocks: dict[Any, list[str]] = {}
        for block_id in self.order:
            page_no = self.blocks[block_id].page_no
            if page_no not in self._page_blocks:
                self._page_blocks[page_no] = []
                self._page_order.append(page_no)
            self._page_blocks[page_no].append(block_id)
        self._row_members: dict[str, list[str]] = {}
        for block_id in self.order:
            row = self.blocks[block_id].row
            if row is not None:
                self._row_members.setdefault(row, []).append(block_id)
        self._page_count = len(page_numbers) or len(self._page_order)
        self.sent: set[str] = set(sent)
        # grep / search 以片段显示过的块（不进 sent，不影响「已读」折叠）。
        self.shown: set[str] = set()
        # lookup 查到的目录记录下标，按首次交给模型的顺序去重。
        self.looked_up: list[int] = []
        self._indexed = [self.blocks[block_id] for block_id in self.order
                         if block_id not in self._placeholders
                         and self.blocks[block_id].type not in VISUAL_BLOCK_TYPES]
        self._bm25 = _bm25([block.body for block in self._indexed])
        page_texts: dict[Any, list[str]] = defaultdict(list)
        for block in self._indexed:
            page_texts[block.page_no].append(block.body)
        self._indexed_pages = list(page_texts)
        self._page_bm25 = _bm25(["\n".join(page_texts[page_no]) for page_no in self._indexed_pages])
        self._phrase_idf: dict[str, float] = {}
        self._term_idf: dict[str, float] = {}
        self._called: set[str] = set()
        self._chains: list[list[str]] | None = None
        self._catalog = CatalogIndex(list(catalog)) if catalog else None
        self._allow_whole_source_tools = allow_whole_source_tools

    @property
    def has_catalog(self) -> bool:
        """是否附带调用方目录（ADR-0043）。"""
        return self._catalog is not None

    def source_whole(self) -> bool:
        """Whether the first pass already shows every document block in full."""
        return set(self.blocks) <= self.sent

    def agent_tools(self) -> list[dict]:
        """This turn's tool list, per ADR-0043 Decision 3:
        whole source → none (or lookup alone with a catalog); partial source → the
        document tools, plus lookup when a catalog was given. Without a catalog the
        list is exactly ``TOOLS`` for partial source and empty for whole source.
        The Agentic budget (ADR-0045) opts a whole-source workspace back
        into the document tools through ``allow_whole_source_tools``."""
        whole_tools = self.source_whole() and self._allow_whole_source_tools
        tools: list[dict] = [] if self.source_whole() and not whole_tools else list(TOOLS)
        if self._catalog is not None:
            tools.append(LOOKUP_TOOL)
        return tools

    def coverage(self) -> tuple[int, int]:
        return len(self.sent.intersection(self.blocks)), len(self.blocks)

    # ------------------------------------------------------------------ grep

    def _grep_parts(self, pattern: str) -> list[str]:
        if not isinstance(pattern, str):
            raise SourceToolError("pattern 的类型不对")
        # NFKC first, so a full-width ｜ separates spellings too.
        parts = [_squeezed(piece) for piece in unicodedata.normalize("NFKC", pattern).split("|")]
        parts = [part for part in parts if part]
        if not parts:
            raise SourceToolError("pattern 里没有可查找的内容")
        if len(parts) > GREP_MAX_ALTERNATIVES:
            raise SourceToolError(f"pattern 最多写 {GREP_MAX_ALTERNATIVES} 个写法")
        return parts

    def _grep_finds(self, pattern: str) -> list[tuple[_Block, int, int]]:
        parts = self._grep_parts(pattern)
        finds = []
        for block_id in self.order:
            block = self.blocks[block_id]
            best = -1
            length = 0
            for part in parts:
                position = block.squeezed.find(part)
                if position >= 0 and (best < 0 or position < best):
                    best = position
                    length = len(part)
            if best >= 0:
                finds.append((block, best, length))
        return finds

    def grep_hits(self, pattern: str, limit: int = GREP_LIMIT) -> tuple[list[str], int]:
        if type(limit) is not int:
            raise SourceToolError("limit 的类型不对")
        limit = min(max(limit, 1), GREP_MAX_LIMIT)
        finds = self._grep_finds(pattern)
        return [block.id for block, _, _ in finds[:limit]], len(finds)

    def grep(self, pattern: str, limit: int = GREP_LIMIT) -> str:
        if type(limit) is not int:
            raise SourceToolError("limit 的类型不对")
        limit = min(max(limit, 1), GREP_MAX_LIMIT)
        finds = self._grep_finds(pattern)
        if not finds:
            return f"「{pattern}」0 块：没有。换更短、更少见、原文更可能用的写法再查，不要原样重复。"
        lines = [f"「{pattern}」命中 {len(finds)} 块（按阅读顺序）："]
        for block, position, length in finds[:limit]:
            if block.id in self.sent:
                lines.append(f"[{block.id}] 第 {block.page_no} 页（已读）")
            else:
                self.shown.add(block.id)
                lines.append(f"[{block.id}] 第 {block.page_no} 页 "
                             f"{_snippet(block, block.positions[position], length)}")
        if len(finds) > limit:
            lines.append(f"只列出前 {limit} 块；用更具体的写法缩小范围。")
        return "\n".join(lines)

    # ---------------------------------------------------------------- search

    def _phrase_idf_for(self, phrase: str) -> float:
        if phrase not in self._phrase_idf:
            containing = sum(1 for block in self._indexed if phrase in block.squeezed)
            self._phrase_idf[phrase] = _idf(len(self._indexed), containing)
        return self._phrase_idf[phrase]

    def _term_idf_for(self, term: str) -> float:
        if term not in self._term_idf:
            containing = sum(1 for block in self._indexed if term in block.squeezed)
            self._term_idf[term] = _idf(len(self._indexed), containing)
        return self._term_idf[term]

    @staticmethod
    def _query_parts(query: str) -> tuple[set[str], set[str]]:
        terms = set(_terms(query))
        phrases = {phrase for phrase in map(_squeezed, _PHRASE_SEPARATOR.split(query))
                   if len(phrase) >= 2 and phrase not in _FALLBACK_OPTIONS}
        return terms, phrases

    def _ranked(self, queries: Any) -> tuple[list[str], set[str], set[str]]:
        if isinstance(queries, str) or not isinstance(queries, (list, tuple)):
            raise SourceToolError("queries 的类型不对")
        if not 1 <= len(queries) <= SEARCH_MAX_QUERIES:
            raise SourceToolError(f"queries 要给 1–{SEARCH_MAX_QUERIES} 个查询")
        if any(not isinstance(query, str) or not query.strip() for query in queries):
            raise SourceToolError("queries 里每个查询都要是非空字符串")
        prepared = [self._query_parts(query) for query in queries]
        if not any(terms or phrases for terms, phrases in prepared):
            raise SourceToolError("查询里没有可用的词，换原文更可能用的写法")
        phrases = {phrase for _, query_phrases in prepared for phrase in query_phrases}
        terms = {term for query_terms, _ in prepared for term in query_terms}
        totals: dict[str, float] = defaultdict(float)
        for query_terms, query_phrases in prepared:
            if not query_terms and not query_phrases:
                continue
            scores = self._bm25(query_terms)
            literal = []
            for block in self._indexed:
                hits = math.fsum(min(block.squeezed.count(phrase), 3) * self._phrase_idf_for(phrase)
                                 for phrase in query_phrases)
                if block.type in TITLE_BLOCK_TYPES:
                    hits *= TITLE_HIT_WEIGHT
                literal.append(hits)
            bm25_order = sorted((index for index, score in enumerate(scores) if score > 0),
                                key=lambda index: (-scores[index], index))
            literal_order = sorted((index for index, score in enumerate(literal) if score > 0),
                                   key=lambda index: (-literal[index], index))
            for rank, index in enumerate(bm25_order):
                totals[self._indexed[index].id] += 1 / (RANK_FUSION_OFFSET + rank)
            for rank, index in enumerate(literal_order):
                totals[self._indexed[index].id] += 2 / (RANK_FUSION_OFFSET + rank)
            # A label and its value often sit in different blocks of one page (forms, key-value
            # layouts): the page's own rank carries that co-occurrence into the block order, as
            # _field_candidates fuses page, block and literal ranks for pages.
            page_scores = self._page_bm25(query_terms)
            ranked_pages = sorted((index for index, score in enumerate(page_scores) if score > 0),
                                  key=lambda index: (-page_scores[index], index))
            page_rank = {self._indexed_pages[index]: rank for rank, index in enumerate(ranked_pages)}
            for index in set(bm25_order) | set(literal_order):
                rank = page_rank.get(self._indexed[index].page_no)
                if rank is not None:
                    totals[self._indexed[index].id] += 1 / (RANK_FUSION_OFFSET + rank)
        ranked = sorted(totals, key=lambda block_id: (-totals[block_id], self._position[block_id]))
        return ranked, phrases, terms

    def _anchor(self, block: _Block, phrases: set[str], terms: set[str]) -> tuple[int, int]:
        found = [phrase for phrase in phrases if phrase in block.squeezed]
        if found:
            phrase = max(found, key=lambda item: (len(item), item))
            return block.positions[block.squeezed.find(phrase)], len(phrase)
        found_terms = [term for term in terms if term in block.squeezed]
        if found_terms:
            term = max(found_terms, key=lambda item: (self._term_idf_for(item), item))
            return block.positions[block.squeezed.find(term)], len(term)
        return 0, 0

    def search_hits(self, queries: Any, top: int = SEARCH_TOP) -> list[str]:
        if type(top) is not int:
            raise SourceToolError("top 的类型不对")
        top = min(max(top, 1), SEARCH_MAX_TOP)
        ranked, _, _ = self._ranked(queries)
        return ranked[:top]

    def search(self, queries: Any, top: int = SEARCH_TOP) -> str:
        if type(top) is not int:
            raise SourceToolError("top 的类型不对")
        top = min(max(top, 1), SEARCH_MAX_TOP)
        ranked, phrases, terms = self._ranked(queries)
        scope = "".join(f"「{query}」" for query in queries)
        if not ranked:
            return f"{scope}：没有相关的块。换原文更可能用的写法，或用 grep 逐字查。"
        shown = ranked[:top]
        lines = [f"{scope}：{len(ranked)} 块相关，按相关度列出前 {len(shown)} 块："]
        for block_id in shown:
            block = self.blocks[block_id]
            if block_id in self.sent:
                lines.append(f"[{block_id}] 第 {block.page_no} 页（已读）")
                continue
            start, length = self._anchor(block, phrases, terms)
            self.shown.add(block_id)
            lines.append(f"[{block_id}] 第 {block.page_no} 页 {_snippet(block, start, length)}")
        return "\n".join(lines)

    # ------------------------------------------------------------------ read

    def _read_blocks(self, blocks: Any) -> list[str]:
        if not isinstance(blocks, (list, tuple)) or any(not isinstance(block, str) for block in blocks):
            raise SourceToolError("blocks 的类型不对")
        return list(dict.fromkeys(blocks))

    def _read_pages(self, pages: Any) -> list[int]:
        if not isinstance(pages, (list, tuple)) or any(type(page) is not int for page in pages):
            raise SourceToolError("pages 的类型不对")
        return list(dict.fromkeys(pages))

    @staticmethod
    def _neighbors(value: Any) -> int:
        if type(value) is not int:
            raise SourceToolError("neighbors 的类型不对")
        return min(max(value, 0), READ_MAX_NEIGHBORS)

    def read_ids(self, blocks: Any = (), pages: Any = (), neighbors: int = READ_NEIGHBORS) -> list[str]:
        blocks = self._read_blocks(blocks)
        pages = self._read_pages(pages)
        neighbors = self._neighbors(neighbors)
        if not blocks and not pages:
            raise SourceToolError("blocks 和 pages 至少要给一个")
        if len(blocks) > READ_MAX_ANCHORS:
            raise SourceToolError(f"blocks 一次最多 {READ_MAX_ANCHORS} 个")
        selected: set[str] = set()
        for block_id in blocks:
            position = self._position.get(block_id)
            if position is None:
                continue
            selected.update(self.order[max(0, position - neighbors):position + neighbors + 1])
        for page_no in pages[:READ_MAX_PAGES]:
            selected.update(self._page_blocks.get(page_no, ()))
        for block_id in list(selected):
            row = self.blocks[block_id].row
            if row is not None:
                selected.update(self._row_members.get(row, ()))
        return [block_id for block_id in self.order if block_id in selected]

    def _read_page_lines(self, page_ids: list[str], selected: set[str], *,
                         collapse_read: bool = True) -> list[tuple[str, list[str], list[str]]]:
        lines: list[tuple[str, list[str], list[str]]] = []
        normal = [block_id for block_id in page_ids
                  if self.blocks[block_id].type not in PAGE_DECORATION_BLOCK_TYPES]
        decorations = [block_id for block_id in page_ids
                       if self.blocks[block_id].type in PAGE_DECORATION_BLOCK_TYPES]
        done_rows: set[str] = set()
        for block_id in normal:
            block = self.blocks[block_id]
            row = block.row
            if row is not None and row in self._row_members:
                if row in done_rows:
                    continue
                members = [member for member in self._row_members[row]
                           if member in selected
                           and self.blocks[member].type not in PAGE_DECORATION_BLOCK_TYPES]
                if len(members) >= 2:
                    done_rows.add(row)
                    if not collapse_read:
                        lines.append((f"[{row}] " + "  ".join(self.blocks[member].body for member in members),
                                      [], list(members)))
                    elif all(member in self.sent for member in members):
                        lines.append((f"[{row}]（已读，见前文）", [], list(members)))
                    else:
                        fresh = [member for member in members if member not in self.sent]
                        lines.append((f"[{row}] " + "  ".join(self.blocks[member].body for member in fresh),
                                      fresh, list(members)))
                    continue
            if collapse_read and block_id in self.sent:
                lines.append((f"[{block_id}]（已读，见前文）", [], [block_id]))
            else:
                lines.append((f"[{block_id}] {block.body}", [block_id], [block_id]))
        for block_id in decorations:
            block = self.blocks[block_id]
            if collapse_read and block_id in self.sent:
                lines.append((f"[{block_id}]（已读，见前文）", [], [block_id]))
            else:
                label = "页眉" if block.type == "header" else "页脚"
                lines.append((f"[{block_id}|{label}] {block.body}", [block_id], [block_id]))
        return lines

    def read(self, blocks: Any = (), pages: Any = (), neighbors: int = READ_NEIGHBORS,
             budget_tokens: int = READ_BUDGET_TOKENS) -> str:
        asked_blocks = self._read_blocks(blocks)
        asked_pages = self._read_pages(pages)
        if type(budget_tokens) is not int:
            raise SourceToolError("budget_tokens 的类型不对")
        if not asked_blocks and not asked_pages:
            raise SourceToolError("blocks 和 pages 至少要给一个")
        if len(asked_blocks) > READ_MAX_ANCHORS:
            raise SourceToolError(f"blocks 一次最多 {READ_MAX_ANCHORS} 个")
        neighbors = self._neighbors(neighbors)
        kept_pages = asked_pages[:READ_MAX_PAGES]
        skipped_pages = asked_pages[READ_MAX_PAGES:]
        missing_blocks = [block_id for block_id in asked_blocks if block_id not in self.blocks]
        missing_pages = [page_no for page_no in kept_pages if page_no not in self._page_blocks]
        selected = self.read_ids(asked_blocks, kept_pages, neighbors)
        selected_set = set(selected)

        lines: list[str] = []
        sent_now: list[str] = []
        covered: set[str] = set()
        used = 0
        wrote = False
        stopped = False
        for page_no in self._page_order:
            if stopped:
                break
            page_ids = [block_id for block_id in self._page_blocks[page_no] if block_id in selected_set]
            if not page_ids:
                continue
            page_lines = self._read_page_lines(page_ids, selected_set)
            pending: list[tuple[str, list[str], list[str]]] = []
            page_used = used + estimate_tokens(f"[页 {page_no}]")
            for line, fresh, row_blocks in page_lines:
                cost = estimate_tokens(line)
                if wrote and page_used + cost > budget_tokens:
                    stopped = True
                    break
                pending.append((line, fresh, row_blocks))
                page_used += cost
                wrote = True
            if not pending:
                continue
            lines.append(f"[页 {page_no}]")
            for line, fresh, row_blocks in pending:
                lines.append(line)
                sent_now.extend(fresh)
                covered.update(row_blocks)
            used = page_used
        self.sent.update(sent_now)

        not_returned = [block_id for block_id in selected if block_id not in covered]
        if skipped_pages:
            lines.append(f"没有读：{compact_page_ranges(skipped_pages)} 页（一次最多 {READ_MAX_PAGES} 页）")
        if missing_blocks:
            lines.append(f"没有这些块：{','.join(missing_blocks)}")
        if missing_pages:
            lines.append(f"没有这些页：{','.join(str(page_no) for page_no in missing_pages)}")
        if not_returned:
            if len(not_returned) > 20:
                page_numbers = [self.blocks[block_id].page_no for block_id in not_returned]
                lines.append(f"还有 {len(not_returned)} 块没有返回，在第 {compact_page_ranges(page_numbers)} 页")
            else:
                lines.append(f"还有 {len(not_returned)} 块没有返回：{','.join(not_returned)}")
        read_count, total = self.coverage()
        lines.append(f"已读 {read_count}/{total} 块")
        return "\n".join(lines)

    def render_read(self, block_ids: Iterable[str]) -> str:
        """把指定块按 read 结果的格式渲染成全文：已读块也照写、不折叠，不动 sent；没有可写块时返回空串。"""
        wanted = {block_id for block_id in block_ids}
        lines: list[str] = []
        for page_no in self._page_order:
            page_ids = [block_id for block_id in self._page_blocks[page_no] if block_id in wanted]
            if not page_ids:
                continue
            lines.append(f"[页 {page_no}]")
            lines.extend(line for line, _, _ in self._read_page_lines(page_ids, wanted, collapse_read=False))
        return "\n".join(lines)

    def render_looked_up(self) -> str:
        """把 looked_up 里的目录记录按首次查到的顺序逐条渲染成紧凑 JSON 行；没有记录时返回空串。"""
        if self._catalog is None:
            return ""
        return "\n".join(
            json.dumps(self._catalog.records[index], ensure_ascii=False, separators=(",", ":"))
            for index in self.looked_up
        )

    # ----------------------------------------------------------------- table

    def _table_chains(self) -> list[list[str]]:
        if self._chains is None:
            self._chains = continuation_chains(self._pages)
        return self._chains

    def _table_html(self, block_id: str) -> str:
        source = self._source.get(block_id)
        if source is None:
            return ""
        return str(source[0].get("table_html") or "")

    def _page_of(self, block_id: str) -> Any:
        entry = self.blocks.get(block_id)
        if entry is not None:
            return entry.page_no
        source = self._source.get(block_id)
        return source[1] if source is not None else 0

    def table(self, block: str, start_row: int = 0) -> str:
        if not isinstance(block, str):
            raise SourceToolError("block 的类型不对")
        if type(start_row) is not int:
            raise SourceToolError("start_row 的类型不对")
        entry = self.blocks.get(block)
        if entry is None or entry.type != "table" or not self._table_html(block):
            raise SourceToolError("不是表格块")
        if start_row < 0:
            raise SourceToolError("start_row 不能小于 0")
        try:
            chain = next((item for item in self._table_chains() if block in item), [block])
            records = chain_records(self._pages, chain)
        except TableParseError:
            return "这张表太大，无法展开；用 read 分页读。"
        if not records:
            self.sent.update(item for item in chain if item in self.blocks)
            return "这张表没有数据行。"
        if start_row >= len(records):
            raise SourceToolError(f"start_row 超出表格行数（共 {len(records)} 行）")
        first_page = self._page_of(chain[0])
        last_page = self._page_of(chain[-1])
        span = (f"第 {first_page} 页" if first_page == last_page
                else f"第 {first_page}–{last_page} 页")
        columns = list(records[0])
        lines = [
            f"表格 [{' → '.join(chain)}]（{span}；按合并单元格展开；共 {len(records)} 行）",
            "列：" + " | ".join(columns),
        ]
        end = min(len(records), start_row + TABLE_ROWS)
        for index in range(start_row, end):
            record = records[index]
            lines.append(f"{index + 1}: " + " | ".join(str(record.get(column, "")) for column in columns))
        if end < len(records):
            lines.append(f'还有 {len(records) - end} 行：table(block="{chain[0]}", start_row={end})')
        self.sent.update(item for item in chain if item in self.blocks)
        return "\n".join(lines)

    # --------------------------------------------------------------- outline

    def _outline_row(self, page_no: Any, level: int) -> str:
        block_ids = self._page_blocks.get(page_no, [])
        titles = [self.blocks[block_id] for block_id in block_ids
                  if self.blocks[block_id].type in TITLE_BLOCK_TYPES]
        if titles:
            limit = 60 if level < 3 else 30
            count = 6 if level < 3 else 3
            parts = [f"[{block.id}] {_compact(block.body)[:limit]}" for block in titles[:count]]
            if level == 1:
                parts += [f"表格 [{block_id}] {_compact(self.blocks[block_id].body)[:40]}"
                          for block_id in block_ids if self.blocks[block_id].type == "table"]
            return f"[页 {page_no}] " + " | ".join(parts)
        if level == 3:
            return f"[页 {page_no}]"
        first = next((self.blocks[block_id] for block_id in block_ids
                      if self.blocks[block_id].type not in PAGE_DECORATION_BLOCK_TYPES), None)
        if first is None:
            if not block_ids:
                return f"[页 {page_no}]"
            first = self.blocks[block_ids[0]]
        limit = 80 if level == 1 else 40
        return f"[页 {page_no}] [{first.id}] {_compact(first.body)[:limit]}"

    def outline(self, pages: str | None = None, budget_tokens: int = OUTLINE_BUDGET_TOKENS) -> str:
        if pages is not None and not isinstance(pages, str):
            raise SourceToolError("pages 的类型不对")
        if type(budget_tokens) is not int:
            raise SourceToolError("budget_tokens 的类型不对")
        wanted = _page_filter(pages)
        scope = [page_no for page_no in self._page_order if wanted is None or page_no in wanted]
        header = f"文档共 {self._page_count} 页、{len(self.blocks)} 块。"
        rows: list[tuple[Any, str]] = []
        for level in (1, 2, 3):
            rows = [(page_no, self._outline_row(page_no, level)) for page_no in scope]
            if estimate_tokens("\n".join([header, *(row for _, row in rows)])) <= budget_tokens:
                return "\n".join([header, *(row for _, row in rows)])
        lines = [header]
        next_page = None
        for page_no, row in rows:
            if estimate_tokens("\n".join([*lines, row])) > budget_tokens:
                next_page = page_no
                break
            lines.append(row)
        if next_page is not None:
            last_page = scope[-1] if scope else self._page_count
            lines.append(f"（目录过长：第 {next_page} 页以后没有列出，"
                         f'用 outline(pages="{next_page}-{last_page}") 分段查看）')
        return "\n".join(lines)

    # ------------------------------------------------------------------ call

    @staticmethod
    def _json_arguments(arguments: Any) -> Mapping[str, Any]:
        if isinstance(arguments, str):
            try:
                parsed = json.loads(arguments)
            except ValueError:
                raise SourceToolError("参数必须是 JSON 对象") from None
            if not isinstance(parsed, Mapping):
                raise SourceToolError("参数必须是 JSON 对象")
            return parsed
        if isinstance(arguments, Mapping):
            return arguments
        raise SourceToolError("参数必须是 JSON 对象")

    def _execute(self, name: str, arguments: Mapping[str, Any]) -> str:
        if name == "outline":
            pages = _argument(arguments, "pages", str, default=None)
            return self.outline(pages)
        if name == "grep":
            pattern = _argument(arguments, "pattern", str)
            limit = _argument(arguments, "limit", int, default=GREP_LIMIT)
            return self.grep(pattern, limit)
        if name == "search":
            queries = _argument(arguments, "queries", list, str)
            top = _argument(arguments, "top", int, default=SEARCH_TOP)
            return self.search(queries, top)
        if name == "lookup":
            if self._catalog is None:
                raise SourceToolError("本任务没有目录，不能 lookup")
            queries = _argument(arguments, "queries", list, str)
            top = _argument(arguments, "top", int, default=LOOKUP_TOP)
            text, indices = self._catalog.lookup_with_indices(queries, top)
            for index in indices:
                if index not in self.looked_up:
                    self.looked_up.append(index)
            return text
        if name == "read":
            blocks = _argument(arguments, "blocks", list, str, default=())
            pages = _argument(arguments, "pages", list, int, default=())
            neighbors = _argument(arguments, "neighbors", int, default=READ_NEIGHBORS)
            return self.read(blocks, pages, neighbors)
        block = _argument(arguments, "block", str)
        start_row = _argument(arguments, "start_row", int, default=0)
        return self.table(block, start_row)

    def call(self, name: str, arguments: str | Mapping[str, Any]) -> str:
        if name not in {"outline", "grep", "search", "read", "table", "lookup"}:
            return f"没有这个工具：{name}"
        try:
            parsed = self._json_arguments(arguments)
        except SourceToolError as exc:
            return f"参数有误：{exc}"
        key = None
        if name != "read":
            try:
                key = name + json.dumps(parsed, sort_keys=True, ensure_ascii=False)
            except (TypeError, ValueError):
                key = None
            if key is not None and key in self._called:
                return _DUPLICATE
        try:
            text = self._execute(name, parsed)
        except SourceToolError as exc:
            return f"参数有误：{exc}"
        except Exception:  # a tool call must never take the agent loop down
            return "工具执行失败，换一种调用再试。"
        if key is not None:
            self._called.add(key)
        return text


def _argument(arguments: Mapping[str, Any], key: str, kind: type, item: type | None = None,
              default: Any = _MISSING) -> Any:
    if key not in arguments:
        if default is _MISSING:
            raise SourceToolError(f"缺少 {key}")
        return default
    value = arguments[key]
    if kind is int:
        valid = type(value) is int
    else:
        valid = isinstance(value, kind)
    if not valid:
        raise SourceToolError(f"{key} 的类型不对")
    if item is not None:
        if item is int:
            valid_items = all(type(entry) is int for entry in value)
        else:
            valid_items = all(isinstance(entry, item) for entry in value)
        if not valid_items:
            raise SourceToolError(f"{key} 的类型不对")
    return value


AGENT_RULES_SELECTED = (
    "本次可以调用工具（outline、grep、search、read、table）在原文里查找和细读，块编号与原文里的 [pN-bM] 相同。\n"
    "原文太长，这里只给出了部分页（见 [页 N] 标记，全文共 {total_pages} 页）；没给出的页里可能有字段的值或清单的后续条目。\n"
    "- 先看给出的原文；缺的值从字段出发查找：用字段名、说明里的关键词、枚举值和原文可能用的写法，"
    "grep 逐字找，search 按相关度找，outline 看目录。\n"
    "- 零命中时换更短、更少见、原文更可能用的写法，不要原样重复。\n"
    "- 搜索结果里的片段只用来定位；值和出处只能来自读到的原文：这里给出的原文，或 read、table 返回的内容。\n"
    "- 清单要读到它确实结束。\n"
    "- 一轮里可以同时调用几个工具。新读的内容不再改变答案时，就停止调用工具，按要求输出结果 JSON。工具调用的轮数有限，用完后用已读到的原文作答。"
)
AGENT_RULES_WHOLE = (
    "本次可以调用工具（outline、grep、search、read、table）在原文里查找和细读，块编号与原文里的 [pN-bM] 相同。\n"
    "整份原文已全部给出（见 [页 N] 标记，全文共 {total_pages} 页）；原文较长时仍可先用工具定位和细读，再回答。\n"
    "- 缺的值从字段出发查找：用字段名、说明里的关键词、枚举值和原文可能用的写法，"
    "grep 逐字找，search 按相关度找，outline 看目录。\n"
    "- 零命中时换更短、更少见、原文更可能用的写法，不要原样重复。\n"
    "- 搜索结果里的片段只用来定位；值和出处只能来自读到的原文：这里给出的原文，或 read、table 返回的内容。\n"
    "- 清单要读到它确实结束。\n"
    "- 一轮里可以同时调用几个工具。新读的内容不再改变答案时，就停止调用工具，按要求输出结果 JSON。工具调用的轮数有限，用完后用已读到的原文作答。"
)
AGENT_READ_SOURCE = "以下是工具读到的原文，和上面给出的原文一样用来取值和引用块编号："
AGENT_CATALOG_SEEN = "以下是 lookup 查到的目录记录（目录不是原文，不能作为出处）："
AGENT_ANSWER_NOW = "工具调用已结束，不能再调用工具。请用上面的原文（首轮给出的和工具读到的）直接输出结果 JSON。"
AGENT_LOOKUP_FIRST = "还没有用 lookup 查过目录：目录里有没有、能不能锁定，要先查过才能下结论。请先用 lookup 查原文里的名称，再输出结果 JSON。"
# ADR-0043：目录规则。{fields} 是 catalog-key 字段的「路径：目录列」清单，数组下标用 * 表示。
CATALOG_RULES_HEAD = (
    "本次附带调用方的目录（catalog），可以用 lookup 工具按名称查。目录不是原文："
    "除下面指定的字段外，其余字段的值和出处仍只能来自原文。"
)
CATALOG_RULES_KEY_FIELDS = (
    "下列字段只能填 lookup 返回记录里对应列的值（数组下标用 * 表示）：\n"
    "{fields}"
)
CATALOG_RULES_TAIL = (
    "目录里有没有、能不能锁定，要用 lookup 查过才能下结论；没查过的名称不能当作查不到。"
    "查过仍查不到或锁定不了时，按字段说明处理（原文和目录都没有依据时填 null）。"
)
CATALOG_RULES = f"{CATALOG_RULES_HEAD}\n{CATALOG_RULES_KEY_FIELDS}\n{CATALOG_RULES_TAIL}"
# ADR-0043 5a：目录派生字段规则。{fields} 是 catalog-derived 字段的路径清单，数组下标用 * 表示。
CATALOG_DERIVED_RULES = (
    "下列字段的值依据 lookup 返回的目录结果判断或照抄，不需要原文出处（数组下标用 * 表示）：\n"
    "{fields}"
)
