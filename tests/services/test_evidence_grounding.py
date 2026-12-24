"""Read-time grounding: compact evidence + ParseResult geometry → page boxes."""

from services.evidence import compact_task_evidence, verify_task_evidence
from services.evidence_grounding import ground_evidence
from services.extract_service import _block_body, render_document_source_with_blocks


def _page(page_no, blocks, *, width=816.0, height=1056.0, space="pixel"):
    return {"page_no": page_no, "width": width, "height": height, "coordinate_space": space, "blocks": blocks}


def _block(block_id, text, bbox, *, type_="text", order=1, **extra):
    return {"id": block_id, "type": type_, "bbox": bbox, "text": text, "reading_order": order, **extra}


PARSE = {
    "pages": [
        _page(1, [
            _block("p1-b1", "临床试验方案", [81.6, 52.8, 734.4, 105.6], type_="header"),
            _block("p1-b2", "研究分期：III期，多中心", [81.6, 211.2, 408.0, 264.0], order=2),
        ]),
        _page(2, [
            _block("p2-b1", "样本量：计划入组 68 例受试者。", [0, 0, 500, 500]),
        ], width=1000, height=1000, space="normalized-1000"),
        _page(3, [_block("p3-b1", "附录正文", [], order=1)], width=0, height=0, space="unavailable"),
    ]
}


def test_pixel_boxes_become_page_fractions_with_snippet():
    evidence = {"/phase": {"state": "supported", "reason": None,
                           "supports": [{"page_no": 1, "block_id": "p1-b2", "start": 5, "end": 9}]}}
    out = ground_evidence(evidence, PARSE, block_body=_block_body)
    (ref,) = out["fields"]["/phase"]["supports"]
    assert ref["bbox"] == [0.1, 0.2, 0.5, 0.25]
    assert ref["text"] == "III期"
    assert ref["granularity"] == "span" and ref["box_precision"] == "block"
    assert out["coordinate_space"] == "page_fraction"
    assert out["pages"] == {"1": {"width": 816.0, "height": 1056.0, "coordinate_space": "pixel"}}
    assert out["summary"] == {"paths": 1, "supported": 1, "supported_with_box": 1, "unmatched_refs": 0}


def test_normalized_1000_pages_use_same_fraction_space():
    evidence = {"/sample_size": {"state": "supported", "reason": None,
                                 "supports": [{"page_no": 2, "block_id": "p2-b1", "granularity": "block",
                                               "start": 0, "end": 16}]}}
    (ref,) = ground_evidence(evidence, PARSE)["fields"]["/sample_size"]["supports"]
    assert ref["bbox"] == [0.0, 0.0, 0.5, 0.5]
    assert ref["granularity"] == "block"
    assert "text" not in ref                          # no projection supplied


def test_missing_geometry_keeps_reference_without_box():
    evidence = {"/appendix": {"state": "supported", "reason": None,
                              "supports": [{"page_no": 3, "block_id": "p3-b1", "start": 0, "end": 2}]}}
    out = ground_evidence(evidence, PARSE, block_body=_block_body)
    (ref,) = out["fields"]["/appendix"]["supports"]
    assert ref["bbox"] is None and ref["text"] == "附录"
    assert out["summary"]["supported_with_box"] == 0


def test_unknown_block_reported_not_guessed():
    evidence = {"/x": {"state": "supported", "reason": None,
                       "supports": [{"page_no": 9, "block_id": "p9-b9", "start": 0, "end": 1}]}}
    out = ground_evidence(evidence, PARSE)
    assert "supports" not in out["fields"]["/x"]
    assert out["unmatched"] == [{"path": "/x", "block_id": "p9-b9"}]


def test_no_support_paths_kept_with_state_and_context_grounded():
    evidence = {
        "/registration_no": {"state": "no_support", "reason": None},
        "/phase": {"state": "supported", "reason": None,
                   "supports": [{"page_no": 1, "block_id": "p1-b2", "start": 5, "end": 9}],
                   "context": [{"page_no": 1, "block_id": "p1-b1", "start": 0, "end": 6}]},
    }
    out = ground_evidence(evidence, PARSE, block_body=_block_body)
    assert out["fields"]["/registration_no"] == {"state": "no_support", "reason": None}
    (ctx,) = out["fields"]["/phase"]["context"]
    assert ctx["block_type"] == "header" and ctx["text"] == "临床试验方案"


