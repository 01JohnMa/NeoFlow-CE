import copy
import hashlib
import json
from pathlib import Path

import pytest

from services.extract_context import (
    TaskContextError,
    build_task_context,
    build_task_navigation,
    context_read_state,
)
from services.schema_queries import task_field_queries


def page(number, *entries):
    return {
        "page_no": number,
        "blocks": [
            {"id": f"p{number}-b{index}", "type": kind, "text": text,
             "reading_order": index, "source": "native-text"}
            for index, (kind, text) in enumerate(entries, 1)
        ],
    }


def render(page_data):
    return "\n".join(
        f"[{block['id']}] {block.get('text') or block.get('table_html') or ''}"
        for block in page_data.get("blocks", [])
        if block["type"] not in {"header", "footer"}
    )


def select(pages, properties=None, budget=10000):
    source = {"pages": pages, "engine": {"source_document_hash": "source-sha"},
              "markdown": "original full markdown"}
    schema = {"type": "object", "properties": properties or {"付款日期": {"type": "string"}}}
    return build_task_context(source, schema, budget_tokens=budget,
                              render_page=render, estimate_tokens=len)


def test_task_queries_deduplicate_labels():
    schema = {"type": "object", "description": "All fields have unrelated global instructions",
              "properties": {"付款日期": {"type": "string", "description": "付款日期"}}}
    assert task_field_queries(schema) == {"付款日期": "付款日期"}


def test_task_queries_include_nested_array_fields_and_escape_paths():
    schema = {"properties": {"a/b": {"type": "array", "description": "商品",
              "items": {"type": "object", "properties": {
                  "unit_price": {"type": "number", "description": "单价"},
                  "status": {"type": "string", "enum": ["active", "paused"]}}}}}}
    queries = task_field_queries(schema)
    assert "商品" in queries["a~1b/*/unit_price"]
    assert "单价" in queries["a~1b/*/unit_price"]
    assert "active paused" in queries["a~1b/*/status"]


def test_parent_field_description_is_available_to_nested_queries():
    schema = {"description": "global policy", "properties": {
        "contact": {"type": "object", "description": "采购负责人", "properties": {
            "phone": {"type": "string"}}}}}
    assert task_field_queries(schema) == {"contact/phone": "contact/phone 采购负责人"}


def test_short_document_keeps_whole_source_and_records_no_match():
    pages = [page(1, ("text", "合同名称：测试")), page(2, ("text", "此处只有地址"))]
    selected, trace = select(pages)
    assert trace["mode"] == "whole"
    assert trace["selected_pages"] == [1, 2]
    assert trace["unresolved"] == {"付款日期": "no_lexical_match"}
    assert selected["pages"] == pages


def test_available_text_with_unknown_provenance_remains_retrievable():
    available = page(2, ("paragraph_title", "Details"), ("text", "付款日期与计算公式 $x^{2}$"))
    available["blocks"][1]["source"] = "unknown"
    pages = [page(1, ("paragraph_title", "Document")), available,
             page(3, ("paragraph_title", "Appendix"), ("text", "Unrelated " * 100))]
    budget = len("\n\n".join(render(p) for p in pages[:2]))
    selected, trace = select(pages, budget=budget)
    assert trace["field_candidates"]["付款日期"]["pages"] == [2]
    assert 2 in trace["selected_pages"]
    assert selected["pages"][1]["blocks"][1]["source"] == "unknown"
    assert trace["uninterpreted_pages"] == []
    assert trace["unverified_provenance_pages"] == [2]


def test_uninterpreted_formula_placeholder_does_not_create_a_retrieval_hit():
    placeholder = page(1, ("equation", "付款日期 visual placeholder"))
    placeholder["blocks"][0]["source"] = "unknown"
    source = {"pages": [placeholder], "engine": {"image_placeholders": ["p1-b1"]}}
    schema = {"type": "object", "properties": {"付款日期": {"type": "string"}}}
    _, trace = build_task_context(source, schema, budget_tokens=1000,
                                  render_page=render, estimate_tokens=len)
    assert trace["field_candidates"]["付款日期"]["pages"] == []


