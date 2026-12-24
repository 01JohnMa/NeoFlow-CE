"""Pure task-context selection over a Job-owned, unified ParseResult.

Each field ranks pages with BM25 and literal phrase hits. Whole pages fill the
source limit in that order, so a document that fits is read whole. Rankings and
section boundaries are retrieval hints; the trace never certifies semantic coverage.
"""

from collections import Counter, defaultdict
from copy import deepcopy
import hashlib
import math
import re
import unicodedata
from typing import Callable

from services.context_queries import validate_query_overrides
from services.extract_provenance import fingerprint
from services.parse_result import PAGE_DECORATION_BLOCK_TYPES, TITLE_BLOCK_TYPES, VISUAL_BLOCK_TYPES
from services.schema_queries import task_field_queries


CONTEXT_VERSION = "task-context-v1"
FRONT_PAGES = 2
ANCHORS_PER_FIELD = 3
SECTION_PAGES = 4
FIELD_BLOCK_LIMIT = 10
BM25_K1 = 1.5
BM25_B = 0.75
RANK_FUSION_OFFSET = 60
TITLE_HIT_WEIGHT = 5
_CJK_RANGE = "㐀-鿿"
_TERM_PATTERN = re.compile(rf"[a-z0-9]{{2,}}|[{_CJK_RANGE}]+")
_CJK_GAP = re.compile(rf"(?<=[{_CJK_RANGE}])\s+(?=[{_CJK_RANGE}])")
_PHRASE_SEPARATOR = re.compile(r"[\s/、,，]+")
_FALLBACK_OPTIONS = {"其他", "其它"}


class TaskContextError(ValueError):
    pass


def _normalized(text: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text).casefold()).strip()


def _squeezed(text: str) -> str:
    return re.sub(r"\s+", "", _normalized(text))


def _terms(text: str) -> list[str]:
    """Latin words and CJK bigrams, so a label still matches reworded source text."""
    terms = []
    for match in _TERM_PATTERN.findall(_CJK_GAP.sub("", _normalized(text))):
        if match.isascii() or len(match) == 1:
            terms.append(match)
        else:
            terms.extend(match[index:index + 2] for index in range(len(match) - 1))
    return terms


def _idf(total: int, containing: int) -> float:
    return math.log(1 + (total - containing + 0.5) / (containing + 0.5))


def _bm25(texts: list[str]) -> Callable[[set[str]], list[float]]:
    counts = [Counter(_terms(text)) for text in texts]
    lengths = [sum(count.values()) for count in counts]
    average = (sum(lengths) / len(lengths) if lengths else 0) or 1
    postings = defaultdict(list)
    for index, count in enumerate(counts):
        for term, frequency in count.items():
            postings[term].append((index, frequency))

    def score(terms: set[str]) -> list[float]:
        scores = [0.0] * len(counts)
        for term in terms:
            hits = postings.get(term, ())
            idf = _idf(len(counts), len(hits))
            for index, frequency in hits:
                norm = 1 - BM25_B + BM25_B * lengths[index] / average
                scores[index] += idf * frequency * (BM25_K1 + 1) / (frequency + BM25_K1 * norm)
        return scores

    return score


def _page_rows(parse_data: dict, render_page: Callable) -> list[dict]:
    rows = []
    seen = set()
    seen_blocks = set()
    uninterpreted = (parse_data.get("engine") or {}).get("image_placeholders") or []
    for page in parse_data.get("pages") or []:
        number = page.get("page_no") if isinstance(page, dict) else None
        if type(number) is not int or number < 1 or number in seen:
            raise TaskContextError("invalid_page_identity")
        seen.add(number)
        blocks = page.get("blocks") or []
        if not isinstance(blocks, list) or any(not isinstance(block, dict) for block in blocks):
            raise TaskContextError("invalid_page_blocks")
        ordered = sorted(blocks, key=lambda block: block.get("reading_order") or 0)
        visible = []
        for position, block in enumerate(ordered, 1):
            text = render_page({**page, "blocks": [block]})
            if text.strip():
                block_id = block.get("id") or f"p{number}-b{position}"
                if block_id in seen_blocks:
                    raise TaskContextError("duplicate_block_identity")
                seen_blocks.add(block_id)
                # Renderer-added reference tokens are addresses, not document text.
                searchable = re.sub(r"^\[[^\]\n]+\]\s*", "", text)
                visible.append({"id": block_id,
                                "type": block.get("type"), "source": block.get("source"),
                                "uninterpreted": block_id in uninterpreted,
                                "text": searchable})
        rows.append({"number": number, "page": page, "text": render_page(page),
                     "blocks": visible})
    return sorted(rows, key=lambda row: row["number"])