def test_historical_block_list_shape():
    out = ground_evidence({"/phase": {"blocks": ["p1-b2"], "page": 1}}, PARSE)
    (ref,) = out["fields"]["/phase"]["supports"]
    assert ref["block_id"] == "p1-b2" and ref["granularity"] == "block"


def test_overshooting_provider_boxes_are_clamped():
    parse = {"pages": [_page(1, [_block("p1-b1", "x", [-2, -1, 820, 1060])])]}
    evidence = {"/a": {"state": "supported", "reason": None, "supports": [{"page_no": 1, "block_id": "p1-b1"}]}}
    (ref,) = ground_evidence(evidence, parse)["fields"]["/a"]["supports"]
    assert ref["bbox"] == [0.0, 0.0, 1.0, 1.0]


def test_end_to_end_offsets_match_what_the_model_saw():
    """Offsets recorded by verify_task_evidence address the rendered block body;
    the grounding snippet must reproduce the cited text exactly, tables included."""
    parse = {"pages": [_page(1, [
        _block("p1-b1", "主要终点：客观缓解率（ORR）", [100, 100, 700, 140]),
        _block("p1-b2", "", [100, 200, 700, 400], type_="table", order=2,
               table_html="<table><tr><td>规格</td><td>20 mg/mL</td></tr></table>"),
    ])]}
    _, visible = render_document_source_with_blocks(parse["pages"])
    schema = {"type": "object", "properties": {"endpoint": {"type": "string"}, "strength": {"type": "string"}}}
    data = {"endpoint": "客观缓解率（ORR）", "strength": "20 mg/mL"}
    draft_evidence = {
        "/endpoint": {"state": "supported", "reason": None, "supports": [{"block_id": "p1-b1"}], "context": []},
        "/strength": {"state": "supported", "reason": None, "supports": [{"block_id": "p1-b2"}], "context": []},
    }
    checked, issues = verify_task_evidence(schema, data, draft_evidence, visible, coverage="full")
    assert issues == []
    out = ground_evidence(compact_task_evidence(checked), parse, block_body=_block_body)
    assert out["fields"]["/endpoint"]["supports"][0]["text"] == "客观缓解率（ORR）"
    assert out["fields"]["/strength"]["supports"][0]["text"] == "20 mg/mL"
    assert out["fields"]["/strength"]["supports"][0]["block_type"] == "table"


def _table_page(no, block_id, rows, header=True):
    head = "<tr><td>药品</td><td>规格</td></tr>" if header else ""
    body = "".join(f"<tr><td>{a}</td><td>{b}</td></tr>" for a, b in rows)
    return _page(no, [_block(block_id, "", [0, 0, 400, 400], type_="table", table_html=f"<table>{head}{body}</table>")])


def test_list_check_flags_truncated_record_list_across_pages():
    parse = {"pages": [
        _table_page(4, "p4-b1", [("A", "10 mg"), ("B", "20 mg")]),
        _table_page(5, "p5-b1", [("C", "30 mg"), ("D", "40 mg")], header=False),
    ]}
    data = {"products": [{"name": "A", "spec": "10 mg"}, {"name": "B", "spec": "20 mg"}]}
    evidence = {
        "/products/0/name": {"state": "supported", "reason": None, "supports": [{"page_no": 4, "block_id": "p4-b1"}]},
        "/products/1/name": {"state": "supported", "reason": None, "supports": [{"page_no": 4, "block_id": "p4-b1"}]},
    }
    out = ground_evidence(evidence, parse, data=data)
    assert out["list_checks"] == [{
        "path": "/products", "returned_items": 2, "table_rows": 4,
        "tables": [["p4-b1", "p5-b1"]], "status": "fewer_items_than_table_rows",
    }]


def test_list_check_matches_and_ignores_non_table_lists():
    parse = {"pages": [_table_page(1, "p1-b1", [("A", "10 mg")]),
                       _page(2, [_block("p2-b1", "访视：V1", [0, 0, 1, 1])])]}
    evidence = {
        "/products/0": {"state": "supported", "reason": None, "supports": [{"block_id": "p1-b1"}]},
        "/visits/0": {"state": "supported", "reason": None, "supports": [{"block_id": "p2-b1"}]},
    }
    out = ground_evidence(evidence, parse, data={"products": [{"name": "A"}], "visits": ["V1"]})
    assert out["list_checks"] == [{"path": "/products", "returned_items": 1, "table_rows": 1,
                                   "tables": [["p1-b1"]], "status": "matches"}]
    assert "list_checks" not in ground_evidence(evidence, parse)