def test_fitting_document_keeps_unmatched_fields_source_without_descriptions():
    pages = [page(1, ("paragraph_title", "Project")),
             page(2, ("paragraph_title", "Project details"), ("text", "Project ALPHA")),
             page(3, ("paragraph_title", "Operations"), ("text", "Work will occur at 15 locations.")),
             page(4, ("paragraph_title", "Appendix"), ("text", "Final required condition."))]
    selected, trace = select(pages, {"project": {"type": "string"},
                                     "site_count": {"type": "integer"}})
    assert trace["mode"] == "whole"
    assert trace["selected_pages"] == [1, 2, 3, 4]
    assert trace["omitted_pages"] == []
    assert trace["unresolved"]["site_count"] == "no_lexical_match"
    assert "15 locations" in selected["markdown"]
    assert "Final required condition" in selected["markdown"]


def test_late_heading_keeps_preceding_continuation_when_over_budget():
    pages = [page(1, ("paragraph_title", "Document")),
             page(2, ("paragraph_title", "Criteria"), ("list", "1. First condition.")),
             page(3, ("header", "Repeated header"), ("list", "2. Mandatory final condition."),
                  ("paragraph_title", "Analysis"), ("text", "Analysis follows.")),
             page(4, ("paragraph_title", "Appendix"), ("text", "Unrelated " * 100))]
    budget = len("\n\n".join(render(p) for p in pages[:3]))
    selected, trace = select(pages, {"criteria": {"type": "string"}}, budget=budget)
    assert trace["selected_pages"] == [1, 2, 3]
    assert trace["field_candidates"]["criteria"]["sections"] == [[2, 3]]
    assert "Mandatory final condition" in selected["markdown"]
    assert "Analysis follows" in selected["markdown"]
    assert trace["selection_tokens"] <= budget


def test_over_budget_context_retains_multiple_ranges_for_each_field():
    pages = [page(1, ("paragraph_title", "Document")),
             page(2, ("paragraph_title", "Alpha"), ("text", "First alpha fact.")),
             page(3, ("paragraph_title", "Beta"), ("text", "First beta fact.")),
             page(4, ("paragraph_title", "Alpha"), ("text", "Second alpha fact.")),
             page(5, ("paragraph_title", "Beta"), ("text", "Second beta fact.")),
             page(6, ("paragraph_title", "Appendix"), ("text", "Unrelated " * 100))]
    budget = len("\n\n".join(render(p) for p in pages[:5]))
    selected, trace = select(pages, {"alpha": {"type": "string"}, "beta": {"type": "string"}},
                             budget=budget)
    assert trace["selected_pages"] == [1, 2, 3, 4, 5]
    assert "Second alpha fact" in selected["markdown"]
    assert "Second beta fact" in selected["markdown"]
    assert trace["selection_tokens"] <= budget


def test_over_budget_context_interleaves_fields_before_second_candidates():
    pages = [page(1, ("paragraph_title", "Document")),
             page(2, ("paragraph_title", "Alpha"), ("text", "First fact.")),
             page(3, ("paragraph_title", "Alpha"), ("text", "Other fact.")),
             page(4, ("paragraph_title", "Beta"), ("text", "First fact.")),
             page(5, ("paragraph_title", "Appendix"), ("text", "Unrelated " * 100))]
    budget = len("\n\n".join(render(pages[index]) for index in (0, 1, 3)))
    _, trace = select(pages, {"alpha": {"type": "string"}, "beta": {"type": "string"}},
                      budget=budget)
    assert trace["selected_pages"] == [1, 2, 4]
    assert trace["field_candidates"]["alpha"]["ranked_pages"] == [2, 3]
    assert trace["unresolved"] == {"alpha": "open_boundary"}


def test_header_before_leading_title_still_starts_a_new_section():
    pages = [page(1, ("paragraph_title", "Document"), ("text", "Unrelated " * 100)),
             page(2, ("header", "Shared header"), ("paragraph_title", "Criteria"), ("text", "Required fact."))]
    selected, trace = select(pages, {"criteria": {"type": "string"}}, budget=100)
    assert trace["selected_pages"] == [2]
    assert trace["field_candidates"]["criteria"]["sections"] == [[2]]
    assert "Required fact" in selected["markdown"]