def _section_from(anchor: int, rows: list[dict]) -> list[int]:
    """Pages from the anchor to the next title; text above a mid-page title may be the tail."""
    section = []
    for row in rows:
        if row["number"] < anchor:
            continue
        if row["number"] == anchor:
            section.append(anchor)
            continue
        body = [block["type"] for block in row["blocks"]
                if block["type"] not in PAGE_DECORATION_BLOCK_TYPES and block["text"].strip()]
        if body and body[0] in TITLE_BLOCK_TYPES:
            break
        section.append(row["number"])
        if any(kind in TITLE_BLOCK_TYPES for kind in body):
            break
    return section


def _field_candidates(queries: dict[str, str], rows: list[dict], overrides: dict) -> dict:
    blocks = [(row["number"], block) for row in rows for block in row["blocks"]
              if not block["uninterpreted"] and block["type"] not in VISUAL_BLOCK_TYPES]
    numbers = [row["number"] for row in rows]
    page_texts = defaultdict(list)
    for number, block in blocks:
        page_texts[number].append(block["text"])
    page_scores = _bm25(["\n".join(page_texts[number]) for number in numbers])
    block_scores = _bm25([block["text"] for _, block in blocks])
    squeezed = [_squeezed(block["text"]) for _, block in blocks]
    block_pages = [number for number, _ in blocks]
    literal_idf = {}

    def phrase_idf(phrase: str) -> float:
        if phrase not in literal_idf:
            pages = {number for number, text in zip(block_pages, squeezed) if phrase in text}
            literal_idf[phrase] = _idf(len(numbers), len(pages))
        return literal_idf[phrase]

    candidates = {}
    for path, query in queries.items():
        words = [query, *overrides.get(path, [])]
        terms = {term for word in words for term in _terms(word)}
        phrases = {phrase for word in words for phrase in map(_squeezed, _PHRASE_SEPARATOR.split(word))
                   if len(phrase) >= 2 and phrase not in _FALLBACK_OPTIONS}
        scored_pages = page_scores(terms)
        scored_blocks = block_scores(terms)
        best_block = {}
        literal = Counter()
        hit_blocks = []
        for index, (number, block) in enumerate(blocks):
            # Weight literal hits by page idf so words on almost every page add almost nothing.
            # fsum: phrases is a set, and its order must not decide ties.
            hits = math.fsum(min(squeezed[index].count(phrase), 3) * phrase_idf(phrase)
                             for phrase in phrases)
            if hits:
                literal[number] += hits * (TITLE_HIT_WEIGHT if block["type"] in TITLE_BLOCK_TYPES else 1)
            if scored_blocks[index] > 0 or hits:
                best_block[number] = max(best_block.get(number, 0.0), scored_blocks[index])
                hit_blocks.append((-hits, -scored_blocks[index], index))
        rankings = [
            ([number for _, number in sorted((-score, number) for score, number in zip(scored_pages, numbers)
                                             if score > 0)], 1),
            (sorted(best_block, key=lambda number: (-best_block[number], number)), 1),
            (sorted(literal, key=lambda number: (-literal[number], number)), 2),
        ]
        fused = Counter()
        for ranking, weight in rankings:
            for rank, number in enumerate(ranking):
                fused[number] += weight / (RANK_FUSION_OFFSET + rank)
        ranked = sorted(fused, key=lambda number: (-fused[number], number))
        candidates[path] = {
            "pages": sorted(ranked),
            "ranked_pages": ranked,
            "block_ids": [blocks[index][1]["id"] for _, _, index in sorted(hit_blocks)[:FIELD_BLOCK_LIMIT]],
            "sections": [_section_from(anchor, rows) for anchor in ranked[:ANCHORS_PER_FIELD]],
        }
    return candidates