def test_document_source_audit_distinguishes_body_blocks_from_headers_and_footers():
    from services.extract_service import render_document_source, render_page_source

    pages = [page(1, ("header", "Shared header"), ("paragraph_title", "Contract"), ("text", "Terms")),
             page(2, ("header", "Shared header"), ("text", "Continuation"), ("footer", "Version 1"))]
    selected, trace = build_task_context({"pages": pages},
        {"properties": {"contract": {"type": "string"}}}, budget_tokens=10000,
        render_page=render_page_source, render_document=render_document_source, estimate_tokens=len)
    source = render_document_source(selected["pages"])
    assert source.count("Shared header") == 1
    assert "[p1-b1|页眉] Shared header" in source
    assert "[p2-b3|页脚] Version 1" in source
    assert trace["selected_text_sha256"] == hashlib.sha256(source.encode()).hexdigest()
    assert trace["block_reference_scope"] == "page_body_rendering"
    assert trace["selected_blocks"] == ["p1-b2", "p1-b3", "p2-b2"]


def test_selected_section_preserves_cross_page_list_and_unnumbered_last_item():
    pages = [page(1, ("paragraph_title", "采购合同")),
             page(2, ("paragraph_title", "交付要求"), ("list", "1. 包装完好")),
             page(3, ("list", "2. 保留凭证"), ("text", "此外须附全部附件。")),
             page(4, ("paragraph_title", "其他事项"), ("text", "无关内容" * 100))]
    budget = len("\n\n".join(render(p) for p in pages[:3]))
    selected, trace = select(pages, {"交付要求": {"type": "string"}}, budget=budget)
    assert trace["mode"] == "selected"
    assert trace["selected_pages"] == [1, 2, 3]
    assert trace["field_candidates"]["交付要求"]["sections"] == [[2, 3]]
    assert "全部附件" in selected["markdown"]
    assert trace["omitted_pages"] == [4]
    assert trace["semantic_completeness"] == "unverified"


def test_table_header_and_continuation_stay_in_one_section():
    pages = [page(1, ("paragraph_title", "Contract")),
             page(2, ("paragraph_title", "Pricing"), ("table", "Product | Amount | Unit")),
             page(3, ("table", "Second product | 12 | USD")),
             page(4, ("paragraph_title", "Appendix"), ("text", "Other material" * 100))]
    budget = len("\n\n".join(render(p) for p in pages[:3]))
    _, trace = select(pages, {"amount": {"type": "number"}}, budget=budget)
    assert trace["selected_pages"] == [1, 2, 3]
    assert trace["field_candidates"]["amount"]["sections"] == [[2, 3]]


def test_over_budget_repeated_entities_keep_all_fitting_pages():
    pages = [page(1, ("paragraph_title", "Directory")),
             page(2, ("paragraph_title", "Team A"), ("text", "负责人 Alice 电话 111")),
             page(3, ("paragraph_title", "Index")),
             page(4, ("paragraph_title", "Team B"), ("text", "负责人 Bob 电话 222")),
             page(5, ("paragraph_title", "End"), ("text", "Unrelated " * 100))]
    budget = len("\n\n".join(render(pages[index]) for index in (0, 1, 3)))
    _, trace = select(pages, {"负责人": {"type": "string"}, "电话": {"type": "string"}}, budget=budget)
    assert trace["selected_pages"] == [1, 2, 4]
    assert trace["field_candidates"]["负责人"]["ranked_pages"] == [2, 4]
    assert trace["selection_method"] == "field_ranked_page_fill_v1"
    assert trace["unresolved"] == {}


def test_over_budget_ranking_prioritizes_later_stronger_match():
    pages = [page(1, ("paragraph_title", "Directory")),
             page(2, ("paragraph_title", "Preface")),
             page(3, ("paragraph_title", "Contact"), ("text", "manager Alice")),
             page(4, ("paragraph_title", "Manager phone"), ("text", "Bob 222")),
             page(5, ("paragraph_title", "Appendix"))]
    budget = len("\n\n".join(render(pages[index]) for index in (0, 1, 3)))
    _, trace = select(pages, {"manager_phone": {"type": "string"}}, budget=budget)
    assert trace["field_candidates"]["manager_phone"]["ranked_pages"] == [4, 3]
    assert trace["selected_pages"] == [1, 2, 4]
    assert trace["unresolved"] == {"manager_phone": "open_boundary"}


def test_fields_share_a_selected_page_without_duplicate_blocks():
    pages = [page(1, ("paragraph_title", "Directory")),
             page(2, ("paragraph_title", "Manager phone"), ("text", "Alice 111")),
             page(3, ("paragraph_title", "Contact"), ("text", "manager Bob phone 222")),
             page(4, ("paragraph_title", "Appendix"))]
    budget = len("\n\n".join(render(p) for p in pages[:2]))
    _, trace = select(pages, {"manager": {"type": "string"}, "phone": {"type": "string"}}, budget=budget)
    assert trace["selected_pages"] == [1, 2]
    assert trace["selected_blocks"] == ["p1-b1", "p2-b1", "p2-b2"]
    assert trace["field_candidates"]["manager"]["ranked_pages"][0] == 2
    assert trace["field_candidates"]["phone"]["ranked_pages"][0] == 2


def test_page_too_large_for_the_limit_is_skipped_and_later_pages_still_fill():
    pages = [page(1, ("paragraph_title", "Intro")),
             page(2, ("paragraph_title", "Manager phone"), ("text", "A" * 300)),
             page(3, ("text", "Final required condition")),
             page(4, ("paragraph_title", "Directory"), ("text", "manager phone Bob 222")),
             page(5, ("paragraph_title", "Other"), ("text", "manager Carol"))]
    _, trace = select(pages, {"manager_phone": {"type": "string"}}, budget=160)
    assert trace["selected_pages"] == [1, 3, 4, 5]
    assert trace["omitted_pages"] == [2]
    assert trace["mode"] == "selected"
    assert trace["unresolved"]["manager_phone"] in {"open_boundary", "candidate_range_exceeds_budget"}


def test_section_cut_by_the_limit_is_reported_as_open_boundary():
    pages = [page(1, ("paragraph_title", "Intro")),
             page(2, ("paragraph_title", "付款日期"), ("text", "A" * 80)),
             page(3, ("text", "B" * 80)),
             page(4, ("paragraph_title", "End"))]
    selected, trace = select(pages, budget=120)
    assert trace["selected_pages"] == [1, 2]
    assert trace["selection_tokens"] <= 120
    assert trace["field_candidates"]["付款日期"]["sections"] == [[2, 3]]
    assert trace["unresolved"]["付款日期"] == "open_boundary"
    read = {block_id: {"page_no": int(block_id[1]), "type": "text", "body": "x"}
            for block_id in ("p1-b1", "p2-b1", "p2-b2", "p3-b1", "p4-b1")}
    assert context_read_state(trace, set(trace["selected_blocks"]), read) == {
        "付款日期": {"coverage": "partial", "reason": "open_boundary"},
    }
    assert context_read_state(trace, set(trace["selected_blocks"]) | {"p3-b1"}, read) == {
        "付款日期": {"coverage": "partial", "reason": "source_not_fully_read"},
    }


def test_oversized_page_no_longer_fails_the_document():
    pages = [page(1, ("paragraph_title", "Criteria"), ("list", "1) Eligibility begins here")),
             page(2, ("list", "2) Mandatory final condition"), ("text", "Continuation " * 500)),
             page(3, ("paragraph_title", "Appendix"))]
    selected, trace = select(pages, {"criteria": {"type": "string"}}, budget=200)
    assert trace["selected_pages"] == [1, 3]
    assert "Eligibility begins here" in selected["markdown"]
    assert trace["unresolved"] == {"criteria": "open_boundary"}