def _page_order(candidates: dict, numbers: list[int]) -> list[int]:
    """Front pages, each field's anchors, their sections, other hits, then all remaining pages."""
    ranked = [candidate["ranked_pages"] for candidate in candidates.values()]

    def at(rank: int) -> list[int]:
        return [pages[rank] for pages in ranked if rank < len(pages)]

    order = numbers[:FRONT_PAGES]
    for rank in range(ANCHORS_PER_FIELD):
        order += at(rank)
    for rank in range(ANCHORS_PER_FIELD):
        for candidate in candidates.values():
            if rank < len(candidate["sections"]):
                order += candidate["sections"][rank][:SECTION_PAGES]
    for rank in range(ANCHORS_PER_FIELD, max(map(len, ranked), default=0)):
        order += at(rank)
    return list(dict.fromkeys(order + numbers))


def build_task_context(
    parse_data: dict,
    schema: dict,
    *,
    budget_tokens: int,
    render_page: Callable[[dict], str],
    estimate_tokens: Callable[[str], int],
    render_document: Callable[[list[dict]], str] | None = None,
    query_overrides: dict[str, list[str]] | None = None,
) -> tuple[dict, dict]:
    """Return an independent context view and a reproducible selection trace.

    ``budget_tokens`` covers the source only. The caller must check the complete
    rendered prompt, including its schema, source wrappers and output reserve.
    The source binding remains the original ParseResult owned by the Job.
    A targeted reread passes fewer fields, which only changes the page order.
    """
    if type(budget_tokens) is not int or budget_tokens <= 0:
        raise TaskContextError("invalid_context_budget")
    rows = _page_rows(parse_data, render_page)
    if not rows or not any(row["text"].strip() for row in rows):
        raise TaskContextError("no_readable_source")
    queries = task_field_queries(schema)
    if not queries:
        raise TaskContextError("no_extract_fields")
    overrides = {}
    if query_overrides is not None:
        try:
            overrides = validate_query_overrides(query_overrides, queries)
        except ValueError as exc:
            raise TaskContextError(str(exc)) from None
    candidates = _field_candidates(queries, rows, overrides)
    numbers = [row["number"] for row in rows]
    gaps = [[left + 1, right - 1] for left, right in zip(numbers, numbers[1:]) if right > left + 1]

    def source_text(selected: set[int]) -> str:
        if render_document is not None:
            return render_document([row["page"] for row in rows if row["number"] in selected])
        return "\n\n".join(row["text"] for row in rows if row["number"] in selected)

    all_pages = set(numbers)
    if estimate_tokens(source_text(all_pages)) <= budget_tokens:
        selected = all_pages
    else:
        costs = {row["number"]: estimate_tokens(row["text"]) for row in rows}
        kept = []
        used = 0
        for number in _page_order(candidates, numbers):
            if used + costs[number] <= budget_tokens:
                kept.append(number)
                used += costs[number]
        # Document wrappers and shared headers change the total, so the render decides.
        while kept:
            excess = estimate_tokens(source_text(set(kept))) - budget_tokens
            if excess <= 0:
                break
            while excess > 0 and kept:
                excess -= costs[kept.pop()]
        selected = set(kept)
    text = source_text(selected)
    if not any(row["text"].strip() for row in rows if row["number"] in selected):
        raise TaskContextError("context_budget_exhausted")
    tokens = estimate_tokens(text)

    unresolved = {}
    for path, candidate in candidates.items():
        sections = candidate["sections"]
        if not candidate["pages"]:
            unresolved[path] = "no_lexical_match"
        elif candidate["ranked_pages"][0] not in selected:
            unresolved[path] = "candidate_range_exceeds_budget"
        elif any(not set(section).issubset(selected) for section in sections):
            unresolved[path] = "open_boundary"
        elif any(section[0] <= start <= section[-1] for section in sections for start, _ in gaps):
            unresolved[path] = "source_range_has_gap"
    selected_blocks = [block["id"] for row in rows if row["number"] in selected for block in row["blocks"]]
    omitted_blocks = [block["id"] for row in rows if row["number"] not in selected for block in row["blocks"]]
    trace = {
        "version": CONTEXT_VERSION,
        "mode": "whole" if selected == all_pages else "selected",
        "selection_method": "field_ranked_page_fill_v1",
        "retrieval": "bm25_cjk_bigram_grep_v2",
        "field_queries": {path: " ".join([query, *overrides.get(path, [])]) for path, query in queries.items()},
        "query_overrides": overrides,
        "field_candidates": candidates,
        "root_instruction_sha256": fingerprint(schema.get("description") or ""),
        "selected_pages": sorted(selected),
        "omitted_pages": sorted(all_pages - selected),
        "selected_blocks": selected_blocks,
        "omitted_blocks": omitted_blocks,
        "block_reference_scope": "page_body_rendering",
        "unresolved": unresolved,
        "source_page_gaps": gaps,
        "uninterpreted_pages": [row["number"] for row in rows
                                if any(block["uninterpreted"] or block["type"] in VISUAL_BLOCK_TYPES
                                       for block in row["blocks"])],
        "unverified_provenance_pages": [row["number"] for row in rows
                                if any(block["source"] == "unknown" for block in row["blocks"])],
        "semantic_completeness": "unverified",
        "source_document_hash": (parse_data.get("engine") or {}).get("source_document_hash"),
        "source_parse_sha256": fingerprint(parse_data),
        "selected_text_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "selected_text_format": "render_document_v1" if render_document is not None else "render_page_join_double_newline_v1",
        "selection_tokens": tokens,
        "budget_tokens": budget_tokens,
    }
    view = deepcopy({key: value for key, value in parse_data.items() if key != "pages"})
    view["pages"] = [deepcopy(row["page"]) for row in rows if row["number"] in selected]
    view["markdown"] = text
    return view, trace