def test_long_document_without_titles_completes_and_marks_the_cut():
    pages = [page(number, ("text", f"第{number}页 付款日期 正文")) for number in range(1, 301)]
    budget = len("\n\n".join(render(p) for p in pages[:100]))
    _, trace = select(pages, budget=budget)
    assert trace["mode"] == "selected"
    assert 0 < len(trace["selected_pages"]) <= 100
    assert trace["selection_tokens"] <= budget
    assert trace["unresolved"]["付款日期"] == "open_boundary"


def test_document_wrappers_count_against_the_limit():
    pages = [page(1, ("paragraph_title", "Intro")),
             page(2, ("paragraph_title", "付款日期"), ("text", "A" * 30)),
             page(3, ("text", "B" * 30)),
             page(4, ("paragraph_title", "End"))]
    plain = "\n\n".join(render(p) for p in pages[:3])
    document_renderer = lambda chosen: "Document wrapper\n" + "\n\n".join(render(p) for p in chosen)
    selected, trace = build_task_context({"pages": pages},
        {"properties": {"付款日期": {"type": "string"}}},
        budget_tokens=len(plain), render_page=render, estimate_tokens=len,
        render_document=document_renderer)
    assert trace["selected_pages"] == [1, 2]
    actual = document_renderer(selected["pages"])
    assert trace["selection_tokens"] == len(actual) <= len(plain)
    assert trace["selected_text_sha256"] == hashlib.sha256(actual.encode()).hexdigest()
    assert trace["selected_text_format"] == "render_document_v1"


def test_no_match_fills_pages_in_document_order_with_no_truncation():
    pages = [page(1, ("paragraph_title", "One"), ("text", "A" * 40)),
             page(2, ("paragraph_title", "Two"), ("text", "B" * 40)),
             page(3, ("paragraph_title", "Three"), ("text", "C" * 40))]
    selected, trace = select(pages, budget=70)
    assert trace["mode"] == "selected"
    assert trace["selection_tokens"] <= 70
    assert selected["pages"] == [pages[0]]
    assert trace["unresolved"]["付款日期"] == "no_lexical_match"


def test_unknown_source_cannot_establish_candidate_evidence():
    unknown = page(2, ("image", "付款日期 image placeholder"))
    unknown["blocks"][0]["source"] = "unknown"
    _, trace = select([page(1, ("paragraph_title", "Document")), unknown,
                       page(3, ("paragraph_title", "End"))])
    assert trace["unresolved"]["付款日期"] == "no_lexical_match"
    assert trace["uninterpreted_pages"] == [2]


def test_generated_block_references_do_not_become_retrieval_evidence():
    _, trace = select([page(1, ("paragraph_title", "Intro")), page(2, ("text", "Source")),
                       page(3, ("paragraph_title", "End"))], {"p2": {"type": "string"}})
    assert trace["field_candidates"]["p2"]["pages"] == []
    assert trace["unresolved"]["p2"] == "no_lexical_match"


def test_trace_matches_rendered_input_and_inputs_are_unchanged():
    pages = [page(3, ("paragraph_title", "End")), page(1, ("paragraph_title", "Doc")),
             page(2, ("paragraph_title", "付款日期"), ("text", "2030-01-02"), ("footer", "footer"))]
    source = {"pages": pages, "engine": {"source_document_hash": "sha"}}
    schema = {"properties": {"付款日期": {"type": "string"}}}
    before = copy.deepcopy((source, schema))
    selected, trace = build_task_context(source, schema, budget_tokens=1000,
                                         render_page=render, estimate_tokens=len)
    actual = "\n\n".join(render(p) for p in selected["pages"])
    assert trace["selected_text_sha256"] == hashlib.sha256(actual.encode()).hexdigest()
    assert trace["selection_tokens"] == len(actual)
    assert trace["selected_blocks"] == ["p1-b1", "p2-b1", "p2-b2", "p3-b1"]
    assert trace["source_document_hash"] == "sha"
    assert (source, schema) == before
    json.dumps(trace, ensure_ascii=False)


@pytest.mark.parametrize("budget", [0, -1, True, 1.5])
def test_invalid_budget_is_rejected(budget):
    with pytest.raises(TaskContextError, match="invalid_context_budget"):
        select([page(1, ("text", "Some source"))], budget=budget)


def test_duplicate_page_identity_is_rejected():
    with pytest.raises(TaskContextError, match="invalid_page_identity"):
        select([page(1, ("text", "One")), page(1, ("text", "Two"))])


def test_duplicate_block_identity_is_rejected():
    source = page(1, ("text", "One"), ("text", "Two"))
    source["blocks"][1]["id"] = source["blocks"][0]["id"]
    with pytest.raises(TaskContextError, match="duplicate_block_identity"):
        select([source])


def test_empty_source_and_budget_that_fits_no_page_are_explicit_failures():
    with pytest.raises(TaskContextError, match="no_readable_source"):
        select([page(1)])
    with pytest.raises(TaskContextError, match="context_budget_exhausted"):
        select([page(1, ("text", "A" * 100))], budget=2)


def test_gaps_in_physical_pages_are_visible_in_selected_scope():
    _, trace = select([page(1, ("paragraph_title", "付款日期")), page(3, ("text", "续页")),
                       page(4, ("paragraph_title", "End"))])
    assert trace["source_page_gaps"] == [[2, 2]]
    assert trace["unresolved"]["付款日期"] == "source_range_has_gap"


def test_real_normalizer_fixture_renders_context_from_blocks():
    from services.extract_service import render_page_source
    from services.mineru_task_normalizer import normalize_task_middle

    fixture = Path(__file__).parents[1] / "fixtures/mineru_task/txt-middle.json"
    source = normalize_task_middle(json.loads(fixture.read_text())).to_dict()
    schema = {"properties": {"Project name": {"type": "string"}}}
    selected, trace = build_task_context(source, schema, budget_tokens=1000,
                                         render_page=render_page_source, estimate_tokens=len)
    assert source["pages"][0]["markdown"] is None
    assert "ORCHID TEST" in selected["markdown"]
    assert trace["field_candidates"]["Project name"]["block_ids"] == ["p1-b1"]
    assert trace["selected_blocks"] == ["p1-b1"]


def test_navigation_uses_two_ranked_visible_addresses_without_source_values():
    trace = {"field_candidates": {
        "a~1b/*/value": {"block_ids": ["hidden", "late", "late", "early", "extra"]},
        "absent": {"block_ids": []},
    }}
    visible = {
        "early": {"page_no": 2, "type": "table", "body": "Amount | 12 | USD"},
        "late": {"page_no": 4, "type": "paragraph_title", "body": "Payment"},
        "extra": {"page_no": 5, "type": "text", "body": "Additional amount"},
    }
    before = copy.deepcopy((trace, visible))
    assert build_task_navigation(trace, visible) == {
        "a~1b/*/value": [{"page_no": 4, "block_id": "late"},
                          {"page_no": 2, "block_id": "early"}],
        "absent": [],
    }
    assert (trace, visible) == before


def test_full_read_requires_the_actual_visible_header_and_covers_unmatched_fields():
    _, trace = select([page(1, ("header", "Shared header"), ("text", "Alpha fact")),
                       page(2, ("text", "Other material"))],
                      {"alpha": {"type": "string"}, "missing": {"type": "string"}})
    full_visible = {
        "p1-b1": {"page_no": 1, "type": "header", "body": "Shared header"},
        "p1-b2": {"page_no": 1, "type": "text", "body": "Alpha fact"},
        "p2-b1": {"page_no": 2, "type": "text", "body": "Other material"},
    }
    assert context_read_state(trace, set(trace["selected_blocks"]), full_visible) == {
        "alpha": {"coverage": "partial", "reason": "source_not_fully_read"},
        "missing": {"coverage": "not_read", "reason": "no_lexical_match"},
    }
    assert context_read_state(trace, set(full_visible), full_visible) == {
        "alpha": {"coverage": "full"}, "missing": {"coverage": "full"},
    }