def build_task_navigation(trace: dict, visible_blocks: dict[str, dict]) -> dict[str, list[dict]]:
    """Keep at most two ranked addresses per field from the actual source index."""
    navigation = {}
    for path, candidate in trace["field_candidates"].items():
        anchors = []
        seen = set()
        for block_id in candidate["block_ids"]:
            if block_id in seen or block_id not in visible_blocks:
                continue
            seen.add(block_id)
            anchors.append({"page_no": visible_blocks[block_id]["page_no"], "block_id": block_id})
            if len(anchors) == 2:
                break
        navigation[path] = anchors
    return navigation


def context_read_state(
    trace: dict,
    consumed_block_ids: set[str],
    full_visible_blocks: dict[str, dict],
    *,
    whole_source: bool = True,
) -> dict[str, dict]:
    """Report source consumption without treating retrieval hits as completeness.

    ``whole_source`` is False when only some pages were parsed, so reading every block is not a full read.
    """
    full_ids = set(full_visible_blocks)
    consumed = full_ids.intersection(consumed_block_ids)
    if whole_source and full_ids and consumed == full_ids:
        return {path: {"coverage": "full"} for path in trace["field_candidates"]}

    consumed_pages = {full_visible_blocks[block_id]["page_no"] for block_id in consumed}
    states = {}
    for path, candidate in trace["field_candidates"].items():
        sections = {number for section in candidate["sections"] for number in section}
        if not sections & consumed_pages:
            states[path] = {"coverage": "not_read", "reason":
                            "no_lexical_match" if not candidate["pages"] else "candidate_ranges_not_read"}
        elif sections <= consumed_pages:
            states[path] = {"coverage": "partial", "reason": "source_not_fully_read"}
        else:
            # A returned value may still be incomplete: a top-ranked section continues unread.
            states[path] = {"coverage": "partial", "reason": "open_boundary"}
    return states