def test_partial_read_uses_candidate_sections_and_never_unknown_block_ids():
    trace = {"field_candidates": {
        "criteria": {"pages": [2], "sections": [[2, 3]]},
        "payment": {"pages": [4], "sections": [[4]]},
    }, "unresolved": {"criteria": "open_boundary"}}
    full_visible = {
        "anchor": {"page_no": 2, "type": "paragraph_title", "body": "Criteria"},
        "continuation": {"page_no": 3, "type": "list", "body": "Final condition"},
        "payment": {"page_no": 4, "type": "text", "body": "Payment"},
    }
    assert context_read_state(trace, {"continuation", "unknown"}, full_visible) == {
        "criteria": {"coverage": "partial", "reason": "open_boundary"},
        "payment": {"coverage": "not_read", "reason": "candidate_ranges_not_read"},
    }
    assert context_read_state(trace, {"anchor", "continuation"}, full_visible)["criteria"] == {
        "coverage": "partial", "reason": "source_not_fully_read",
    }
    assert all(state["coverage"] == "not_read" for state in
               context_read_state(trace, {"unknown"}, full_visible).values())
    assert all(state["coverage"] == "not_read" for state in
               context_read_state(trace, set(), {}).values())


def test_whole_source_false_skips_the_all_read_shortcut():
    # 智能体选页绑定的解析（ADR-0036）：即使解析出来的块全读过也不是全文已读。
    trace = {"field_candidates": {
        "criteria": {"pages": [2], "sections": [[2, 3]]},
        "payment": {"pages": [4], "sections": [[4]]},
    }}
    full_visible = {
        "anchor": {"page_no": 2, "type": "paragraph_title", "body": "Criteria"},
        "continuation": {"page_no": 3, "type": "list", "body": "Final condition"},
        "payment": {"page_no": 4, "type": "text", "body": "Payment"},
    }
    assert context_read_state(
        trace, set(full_visible), full_visible, whole_source=False,
    ) == {
        "criteria": {"coverage": "partial", "reason": "source_not_fully_read"},
        "payment": {"coverage": "partial", "reason": "source_not_fully_read"},
    }
    # 默认（整份解析）保持现在的全读捷径。
    assert context_read_state(trace, set(full_visible), full_visible) == {
        "criteria": {"coverage": "full"}, "payment": {"coverage": "full"},
    }


def test_reread_fields_read_the_whole_document_when_it_fits():
    pages = [page(1, ("paragraph_title", "Document")),
             page(2, ("paragraph_title", "Criteria"), ("table", "Number | Condition")),
             page(3, ("table", "2 | Final condition")),
             page(4, ("paragraph_title", "Criteria"), ("text", "Second section")),
             page(5, ("paragraph_title", "Appendix"), ("text", "Other"))]
    source = {"pages": pages, "engine": {"source_document_hash": "original-sha"}}
    before = copy.deepcopy(source)
    selected, trace = build_task_context(source, {"properties": {"criteria": {"type": "string"}}},
        budget_tokens=10000, render_page=render, estimate_tokens=len)
    assert trace["mode"] == "whole"
    assert trace["selected_pages"] == [1, 2, 3, 4, 5]
    assert trace["field_candidates"]["criteria"]["sections"] == [[2, 3], [4]]
    assert "Final condition" in selected["markdown"]
    assert trace["source_document_hash"] == "original-sha"
    assert source == before


def test_fewer_fields_only_change_which_pages_come_first():
    pages = [page(1, ("paragraph_title", "Document")),
             page(2, ("paragraph_title", "Preface")),
             page(3, ("paragraph_title", "Alpha"), ("text", "Alpha fact")),
             page(4, ("paragraph_title", "Beta"), ("text", "Beta fact")),
             page(5, ("paragraph_title", "End"))]
    budget = len("\n\n".join(render(pages[index]) for index in (0, 1, 2)))
    _, both = select(pages, {"alpha": {"type": "string"}, "beta": {"type": "string"}}, budget=budget)
    _, only_beta = select(pages, {"beta": {"type": "string"}}, budget=budget)
    assert both["selected_pages"] == [1, 2, 3]
    assert only_beta["selected_pages"] == [1, 2, 4]


def test_reread_without_matches_still_fills_source():
    pages = [page(1, ("text", "Unrelated material"))]
    selected, trace = select(pages, {"missing": {"type": "string"}})
    assert selected["pages"] == pages
    assert trace["unresolved"] == {"missing": "no_lexical_match"}


def test_reworded_label_and_planner_phrase_reach_the_answer_page():
    pages = [page(1, ("paragraph_title", "封面")),
             page(2, ("paragraph_title", "研究概述"), ("text", "本研究为随机试验。")),
             page(3, ("paragraph_title", "疗效评价"), ("text", "主要终点为无进展生存期。")),
             page(4, ("text", "安全性观察项目。"))]
    schema = {"properties": {"primary_endpoint": {"type": "string", "description": "主要终点指标"}}}
    _, reworded = select(pages, schema["properties"])
    assert reworded["field_candidates"]["primary_endpoint"]["ranked_pages"][0] == 3
    _, planned = build_task_context({"pages": pages}, schema, budget_tokens=10000, render_page=render,
                                    estimate_tokens=len, query_overrides={"primary_endpoint": ["疗效评价"]})
    assert planned["field_candidates"]["primary_endpoint"]["ranked_pages"][0] == 3


def test_rare_description_terms_outrank_words_repeated_on_every_page():
    repeated = "the in of and form " * 20
    pages = [page(number, ("paragraph_title", f"Article {number}"), ("text", repeated))
             for number in range(1, 20)]
    pages.append(page(20, ("table", "Settlement due 2030-01-02 | 120.00 USD")))
    properties = {"settlement_date": {
        "type": "string", "description": "The settlement due date in the contract form"}}
    budget = len("\n\n".join(render(p) for p in (pages[0], pages[1], pages[18])))
    _, trace = select(pages, properties, budget=budget)
    candidate = trace["field_candidates"]["settlement_date"]
    assert candidate["ranked_pages"][0] == 20
    assert 20 in trace["selected_pages"]
    assert trace["retrieval"] == "bm25_cjk_bigram_grep_v2"


def test_short_chinese_override_still_ranks_the_answer_page_first():
    repeated = "合同金额与付款条款约定如下。" * 20
    pages = [page(number, ("paragraph_title", f"第{number}条"), ("text", repeated))
             for number in range(1, 20)]
    pages.append(page(20, ("table", "结算日期：2030-01-02")))
    budget = len("\n\n".join(render(p) for p in (pages[0], pages[1], pages[18])))
    _, trace = build_task_context(
        {"pages": pages}, {"type": "object", "properties": {"settlement_date": {"type": "string"}}},
        budget_tokens=budget, render_page=render, estimate_tokens=len,
        query_overrides={"settlement_date": ["结算日期"]})
    candidate = trace["field_candidates"]["settlement_date"]
    assert candidate["ranked_pages"][0] == 20
    assert 20 in trace["selected_pages"]


def test_page_opening_with_a_title_ends_the_section_before_it():
    pages = [page(1, ("paragraph_title", "Criteria"), ("text", "first")),
             page(2, ("text", "second")),
             page(3, ("text", "tail above the next title"), ("paragraph_title", "Next"), ("text", "other")),
             page(4, ("text", "later")),
             page(5, ("paragraph_title", "Criteria part two"))]
    _, trace = select(pages, {"criteria": {"type": "string"}})
    assert trace["field_candidates"]["criteria"]["sections"] == [[1, 2, 3], [5]]


def test_whole_selection_is_byte_identical_to_the_full_render():
    from services.extract_service import render_document_source, render_page_source

    pages = [page(1, ("header", "Shared"), ("paragraph_title", "Contract"), ("text", "Terms")),
             page(2, ("header", "Shared"), ("text", "Continuation")),
             page(3, ("text", "Page without any field hit"))]
    full = render_document_source(pages)
    selected, trace = build_task_context({"pages": pages}, {"properties": {"contract": {"type": "string"}}},
        budget_tokens=len(full), render_page=render_page_source, render_document=render_document_source,
        estimate_tokens=len)
    assert trace["mode"] == "whole"
    assert selected["markdown"] == full
