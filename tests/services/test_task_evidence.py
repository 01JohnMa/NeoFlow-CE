from copy import deepcopy
import json

import pytest

from services.evidence import (
    compact_task_evidence,
    emptied_task_fields,
    locate_task_evidence,
    project_task_evidence,
    public_task_evidence,
    task_member_to_remove,
    split_task_draft,
    locate_task_value,
    task_date_precision,
    task_review_issues,
    task_suspect_causes,
    verify_task_evidence,
    split_task_member_sources,
)
from services.extract_schema import apply_null_policy


SCHEMA = {"type": "object", "properties": {"phase": {"type": ["string", "null"]}}}
BLOCKS = {
    "p2-b1": {"page_no": 2, "type": "text", "body": "本研究为Ⅲ期，剂量 10 mg/m²。"},
    "p2-b2": {"page_no": 2, "type": "text", "body": "本研究为Ⅱ期。"},
}


def proof(block_id="p2-b1", quote="本研究为Ⅲ期"):
    return {"state": "supported", "reason": None, "supports": [{"block_id": block_id, "quote": quote}], "context": []}


def test_draft_envelope_keeps_every_caller_key_inside_data():
    raw = {"data": {"__evidence__": {"data": "caller value"}, "evidence": "caller evidence"}, "evidence": {}}
    original = deepcopy(raw)
    data, evidence = split_task_draft(raw)
    assert data == original["data"]
    assert evidence == {}
    data["__evidence__"]["data"] = "changed"
    assert raw == original


@pytest.mark.parametrize("raw", [{"phase": "Ⅲ期"}, {"data": {}, "evidence": []}, {"data": {}, "evidence": {}, "phase": "Ⅲ期"}])
def test_draft_requires_the_unambiguous_outer_envelope(raw):
    with pytest.raises(ValueError):
        split_task_draft(raw)


def test_draft_without_evidence_counts_as_empty_evidence():
    # Every field in __from__ members leaves nothing for evidence; models drop the empty object.
    data, evidence = split_task_draft({"data": {"products": [{"name": "甲"}]}})
    assert data == {"products": [{"name": "甲"}]}
    assert evidence == {}


MEMBER_SCHEMA = {"type": "object", "properties": {"products": {"type": "array", "items": {
    "type": "object", "required": ["name"],
    "properties": {
        "name": {"type": "string"},
        "note": {"type": ["string", "null"]},
        "tags": {"type": "array", "items": {"type": "string"}},
        "inner": {"type": "object", "properties": {"code": {"type": "string"}}},
    }}}}}


def test_member_source_key_records_every_valued_leaf_and_is_removed():
    data = {"products": [{
        "__from__": ["p1-b2", "p1-b1", "p1-b2", "", 7], "name": "甲", "note": None,
        "tags": ["x", "y"], "inner": {"code": "乙"},
    }]}
    evidence = {"/products/0/name": proof("p2-b2", "甲")}
    original_data, original_evidence = deepcopy(data), deepcopy(evidence)
    stripped, result = split_task_member_sources(MEMBER_SCHEMA, data, evidence)
    assert data == original_data and evidence == original_evidence
    assert "__from__" not in stripped["products"][0]
    # A record the model wrote itself wins over the member marker.
    assert result["/products/0/name"] == original_evidence["/products/0/name"]
    for path in ("/products/0/tags/0", "/products/0/tags/1", "/products/0/inner/code"):
        assert result[path] == {
            "state": "supported", "reason": None,
            "supports": [{"block_id": "p1-b2"}, {"block_id": "p1-b1"}],
            "context": [], "from_record": True,
        }, path
    assert "/products/0/note" not in result
    assert "/products/0" not in result


def test_member_source_key_accepts_one_string_and_keeps_five_unique_blocks():
    data = {"products": [
        {"__from__": "p1-b1", "name": "甲"},
        {"__from__": ["b1", "b2", "b3", "b1", "b4", "b5", "b6"], "name": "乙"},
    ]}
    stripped, result = split_task_member_sources(MEMBER_SCHEMA, data, {})
    assert stripped["products"][0] == {"name": "甲"}
    assert result["/products/0/name"]["supports"] == [{"block_id": "p1-b1"}]
    assert [ref["block_id"] for ref in result["/products/1/name"]["supports"]] == [
        "b1", "b2", "b3", "b4", "b5"]


@pytest.mark.parametrize("marker", [None, [], [""], [1, {}], 7, {"block": "p1-b1"}])
def test_empty_or_non_string_member_source_keys_are_removed_without_records(marker):
    data = {"products": [{"__from__": marker, "name": "甲"}]}
    stripped, result = split_task_member_sources(MEMBER_SCHEMA, data, {})
    assert stripped == {"products": [{"name": "甲"}]}
    assert result == {}


def test_member_source_key_nested_in_an_array_member_is_a_business_field():
    schema = {"type": "object", "properties": {"products": {"type": "array", "items": {
        "type": "object", "properties": {"parts": {"type": "array", "items": {
            "type": "object", "properties": {
                "code": {"type": "string"},
                "inner": {"type": "array", "items": {"type": "object", "properties": {
                    "__from__": {"type": "string"}, "value": {"type": "string"}}}},
            }}}}}}}}
    data = {"products": [{"__from__": ["p1-b1"], "parts": [
        {"inner": [{"__from__": "business", "value": "甲"}]}]}]}
    stripped, result = split_task_member_sources(schema, data, {})
    assert "__from__" not in stripped["products"][0]
    assert stripped["products"][0]["parts"][0]["inner"][0]["__from__"] == "business"
    assert result["/products/0/parts/0/inner/0/value"]["from_record"] is True


def test_a_business_member_source_key_disables_the_whole_outer_array():
    schema = {"type": "object", "properties": {"products": {"type": "array", "items": {
        "type": "object", "properties": {
            "__from__": {"type": "string"}, "name": {"type": "string"}}}}}}
    data = {"products": [{"__from__": "business", "name": "甲"}]}
    stripped, result = split_task_member_sources(schema, data, {})
    assert stripped == data
    assert result == {}


def test_quote_mismatch_uses_only_the_declared_read_block_without_certifying_semantics():
    checked, issues = verify_task_evidence(SCHEMA, {"phase": "Ⅲ期"}, {"/phase": proof("p2-b2")}, BLOCKS, coverage="full")
    assert issues == []
    assert checked["/phase"] == {
        "state": "supported", "reason": None,
        "supports": [{"block_id": "p2-b2", "page_no": 2, "start": 0, "end": 7,
                      "quote": "本研究为Ⅱ期。", "granularity": "block"}], "context": [],
    }
    _, issues = verify_task_evidence(SCHEMA, {"phase": "Ⅲ期"}, {"/phase": proof()}, {}, coverage="partial")
    assert issues == [{"path": "/phase", "reason": "insufficient", "refs": []}]


@pytest.mark.parametrize("quote", ["类别:甲", None])
def test_unlocatable_quote_preserves_a_read_block_and_its_granularity_on_reverification(quote):
    body = "类别\t描述\n甲\t12周评估\n乙\t99例"
    data = {"phase": "类别 / 甲"}
    evidence = {"/phase": proof("table", quote)}
    blocks = {"table": {"page_no": 3, "type": "table", "body": body}}
    original = deepcopy((data, evidence, blocks))
    checked, issues = verify_task_evidence(SCHEMA, data, evidence, blocks, coverage="full")
    ref = {"block_id": "table", "page_no": 3, "start": 0, "end": len(body),
           "quote": body, "granularity": "block"}
    assert issues == []
    assert checked["/phase"] == {"state": "supported", "reason": None, "supports": [ref], "context": []}
    assert verify_task_evidence(SCHEMA, data, checked, blocks, coverage="full") == (checked, [])
    assert compact_task_evidence(checked)["/phase"]["supports"] == [{
        "block_id": "table", "page_no": 3, "start": 0, "end": len(body), "granularity": "block",
    }]
    assert task_review_issues(SCHEMA, data, checked) == []
    assert (data, evidence, blocks) == original


@pytest.mark.parametrize("body", ["", " \n\t"])
def test_empty_consumed_blocks_cannot_be_sources(body):
    checked, issues = verify_task_evidence(SCHEMA, {"phase": "Ⅲ期"}, {"/phase": proof("empty")},
                                         {"empty": {"page_no": 2, "type": "text", "body": body}}, coverage="full")
    assert checked["/phase"]["supports"] == []
    assert issues == [{"path": "/phase", "reason": "insufficient", "refs": []}]


def test_invalid_supports_are_filtered_but_at_least_one_read_source_is_required():
    evidence = proof()
    evidence["supports"].extend([{"block_id": "unread", "quote": "本研究为Ⅲ期"}, {"quote": "本研究为Ⅲ期"}])
    checked, issues = verify_task_evidence(SCHEMA, {"phase": "Ⅲ期"}, {"/phase": evidence}, BLOCKS, coverage="full")
    assert issues == []
    assert [ref["block_id"] for ref in checked["/phase"]["supports"]] == ["p2-b1"]
    evidence["supports"].pop(0)
    checked, issues = verify_task_evidence(SCHEMA, {"phase": "Ⅲ期"}, {"/phase": evidence}, BLOCKS, coverage="full")
    assert checked["/phase"]["supports"] == []
    assert issues == [{"path": "/phase", "reason": "insufficient", "refs": []}]


def test_whitespace_equivalent_quote_retains_original_offsets():
    schema = {"type": "object", "properties": {"dose": {"type": "string"}}}
    checked, issues = verify_task_evidence(schema, {"dose": "每平方米10毫克"}, {"/dose": proof(quote="10mg/m²")}, BLOCKS, coverage="full")
    assert issues == []
    ref = checked["/dose"]["supports"][0]
    assert ref == {"page_no": 2, "block_id": "p2-b1", "start": 10, "end": 18, "quote": "10mg/m²"}
    assert BLOCKS["p2-b1"]["body"][ref["start"]:ref["end"]] == "10 mg/m²"


@pytest.mark.parametrize("value,quote", [("10 mg/m2", "10 mg/m2"), ("III期", "本研究为III期")])
def test_unicode_numeric_differences_never_become_a_false_precise_span(value, quote):
    data = {"phase": value}
    checked, issues = verify_task_evidence(SCHEMA, data, {"/phase": proof(quote=quote)}, BLOCKS, coverage="full")
    assert issues == []
    assert checked["/phase"]["supports"] == [{
        "block_id": "p2-b1", "page_no": 2, "start": 0, "end": len(BLOCKS["p2-b1"]["body"]),
        "quote": BLOCKS["p2-b1"]["body"], "granularity": "block",
    }]
    assert data == {"phase": value}


def test_bad_table_quote_can_relocate_exact_string_values_in_the_declared_block():
    body = "产品\t剂型\t规格\n产品A\t片剂\t10mg\n产品B\t胶囊剂\t20mg"
    schema = {"type": "object", "properties": {"products": {"type": "array", "items": {
        "type": "object", "properties": {"name": {"type": "string"}, "form": {"type": "string"}},
    }}}}
    data = {"products": [{"name": "产品A", "form": "片剂"}, {"name": "产品B", "form": "胶囊剂"}]}
    evidence = {
        "/products/0/name": proof("table", "产品A"),
        "/products/0/form": proof("table", "产品A剂型:片剂规格:10mg"),
        "/products/1/name": proof("table", "产品B"),
        "/products/1/form": proof("table", "产品B剂型:胶囊剂规格:20mg"),
    }
    original = deepcopy((data, evidence))
    checked, issues = verify_task_evidence(schema, data, evidence, {"table": {"page_no": 1, "type": "table", "body": body}}, coverage="full")
    assert issues == []
    for index, value in enumerate(("片剂", "胶囊剂")):
        assert checked[f"/products/{index}/form"]["supports"] == [{
            "block_id": "table", "page_no": 1, "start": body.index(value),
            "end": body.index(value) + len(value), "quote": value,
        }]
    assert (data, evidence) == original


@pytest.mark.parametrize("value,source", [
    ("0mg", "10mg"), ("5mg", "12.5mg"), ("DrugA", "DrugAB"),
    ("5mg", "5mg/ml"), ("5mg", "5mg^2"), ("5mg", "5mg²"),
])
def test_partial_tokens_and_units_get_block_precision_instead_of_a_false_value_span(value, source):
    data = {"phase": value}
    checked, issues = verify_task_evidence(SCHEMA, data, {"/phase": proof("block", "错误表头拼接")},
                                         {"block": {"page_no": 1, "type": "table", "body": source}}, coverage="full")
    assert issues == []
    assert checked["/phase"]["supports"] == [{"block_id": "block", "page_no": 1, "start": 0,
                                               "end": len(source), "quote": source, "granularity": "block"}]
    assert data == {"phase": value}


def test_value_fallback_skips_a_partial_number_and_finds_the_complete_later_value():
    body = "10mg；0mg"
    checked, issues = verify_task_evidence(SCHEMA, {"phase": "0mg"}, {"/phase": proof("block", "剂量:0mg规格")},
                                         {"block": {"page_no": 1, "type": "table", "body": body}}, coverage="full")
    assert issues == []
    assert checked["/phase"]["supports"] == [{"block_id": "block", "page_no": 1, "start": 5, "end": 8, "quote": "0mg"}]


@pytest.mark.parametrize("declared", ["unread", "missing", None])
def test_a_source_outside_consumed_blocks_cannot_borrow_text_from_another_block(declared):
    blocks = {"right": {"page_no": 1, "type": "table", "body": "片剂"}}
    checked, issues = verify_task_evidence(SCHEMA, {"phase": "片剂"}, {"/phase": proof(declared, "剂型:片剂规格")}, blocks, coverage="full")
    assert checked["/phase"]["supports"] == []
    assert issues == [{"path": "/phase", "reason": "insufficient", "refs": []}]


@pytest.mark.parametrize("value", [0, True])
def test_numbers_or_booleans_can_only_use_block_fallback_when_the_quote_is_invalid(value):
    schema = {"type": "object", "properties": {"value": {}}}
    data = {"value": value}
    checked, issues = verify_task_evidence(schema, data, {"/value": proof("block", "错误表头拼接")},
                                         {"block": {"page_no": 1, "type": "table", "body": "0 True"}}, coverage="full")
    assert issues == []
    assert checked["/value"]["supports"] == [{"block_id": "block", "page_no": 1, "start": 0,
                                               "end": 6, "quote": "0 True", "granularity": "block"}]
    assert data == {"value": value}


def test_invalid_optional_context_is_filtered_without_overruling_valid_supports():
    evidence = proof()
    evidence["context"] = [{"block_id": "p2-b1", "quote": "剂量10mg/m²"},
                           {"block_id": "unread", "quote": "无效引用"}]
    checked, issues = verify_task_evidence(SCHEMA, {"phase": "Ⅲ期"}, {"/phase": evidence}, BLOCKS, coverage="full")
    assert issues == []
    assert checked["/phase"]["state"] == "supported"
    assert [ref["quote"] for ref in checked["/phase"]["context"]] == ["剂量10mg/m²"]
    evidence["supports"] = []
    _, issues = verify_task_evidence(SCHEMA, {"phase": "Ⅲ期"}, {"/phase": evidence}, BLOCKS, coverage="full")
    assert issues[0]["reason"] == "insufficient"


def test_full_no_support_is_distinct_from_unread_null():
    evidence = {"/phase": {"state": "no_support", "reason": None, "supports": [], "context": []}}
    checked, issues = verify_task_evidence(SCHEMA, {"phase": None}, evidence, BLOCKS, coverage="full")
    assert checked["/phase"]["state"] == "no_support"
    assert issues == []
    checked, issues = verify_task_evidence(SCHEMA, {"phase": None}, evidence, BLOCKS, coverage={"/phase": {"coverage": "partial", "reason": "budget"}})
    assert checked["/phase"]["state"] == "unresolved"
    assert issues == [{"path": "/phase", "reason": "not_read", "refs": []}]
    checked, issues = verify_task_evidence(SCHEMA, {"phase": None}, {"/phase": proof()}, BLOCKS, coverage="partial")
    assert checked["/phase"]["reason"] == "not_read"
    assert issues[0]["reason"] == "not_read"


@pytest.mark.parametrize("coverage", ["full", "partial"])
def test_required_empty_array_can_mean_confirmed_absence_but_not_unread(coverage):
    schema = {"type": "object", "properties": {"items": {"type": "array", "items": {"type": "string"}}}, "required": ["items"]}
    data = apply_null_policy(schema, {"items": []})
    assert data == {"items": []}
    entry = {"state": "no_support", "reason": None, "supports": [], "context": []}
    checked, issues = verify_task_evidence(schema, data, {"/items": entry}, {}, coverage=coverage)
    if coverage == "full":
        assert checked == {"/items": entry}
        assert issues == []
    else:
        assert checked["/items"]["reason"] == "not_read"
        assert issues == [{"path": "/items", "reason": "not_read", "refs": []}]


def test_required_empty_array_still_fails_a_minimum_length_constraint():
    schema = {"type": "object", "properties": {"items": {"type": "array", "items": {"type": "string"}, "minItems": 1}}, "required": ["items"]}
    entry = {"state": "no_support", "reason": None, "supports": [], "context": []}
    checked, issues = verify_task_evidence(schema, {"items": []}, {"/items": entry}, {}, coverage="full")
    assert checked["/items"]["state"] == "unresolved"
    assert issues == [{"path": "/items", "reason": "schema", "refs": []}]


def test_no_support_requests_one_advisory_absence_review_without_changing_final_acceptance():
    data = {"phase": None}
    entry = {"state": "no_support", "reason": None, "supports": [], "context": []}
    checked = {"/phase": entry}
    original = deepcopy(checked)
    assert task_review_issues(SCHEMA, data, checked) == [{"path": "/phase", "reason": "verify_absence", "refs": []}]
    assert verify_task_evidence(SCHEMA, data, checked, {}, coverage="full") == (checked, [])
    assert checked == original and data == {"phase": None}


def test_numeric_coverage_flags_the_supported_twelve_week_fact_missing_from_value():
    schema = {"type": "object", "properties": {"outcome": {"type": "string"}}}
    data = {"outcome": "客观缓解率"}
    blocks = {"p2-b1": {"page_no": 2, "type": "text", "body": "12周客观缓解率"}}
    checked, issues = verify_task_evidence(schema, data, {"/outcome": proof(quote="12周客观缓解率")}, blocks, coverage="full")
    assert issues == []
    original = deepcopy((data, checked))
    assert task_review_issues(schema, data, checked) == [{
        "path": "/outcome", "reason": "numeric_coverage", "missing_numbers": ["12"],
        "refs": [{"block_id": "p2-b1", "page_no": 2, "start": 0, "end": 8, "quote": "12周客观缓解率"}],
    }]
    assert (data, checked) == original


@pytest.mark.parametrize("value,quote", [("01", "1.0"), (1.0, "01"), (True, "12周评估")])
def test_numeric_review_normalizes_decimal_values_and_skips_booleans(value, quote):
    schema = {"type": "object", "properties": {"value": {}}}
    assert task_review_issues(schema, {"value": value}, {"/value": proof(quote=quote)}) == []


def test_numeric_name_suspicion_remains_advisory_and_uses_only_support_quotes():
    schema = {"type": "object", "properties": {"name": {"type": "string"}}}
    data = {"name": "某药"}
    checked = {"/name": proof(quote="某药 05.00 mg")}
    checked["/name"]["context"] = [{"block_id": "p2-b1", "quote": "12周"}]
    original = deepcopy((data, checked))
    issues = task_review_issues(schema, data, checked)
    assert issues[0]["missing_numbers"] == ["5"]
    assert issues[0]["reason"] == "numeric_coverage"
    assert issues[0]["refs"] == checked["/name"]["supports"] + checked["/name"]["context"]
    assert (data, checked) == original


def test_numeric_review_skips_block_quotes_but_keeps_precise_quote_signals():
    data = {"phase": "主要指标"}
    entry = proof(quote="其他药物99mg，12周评估")
    entry["supports"][0]["granularity"] = "block"
    assert task_review_issues(SCHEMA, data, {"/phase": entry}) == []
    entry["supports"].append({"block_id": "p2-b2", "quote": "12周主要指标"})
    issues = task_review_issues(SCHEMA, data, {"/phase": entry})
    assert issues == [{"path": "/phase", "reason": "numeric_coverage", "missing_numbers": ["12"],
                       "refs": entry["supports"]}]


@pytest.mark.parametrize("reason", ["conflict", "ambiguous"])
def test_reported_conflict_or_ambiguity_remains_unresolved_even_with_valid_citations(reason):
    evidence = proof()
    evidence.update(state="unresolved", reason=reason)
    checked, issues = verify_task_evidence(SCHEMA, {"phase": "Ⅲ期"}, {"/phase": evidence}, BLOCKS, coverage="full")
    assert checked["/phase"]["reason"] == reason
    assert issues[0]["reason"] == reason
    assert issues[0]["refs"] == checked["/phase"]["supports"]


@pytest.mark.parametrize("coverage", ["full", "partial"])
def test_checked_refs_can_be_verified_again_without_changing_proof_or_issues(coverage):
    schema = {"type": "object", "properties": {
        key: {"type": ["string", "null"]} for key in ("phase", "absent", "conflict")
    }}
    phase = proof()
    phase["supports"][0].update(page_no=99, start=999, end=9999)
    phase["context"] = [{"block_id": "p2-b1", "quote": "剂量10mg/m²"}]
    conflict = {**proof(), "state": "unresolved", "reason": "conflict"}
    evidence = {
        "/phase": phase,
        "/absent": {"state": "no_support", "reason": None, "supports": [], "context": []},
        "/conflict": conflict,
    }
    data = {"phase": "Ⅲ期", "absent": None, "conflict": "Ⅲ期"}
    first = verify_task_evidence(schema, data, evidence, BLOCKS, coverage=coverage)
    second = verify_task_evidence(schema, data, first[0], BLOCKS, coverage=coverage)
    assert first == second
    assert second[0]["/phase"]["supports"][0]["page_no"] == 2
    assert second[0]["/phase"]["supports"][0]["quote"] == "本研究为Ⅲ期"


def test_only_schema_known_concrete_paths_are_checked_and_keys_are_escaped():
    schema = {"type": "object", "properties": {
        "a/b~c": {"type": "string"}, "__evidence__": {"type": "string"},
        "items": {"type": "array", "items": {"type": "object", "properties": {"name": {"type": "string"}}}},
    }}
    data = {"a/b~c": "Ⅲ期", "__evidence__": "Ⅲ期", "items": [{"name": "Ⅲ期"}]}
    paths = ["/a~1b~0c", "/__evidence__", "/items/0/name"]
    evidence = {path: proof() for path in paths}
    evidence.update({"/items/9/name": proof("fake"), "/unknown": proof("fake"), "/a/b~c": proof("fake")})
    checked, issues = verify_task_evidence(schema, data, evidence, BLOCKS, coverage="full")
    assert set(checked) == set(paths)
    assert issues == []


def test_schema_invalid_value_cannot_be_certified_by_a_valid_quote():
    checked, issues = verify_task_evidence(SCHEMA, {"phase": 3}, {"/phase": proof()}, BLOCKS, coverage="full")
    assert checked["/phase"]["state"] == "unresolved"
    assert issues == [{"path": "/phase", "reason": "schema", "refs": []}]


def test_malformed_model_state_or_reason_cannot_certify_a_field():
    evidence = proof()
    evidence.update(state=[], reason={})
    checked, issues = verify_task_evidence(SCHEMA, {"phase": "Ⅲ期"}, {"/phase": evidence}, BLOCKS, coverage="full")
    assert checked["/phase"]["state"] == "unresolved"
    assert issues[0]["reason"] == "insufficient"


def test_table_span_identifies_the_existing_projected_line():
    body = "药品\t规格\nA\t2 mg\nB\t5 mg"
    schema = {"type": "object", "properties": {"dose": {"type": "string"}}}
    checked, issues = verify_task_evidence(schema, {"dose": "5 mg"}, {"/dose": proof("p8-b3", "B 5mg")}, {"p8-b3": {"page_no": 8, "type": "table", "body": body}}, coverage="full")
    assert issues == []
    ref = checked["/dose"]["supports"][0]
    assert body[ref["start"]:ref["end"]] == "B\t5 mg"
    assert body[:ref["start"]].count("\n") + 1 == 3


@pytest.mark.parametrize("after", [{"phase": "Ⅲ期"}, {"phase": "III期"}])
def test_projection_keeps_already_omitted_absence_reasons_when_other_values_change(after):
    before = {"phase": "Ⅲ期"}
    absent = {"state": "no_support", "reason": None, "supports": [], "context": []}
    unread = {"state": "unresolved", "reason": "not_read", "supports": [], "context": []}
    evidence = {"/short~1name": absent, "/unread": unread, "/fabricated": proof()}
    assert project_task_evidence(before, after, evidence) == {"/short~1name": absent, "/unread": unread}


@pytest.mark.parametrize("include_next", [False, True])
def test_exact_quote_spanning_adjacent_body_blocks_gets_each_real_offset(include_next):
    lead = "说明。受试者符合以下任一条件将被排除："
    body = "1. 妊娠。\n2. 哺乳期。"
    blocks = {
        "p14-b8": {"page_no": 14, "type": "text", "body": lead},
        "p14-footer": {"page_no": 14, "type": "footer", "body": "重排页脚"},
        "p14-b9": {"page_no": 14, "type": "text", "body": body},
        "p15-b1": {"page_no": 15, "type": "text", "body": "3. 严重过敏。"},
    }
    quote = lead[3:] + body + (blocks["p15-b1"]["body"] if include_next else "")
    checked, issues = verify_task_evidence(SCHEMA, {"phase": quote}, {"/phase": proof("p14-b9", quote)}, blocks, coverage="full")
    assert issues == []
    refs = checked["/phase"]["supports"]
    expected = [
        {"block_id": "p14-b8", "page_no": 14, "start": 3, "end": len(lead), "quote": lead[3:]},
        {"block_id": "p14-b9", "page_no": 14, "start": 0, "end": len(body), "quote": body},
    ]
    if include_next:
        expected.append({"block_id": "p15-b1", "page_no": 15, "start": 0, "end": 8, "quote": "3. 严重过敏。"})
    assert refs == expected
    assert verify_task_evidence(SCHEMA, {"phase": quote}, checked, blocks, coverage="full") == (checked, issues)


@pytest.mark.parametrize("case", ["intervening_body", "page_gap", "wrong_table_block", "reordered_header"])
def test_noncontinuous_quotes_use_only_the_declared_block_without_fabricating_spans(case):
    blocks = {
        "a": {"page_no": 1, "type": "text", "body": "受试者符合任一条件："},
        "b": {"page_no": 1, "type": "text", "body": "1. 妊娠。"},
    }
    quote, declared = "受试者符合任一条件：1. 妊娠。", "b"
    if case == "intervening_body":
        blocks = {"a": blocks["a"], "middle": {"page_no": 1, "type": "text", "body": "不能跳过的正文。"}, "b": blocks["b"]}
    elif case == "page_gap":
        blocks["b"]["page_no"] = 3
    elif case == "wrong_table_block":
        blocks = {"a": {"page_no": 1, "type": "table", "body": "产品A\t2mg"},
                  "b": {"page_no": 1, "type": "table", "body": "产品B\t5mg"}}
        quote = "产品A 2mg"
    else:
        blocks["b"]["type"] = "header"
    checked, issues = verify_task_evidence(SCHEMA, {"phase": quote}, {"/phase": proof(declared, quote)}, blocks, coverage="full")
    assert issues == []
    block = blocks[declared]
    assert checked["/phase"]["supports"] == [{"block_id": declared, "page_no": block["page_no"],
                                               "start": 0, "end": len(block["body"]), "quote": block["body"],
                                               "granularity": "block"}]


def test_projection_follows_null_normalization_and_array_index_shifts():
    schema = {"type": "object", "properties": {
        "absent": {"type": "string"},
        "items": {"type": "array", "items": {"type": "object", "properties": {
            "name": {"type": "string"}, "note": {"type": "string"},
        }}},
    }}
    before = {"absent": None, "items": [None, {"name": "A", "note": None}, {"name": "B"}]}
    after = apply_null_policy(schema, before)
    evidence = {"/absent": {"state": "no_support", "reason": None, "supports": [], "context": []}, "/items/1/name": proof(quote="A"), "/items/2/name": proof(quote="B")}
    original = deepcopy(evidence)
    projected = project_task_evidence(before, after, evidence)
    assert projected == {"/absent": evidence["/absent"], "/items/0/name": evidence["/items/1/name"], "/items/1/name": evidence["/items/2/name"]}
    assert evidence == original


def test_projection_does_not_move_equal_scalar_proof_between_entities():
    before = {"items": [{"name": "A", "dose": "2mg"}, {"name": "B", "dose": "2mg"}], "phase": "Ⅲ"}
    after = {"items": [{"name": "B", "dose": "2mg"}], "phase": "III"}
    evidence = {"/items/0/dose": proof("p2-b1"), "/items/1/dose": proof("p2-b2"), "/phase": proof()}
    assert project_task_evidence(before, after, evidence) == {"/items/0/dose": evidence["/items/1/dose"]}


def test_projection_drops_ambiguous_duplicate_array_members_after_changes():
    before = {"items": [{"name": "A"}, {"name": "A"}]}
    evidence = {"/items/0/name": proof("p2-b1"), "/items/1/name": proof("p2-b2")}
    assert project_task_evidence(before, {"items": [{"name": "A"}]}, evidence) == {}
    assert project_task_evidence(before, before, evidence) == evidence


def test_projection_discards_child_proof_when_its_entity_changes():
    before = {"product": {"name": "A", "dose": "2mg"}}
    after = {"product": {"name": "B", "dose": "2mg"}}
    assert project_task_evidence(before, after, {"/product/dose": proof()}) == {}


def test_compact_proof_keeps_coordinates_and_reasons_without_full_quotes():
    checked, issues = verify_task_evidence(SCHEMA, {"phase": "Ⅲ期"}, {"/phase": proof()}, BLOCKS, coverage="full")
    assert issues == []
    checked["/phase"]["supports"][0]["quote"] = "长原文" * 10_000
    checked["/absent"] = {"state": "unresolved", "reason": "not_read", "supports": [], "context": []}
    checked["/items"] = {"state": "unresolved", "reason": "insufficient", "supports": [], "context": [], "removed_members": 3}
    compact = compact_task_evidence(checked)
    assert compact == {
        "/phase": {"state": "supported", "reason": None, "supports": [{"page_no": 2, "block_id": "p2-b1", "start": 0, "end": 6}]},
        "/absent": {"state": "unresolved", "reason": "not_read"},
        "/items": {"state": "unresolved", "reason": "insufficient", "removed_members": 3},
    }
    assert len(json.dumps(compact, ensure_ascii=False).encode()) < 16_384


def test_suspect_causes_tell_a_missing_record_from_an_unknown_block():
    unknown = {"state": "unresolved", "reason": "insufficient", "supports": [], "context": []}
    located = {"state": "unresolved", "reason": "conflict", "supports": [{"page_no": 2, "block_id": "p2-b1"}]}
    draft = {"/items/0": proof(), "/items/2": proof(),
             "/note": {**proof(), "state": "unresolved", "reason": "not_read"}}
    checked = {"/items/0": unknown, "/items/1": unknown, "/items/2": located, "/note": located}
    issues = [{"path": path, "reason": entry["reason"], "refs": []} for path, entry in checked.items()]
    issues += [{"path": "/items/3", "reason": "schema", "refs": []}, {"path": "", "reason": "schema", "refs": []}]
    # /items/1 has no draft record; /items/0 cited a block the run never consumed; both end as insufficient.
    assert task_suspect_causes(issues, draft, checked) == {
        "items": {"reference_not_found": 1, "no_source_record": 1, "model_unresolved": 1, "schema": 1},
        "note": {"model_unresolved": 1},
    }


def test_public_evidence_cuts_quotes_from_block_bodies_and_leaves_out_undeclared_entries():
    blocks = {"p2-b1": {"page_no": 2, "body": "本研究为Ⅲ期，剂量 10 mg/m²。"},
              "p2-b2": {"page_no": 2, "body": "本研究为Ⅱ期。"}}
    stored = {
        "/phase": {"state": "supported", "reason": None, "supports": [
            {"page_no": 2, "block_id": "p2-b2", "start": 0, "end": 6},
            {"page_no": 2, "block_id": "p2-b1", "start": 0, "end": 6},
            {"page_no": 3, "block_id": "p3-b1", "start": 0, "end": 4},
            {"page_no": 2, "block_id": "p2-b1", "start": 99, "end": 120},
        ]},
        "/absent": {"state": "no_support", "reason": None},
        "/items": {"state": "unresolved", "reason": "insufficient", "removed_members": 2},
        "/legacy": {"blocks": ["p2-b1"], "page": 2, "quote": "旧版本落的形状"},
    }
    # p3-b1 was never stored, so it still counts as a page but yields no quote; offsets past the block fall back to the whole block.
    boxes = {"p2-b1": [0.1, 0.2, 0.9, 0.3], "p2-b2": None}
    assert public_task_evidence(stored, blocks, boxes) == {
        "/phase": {"state": "supported", "reason": None, "pages": [2, 3], "quotes": [
            {"page_no": 2, "block_id": "p2-b2", "text": "本研究为Ⅱ期", "bbox": None},
            {"page_no": 2, "block_id": "p2-b1", "text": "本研究为Ⅲ期", "bbox": [0.1, 0.2, 0.9, 0.3]},
            {"page_no": 2, "block_id": "p2-b1", "text": "本研究为Ⅲ期，剂量 10 mg/m²。", "bbox": [0.1, 0.2, 0.9, 0.3]},
        ]},
        "/absent": {"state": "no_support", "reason": None, "pages": [], "quotes": []},
        "/items": {"state": "unresolved", "reason": "insufficient", "pages": [], "quotes": [], "removed_members": 2},
    }


@pytest.mark.parametrize("refs", [["p2-b1"], [{"block_id": "p2-b1", "quote": "本研究为Ⅲ期"}]])
def test_compact_block_sources_normalize_to_existing_evidence_contract(refs):
    raw = {"data": {"phase": "Ⅲ期"}, "evidence": {"/phase": refs}}
    original = deepcopy(raw)
    data, evidence = split_task_draft(raw)
    checked, issues = verify_task_evidence(SCHEMA, data, evidence, BLOCKS, coverage="full")
    assert issues == []
    assert checked["/phase"]["state"] == "supported"
    assert checked["/phase"]["supports"][0]["block_id"] == "p2-b1"
    assert raw == original


def test_compact_missing_source_does_not_certify_a_nonempty_value():
    data, evidence = split_task_draft({"data": {"phase": "Ⅲ期"}, "evidence": {"/phase": []}})
    checked, issues = verify_task_evidence(SCHEMA, data, evidence, BLOCKS, coverage="full")
    assert checked["/phase"]["state"] == "unresolved"
    assert issues


# 编造的两句，写法仿照临床方案：结束日期只写到月；招募时间写成起止区间
EMR_END = "或在末例受试者入组满 12 个月时结束，两者取较早的一个。预计在 2031年 12 月末例受试者完成末次访视。"
CTS_RANGE = "本研究计划入组时间为 2032 年 11 月-2033 年 4 月。"


def _date_check(value, quote, body, description="计划结束日期", *, root=None, extra_blocks=None):
    schema = {"type": "object", "properties": {"end": {"type": "string", "format": "date", "description": description}}}
    if root is not None:
        schema["description"] = root
    blocks = {"p31-b5": {"page_no": 31, "type": "text", "body": body}, **(extra_blocks or {})}
    checked, issues = verify_task_evidence(schema, {"end": value}, {"/end": proof("p31-b5", quote)}, blocks, coverage="full")
    assert issues == []
    return task_date_precision(schema, {"end": value}, checked, blocks)


@pytest.mark.parametrize(("value", "quote", "body", "expected"), [
    ("2031-12-31", "预计在 2031年 12 月末例受试者完成末次访视", EMR_END, "2031-12"),
    ("2032-11-01", "2032 年 11 月-2033 年 4 月", CTS_RANGE, "2032-11"),
    ("2033-04-30", "2032 年 11 月-2033 年 4 月", CTS_RANGE, "2033-04"),
    ("2031-12-31", "the last visit is expected in December 2031", "the last visit is expected in December 2031.", "2031-12"),
    ("2031-12-31", "试验预计于2031年结束", "试验预计于2031年结束。", "2031"),
])
def test_label_only_date_keeps_the_precision_the_source_states(value, quote, body, expected):
    assert _date_check(value, quote, body) == {"/end": expected}


def test_a_day_number_elsewhere_in_a_whole_block_citation_does_not_keep_a_filled_day():
    # 概要表一整块：块 ID 引用时 quote 是整块原文，「V1.0」里的 1 不是开始日期的日
    block = "方案编号\tABC-001\n版本号和日期\tV1.0，2032.10.10\n研究周期\t入组起止日期:2032.11-2033.4\n适应症\t季节性鼻炎"
    assert _date_check("2032-11-01", block, block) == {"/end": "2032-11"}
    assert _date_check("2033-04-30", block, block) == {"/end": "2033-04"}


@pytest.mark.parametrize(("value", "quote"), [
    ("2031-12-31", "2031年12月31日"),
    ("2031-12-31", "2031-12-31"),
    ("2031-12-31", "31/12/2031"),
    ("2031-12-31", "December 31, 2031"),
    ("2031-12-01", "2031.12.01"),
])
def test_dates_whose_day_is_cited_are_kept(value, quote):
    assert _date_check(value, quote, f"预期结束 {quote}。") == {}


@pytest.mark.parametrize("value", ["2031-12", "2031"])
def test_dates_already_at_source_precision_are_kept(value):
    assert _date_check(value, "预计在 2031年 12 月", EMR_END) == {}


@pytest.mark.parametrize("description", [
    "计划结束日期；输出 YYYY-MM-DD。原文只有年-月时取该月最后一天，不得凭空补充具体日。",
    "End date; use the last day of the month when only a month is given",
])
def test_field_rules_for_partial_dates_are_left_to_the_model(description):
    assert _date_check("2031-12-31", "2031年 12 月", EMR_END, description) == {}


def test_a_root_rule_for_partial_dates_is_left_to_the_model():
    assert _date_check("2031-12-31", "2031年 12 月", EMR_END, root="日期只有年月时取该月最后一天") == {}


@pytest.mark.parametrize("other", ["研究结束日期为2031年12月31日。", "Study end: 31 Dec 2031"])
def test_a_full_date_elsewhere_in_the_read_source_keeps_the_value(other):
    extra = {"p40-b1": {"page_no": 40, "type": "text", "body": other}}
    assert _date_check("2031-12-31", "2031年 12 月", EMR_END, extra_blocks=extra) == {}


def test_uncertain_citations_keep_the_value():
    # 年份不在引文里：可能引错块，不据此改值
    assert _date_check("2031-12-31", "末例受试者完成末次访视", EMR_END) == {}
    # 不是日期字段：不检查
    schema = {"type": "object", "properties": {"end": {"type": "string", "description": "计划结束"}}}
    blocks = {"p31-b5": {"page_no": 31, "type": "text", "body": EMR_END}}
    checked, _ = verify_task_evidence(schema, {"end": "2031-12-31"}, {"/end": proof("p31-b5", "2031年 12 月")}, blocks, coverage="full")
    assert task_date_precision(schema, {"end": "2031-12-31"}, checked, blocks) == {}


def test_nested_date_fields_use_their_path_and_parent_guidance():
    schema = {"type": "object", "properties": {"sites": {"type": "array", "items": {"type": "object", "properties": {
        "closed_on": {"type": "string", "format": "date", "description": "关闭日期"}}}}}}
    data = {"sites": [{"closed_on": "2031-12-31"}]}
    blocks = {"p31-b5": {"page_no": 31, "type": "text", "body": EMR_END}}
    checked, _ = verify_task_evidence(schema, data, {"/sites/0/closed_on": proof("p31-b5", "2031年 12 月")}, blocks, coverage="full")
    assert task_date_precision(schema, data, checked, blocks) == {"/sites/0/closed_on": "2031-12"}
    schema["properties"]["sites"]["description"] = "各中心；日期只有年月时取月末"
    assert task_date_precision(schema, data, checked, blocks) == {}


def _located(value, body, field=None):
    schema = {"type": "object", "properties": {"v": field or {"type": "string"}}}
    blocks = {"p2-b4": {"page_no": 2, "type": "text", "body": body}}
    checked, _ = verify_task_evidence(schema, {"v": value}, {"/v": {"state": "supported", "reason": None,
                                      "supports": [{"block_id": "p2-b4"}], "context": []}}, blocks, coverage="full")
    return checked["/v"]["supports"]


@pytest.mark.parametrize(("value", "body", "quote"), [
    ("末次用药后4小时无鼻塞患者的比例", "主要疗效指标：末次用药后 4 小时无鼻塞患者的比例。", "末次用药后 4 小时无鼻塞患者的比例"),
    ("2032-11", "研究周期\t入组起止日期:2032.11-2033.4", "2032.11"),
    ("2033-04", "研究周期\t入组起止日期:2032.11-2033.4", "2033.4"),
    ("2031-12", "预计在 2031年 12 月末例受试者完成末次访视。", "2031年 12 月"),
    ("2032-10-10", "版本号和日期\tV1.0，2032.10.10", "2032.10.10"),
    ("2031-12-31", "the study ends on 31 December 2031.", "31 December 2031"),
])
def test_block_citations_are_located_to_the_value(value, body, quote):
    [ref] = _located(value, body)
    assert "granularity" not in ref and ref["quote"] == quote and body[ref["start"]:ref["end"]] == quote


def test_a_filled_day_is_not_given_a_precise_source_it_does_not_have():
    [ref] = _located("2032-11-01", "研究周期\t入组起止日期:2032.11-2033.4", {"type": "string", "format": "date"})
    assert ref["granularity"] == "block"


@pytest.mark.parametrize(("value", "body", "quote"), [
    # 整块都属于跨块长文本：整块即精确位置
    ("1) 自愿签署知情同意书的患者；2) 年龄≥20 周岁且≤60 周岁的患者；3) 有鼻炎病史", "2) 年龄≥20 周岁且≤60 周岁的患者；", "2) 年龄≥20 周岁且≤60 周岁的患者；"),
    # 值从块中段开始、延续到下一块：去掉块前的标题
    ("1) 自愿签署知情同意书的患者；2) 年龄≥20 周岁且≤60 周岁的患者", "符合下列全部条件的受试者可以入选:1) 自愿签署知情同意书的患者；2) 年龄",
     "1) 自愿签署知情同意书的患者；2) 年龄"),
    # 值从上一块开始、在本块中段结束：去掉块后的内容
    ("1) 自愿签署知情同意书的患者；2) 年龄≥20 周岁且≤60 周岁的患者", "≥20 周岁且≤60 周岁的患者\n排除标准:1) 妊娠", "≥20 周岁且≤60 周岁的患者"),
])
def test_long_values_are_located_across_block_edges(value, body, quote):
    [ref] = _located(value, body)
    assert "granularity" not in ref and ref["quote"] == quote


@pytest.mark.parametrize(("value", "body"), [
    ("多中心、随机、双盲试验", "本试验为多中心、随机、双盲、安慰剂平行对照设计。"),
    ("10mg", "每次 110 mg 静脉输注"),
])
def test_values_not_written_in_the_block_keep_block_granularity(value, body):
    [ref] = _located(value, body)
    assert ref["granularity"] == "block"


@pytest.mark.parametrize(("value", "body"), [
    ("是", "是否多中心：是"),
    ("否", "是否购买保险\t否"),
    (" 是 ", "是否多中心：是"),
])
def test_a_single_cjk_character_is_not_placed_inside_a_longer_word(value, body):
    # 「是」会先落进「是否」：单个汉字没法靠字面确定是哪一处，出处保持整块
    [ref] = _located(value, body)
    assert ref["granularity"] == "block"


def test_single_ascii_characters_and_two_character_values_are_still_located():
    [ref] = _located("A", "分组：A 组")
    assert "granularity" not in ref and ref["quote"] == "A"
    [ref] = _located("国内", "研究范围：国内多中心")
    assert "granularity" not in ref and ref["quote"] == "国内"


def test_a_date_cut_to_its_precision_is_located_again():
    body = "方案编号\tABC-001\n版本号和日期\tV1.0，2032.10.10\n研究周期\t入组起止日期:2032.11-2033.4"
    entry = {"state": "supported", "reason": None, "context": [],
             "supports": [{"block_id": "p2-b4", "page_no": 2, "start": 0, "end": len(body), "quote": body,
                           "granularity": "block"}]}
    blocks = {"p2-b4": {"page_no": 2, "type": "text", "body": body}}
    located = locate_task_value(entry, "2032-11", blocks)
    assert located["supports"] == [{"block_id": "p2-b4", "page_no": 2, "start": body.index("2032.11"),
                                    "end": body.index("2032.11") + 7, "quote": "2032.11"}]
    assert locate_task_value(entry, "2013-01", blocks) == entry


def test_dates_and_ranges_are_not_read_as_negative_numbers():
    from decimal import Decimal
    from services.evidence import _task_numbers
    assert _task_numbers("2033-04") == {Decimal(2033), Decimal(4)}
    assert _task_numbers("温度 -5 至 1-2") == {Decimal(-5), Decimal(1), Decimal(2)}


@pytest.mark.parametrize(("before", "after", "emptied"), [
    ({"a": ["x"]}, {}, ["a"]),
    ({"a": ["x"]}, {"a": None}, ["a"]),
    ({"a": ["x"]}, {"a": []}, ["a"]),
    ({"a": "x"}, {"a": "  "}, ["a"]),
    ({"a": {"b": 1, "c": ["y"]}}, {"a": {"b": None, "c": []}}, ["a"]),
    ({"a": [{"b": "x"}]}, {"a": [{}]}, ["a"]),
    ({"a": 0}, {"a": None}, ["a"]),
    ({"a": False}, {}, ["a"]),
    ({"a": ["x"]}, {"a": ["y"]}, []),
    ({"a": 0}, {"a": False}, []),
    ({"a": None}, {}, []),
    ({"a": []}, {"a": None}, []),
    ({"a": {"b": None}}, {}, []),
    ({}, {}, []),
])
def test_a_reread_only_empties_a_field_when_the_first_pass_held_a_value_and_the_reply_holds_none(before, after, emptied):
    assert emptied_task_fields(["a"], before, after) == emptied


def test_emptied_task_fields_follow_the_given_order_and_leave_skipped_fields_alone():
    before = {"a": "x", "b": "y", "c": "z"}
    assert emptied_task_fields(["c", "a", "b"], before, {"b": "new"}) == ["c", "a"]
    assert emptied_task_fields(["c", "a", "b"], before, {"b": "new"}, skip={"a": "conflict"}) == ["c"]


_MEMBER_SCHEMA = {"type": "object", "required": ["name", "requirements"], "properties": {
    "name": {"type": "string"},
    "tags": {"type": "array", "items": {"type": "string"}},
    "requirements": {"type": "array", "items": {
        "type": "object", "required": ["text", "nature", "kind", "a/b"], "properties": {
            "text": {"type": "string"},
            "nature": {"type": "string", "enum": ["硬性", "可协商"]},
            "kind": {"type": ["string", "null"]},
            "source": {"type": "string"},
            "a/b": {"type": "string"},
            "detail": {"type": "object", "required": ["code"], "properties": {"code": {"type": "string"}}},
        }}},
    "groups": {"type": "array", "items": {"type": "object", "properties": {
        "items": {"type": "array", "items": {"type": "object", "required": ["label"], "properties": {
            "label": {"type": "string"}}}}}}},
}}


@pytest.mark.parametrize(("path", "member"), [
    ("/requirements/1/nature", "/requirements/1"),
    ("/requirements/1/text", "/requirements/1"),
    ("/requirements/1/a~1b", "/requirements/1"),
    ("/requirements/1/detail/code", "/requirements/1"),
    ("/groups/0/items/2/label", "/groups/0/items/2"),
    ("/requirements/1/source", None),
    ("/requirements/1/kind", None),
    ("/requirements/1/detail", None),
    ("/requirements/1", None),
    ("/tags/0", None),
    ("/name", None),
    ("/requirements/1/unknown", None),
    ("/requirements/x/nature/y", None),
    ("", None),
])
def test_only_a_required_nonnullable_member_property_costs_the_member(path, member):
    assert task_member_to_remove(_MEMBER_SCHEMA, path) == member


# --- 程序定位（locate_task_evidence）：模型不再为照抄值写来源，由程序回原文定位 ---

_LOCATE_SCHEMA = {"type": "object", "properties": {"v": {"type": "string"}}}


def _locate_one(value, body, field=None, schema=None, page_no=1, block_id="p1-b1", block_type="text"):
    blocks = {block_id: {"page_no": page_no, "type": block_type, "body": body}}
    located = locate_task_evidence(schema or _LOCATE_SCHEMA, {"v": value}, {}, blocks)
    assert set(located) <= {"/v"}
    return located.get("/v"), blocks


def _precise(value, body, field=None, schema=None, **kwargs):
    entry, blocks = _locate_one(value, body, field, schema, **kwargs)
    assert entry is not None and entry["state"] == "supported"
    [ref] = entry["supports"]
    block = blocks[ref["block_id"]]
    assert ref["quote"] == block["body"][ref["start"]:ref["end"]]
    assert ref["page_no"] == block["page_no"]
    return ref, blocks


def test_program_location_folds_width_space_and_punctuation():
    ref, blocks = _precise("10mg/m²", "剂量：１０ ｍｇ／㎡")
    assert ref["quote"] == "１０ ｍｇ／㎡"
    entry = {"state": "supported", "reason": None, "supports": [ref], "context": []}
    checked, issues = verify_task_evidence(_LOCATE_SCHEMA, {"v": "10mg/m²"}, {"/v": entry}, blocks, coverage="full")
    assert issues == [] and checked["/v"]["supports"] == [ref] and "granularity" not in ref


def test_program_location_keeps_comparison_and_decimal_marks_distinct():
    schema = {"type": "object", "properties": {"v": {"type": "string"}}}
    assert _locate_one("≥18", "入选：年龄<18岁。", schema=schema)[0] is None
    assert _locate_one("1.5", "剂量 15 mg", schema=schema)[0] is None
    assert _locate_one("15", "剂量 1.5 mg", schema=schema)[0] is None
    assert _locate_one("12", "编号 2012", schema=schema)[0] is None
    assert _locate_one("AB", "批次 CAB", schema=schema)[0] is None


def test_program_location_never_cuts_a_number_or_word():
    assert _locate_one("12", "共 12 个", schema={"type": "object", "properties": {"v": {"type": "string"}}})[0] is not None
    assert _locate_one("AB", "批次 AB", schema={"type": "object", "properties": {"v": {"type": "string"}}})[0] is not None


def test_long_values_crossing_adjacent_blocks_get_one_support_per_block():
    lead = "符合下列全部条件的受试者可以入选:1) 自愿签署知情同意书的患者；2) 年龄"
    rest = "≥20 周岁且≤60 周岁的患者；"
    value = "1) 自愿签署知情同意书的患者；2) 年龄≥20 周岁且≤60 周岁的患者；"
    blocks = {
        "p1-b1": {"page_no": 1, "type": "text", "body": lead},
        "p1-b2": {"page_no": 1, "type": "text", "body": rest},
    }
    schema = {"type": "object", "properties": {"criteria": {"type": "string", "description": "入选标准"}}}
    located = locate_task_evidence(schema, {"criteria": value}, {}, blocks)
    entry = located["/criteria"]
    assert entry["state"] == "supported"
    refs = entry["supports"]
    assert [ref["block_id"] for ref in refs] == ["p1-b1", "p1-b2"]
    assert refs[0]["quote"] == lead[lead.index("1)"):]
    # 值末尾的「；」是标点，归一后不参与定位，引用到最后一个有内容字符为止
    assert refs[1]["quote"] == rest[:-1]
    for ref in refs:
        assert blocks[ref["block_id"]]["body"][ref["start"]:ref["end"]] == ref["quote"]
        assert "granularity" not in ref
    checked, issues = verify_task_evidence(schema, {"criteria": value}, located, blocks, coverage="full")
    assert issues == []
    assert checked["/criteria"]["supports"] == refs
    assert all("granularity" not in ref for ref in checked["/criteria"]["supports"])


def test_short_values_never_span_lines_but_long_values_may():
    schema = {"type": "object", "properties": {"v": {"type": "string"}}}
    blocks = {"p1-b1": {"page_no": 1, "type": "text", "body": "剂量 5\nmg 规格"}}
    assert locate_task_evidence(schema, {"v": "5mg"}, {}, blocks) == {}
    long_value = "入选标准：年龄≥18岁"
    blocks = {"p1-b1": {"page_no": 1, "type": "text", "body": "入选标准：年龄\n≥18岁"}}
    located = locate_task_evidence(schema, {"v": long_value}, {}, blocks)
    assert located["/v"]["state"] == "supported"


def test_numbers_match_thousand_separators_and_decimals_without_unit_conversion():
    schema = {"type": "object", "properties": {"v": {"type": "number"}}}
    ref, _ = _precise(1234.5, "金额 1,234.50 元", schema=schema)
    assert ref["quote"] == "1,234.50"
    ref, _ = _precise(1234, "金额 1,234 元", schema=schema)
    assert ref["quote"] == "1,234"
    assert _locate_one(1.2, "重量 1200 克", schema=schema)[0] is None
    assert _locate_one(12, "编号 12.5", schema=schema)[0] is None
    assert _locate_one(12, "编号 2012", schema=schema)[0] is None


def test_dates_match_other_common_forms():
    schema = {"type": "object", "properties": {"v": {"type": "string", "format": "date"}}}
    ref, _ = _precise("2024-03-05", "日期 2024年3月5日。", schema=schema)
    assert ref["quote"] == "2024年3月5日"
    ref, _ = _precise("2024-03", "日期 2024年3月。", schema=schema)
    assert ref["quote"] == "2024年3月"
    assert _locate_one("2024-03-05", "日期 2024年3月5日", schema=schema)[0] is not None


def test_table_records_with_repeated_values_stay_on_their_own_row():
    names = [f"药品{chr(0x4E00 + index)}" for index in range(60)]
    rows = [f"{name}\t1\tEA" for name in names]
    body = "名称\t数量\t单位\n" + "\n".join(rows)
    schema = {"type": "object", "properties": {"products": {"type": "array", "items": {
        "type": "object", "properties": {
            "name": {"type": "string"}, "qty": {"type": "integer"}, "unit": {"type": "string"},
        }}}}}
    data = {"products": [{"name": name, "qty": 1, "unit": "EA"} for name in names]}
    blocks = {"p1-t1": {"page_no": 1, "type": "table", "body": body}}
    located = locate_task_evidence(schema, data, {}, blocks)
    for index, name in enumerate(names):
        row = rows[index]
        for key, expected in (("name", name), ("qty", "1"), ("unit", "EA")):
            entry = located[f"/products/{index}/{key}"]
            assert entry["state"] == "supported"
            [ref] = entry["supports"]
            assert body[ref["start"]:ref["end"]] == expected
            assert row.split("\t")[{"name": 0, "qty": 1, "unit": 2}[key]] == expected
    checked, issues = verify_task_evidence(schema, data, located, blocks, coverage="full")
    assert issues == []


def test_repeated_short_values_need_a_field_name_or_a_unique_anchor():
    schema = {"type": "object", "properties": {"v": {"type": "string"}}}
    # 多处命中但全在同一块：来源块可确定、具体位置不确定，给整块引用
    entry, blocks = _locate_one("3", "第3章 共3个 3组", schema=schema)
    assert entry is not None and entry["state"] == "supported"
    [ref] = entry["supports"]
    assert ref["granularity"] == "block" and ref["quote"] == blocks["p1-b1"]["body"]
    assert ref["start"] == 0 and ref["end"] == len(blocks["p1-b1"]["body"])
    schema = {"type": "object", "properties": {"v": {"type": "string", "description": "组数"}}}
    ref, _ = _precise("3", "第3章 共3个\n组数：3", schema=schema)
    assert ref["quote"] == "3"
    blocks = {"p1-b1": {"page_no": 1, "type": "text", "body": "第3章 共3个\n组数：3"}}
    assert blocks["p1-b1"]["body"][ref["start"]:ref["end"]] == "3"
    assert blocks["p1-b1"]["body"][:ref["start"]].count("\n") == 1
    # 只有一处命中时直接采用，无需名称佐证
    ref, _ = _precise("3", "剂量 3 mg", schema=schema)
    assert ref["quote"] == "3"


def test_program_location_keeps_existing_entries_and_leaves_booleans_to_the_model():
    schema = {"type": "object", "properties": {
        "phase": {"type": "string"},
        "flag": {"type": "boolean"},
        "absent": {"type": ["string", "null"]},
    }}
    data = {"phase": "Ⅲ期", "flag": True, "absent": None}
    existing = {"state": "unresolved", "reason": "conflict", "supports": [], "context": []}
    evidence = {"/phase": existing}
    located = locate_task_evidence(schema, data, evidence, BLOCKS)
    assert located["/phase"] == existing
    assert "/flag" not in located
    assert located["/absent"] == {"state": "no_support", "reason": None, "supports": [], "context": []}
    checked, issues = verify_task_evidence(schema, data, located, BLOCKS, coverage="full")
    assert checked["/absent"]["state"] == "no_support"
    checked, issues = verify_task_evidence(schema, data, located, BLOCKS, coverage="partial")
    assert checked["/absent"]["reason"] == "not_read"


def test_program_location_fills_no_support_for_missing_and_empty_values():
    schema = {"type": "object", "properties": {"note": {"type": "string"}, "items": {"type": "array", "items": {"type": "string"}}}}
    data = {"note": "", "items": []}
    located = locate_task_evidence(schema, data, {}, {})
    assert located == {"/note": {"state": "no_support", "reason": None, "supports": [], "context": []},
                       "/items": {"state": "no_support", "reason": None, "supports": [], "context": []}}


def test_program_location_scales_to_a_large_document():
    import time
    lines = [f"第{index}条：内容{index:04d}，数量 {index % 97}，状态 正常。补充说明文字用于填充原文长度，共约五十字。此句仅用于加长。"
             for index in range(5000)]
    body = "\n".join(lines)
    schema = {"type": "object", "properties": {"items": {"type": "array", "items": {
        "type": "object", "properties": {
            "title": {"type": "string"}, "count": {"type": "integer"}, "status": {"type": "string"},
        }}}}}
    data = {"items": [{"title": f"内容{index:04d}", "count": index % 97, "status": "正常"}
                      for index in range(500)]}
    blocks = {"p1-b1": {"page_no": 1, "type": "text", "body": body}}
    start = time.perf_counter()
    located = locate_task_evidence(schema, data, {}, blocks)
    elapsed = time.perf_counter() - start
    assert len(body) >= 250_000
    assert elapsed < 3.0
    assert located["/items/499/title"]["state"] == "supported"
    assert located["/items/499/count"]["state"] == "supported"
    assert located["/items/499/status"]["state"] == "supported"


def test_a_single_short_hit_is_taken_for_array_members_too():
    schema = {"type": "object", "properties": {"items": {"type": "array", "items": {
        "type": "object", "properties": {"name": {"type": "string"}, "code": {"type": "string"},
                                          "flag": {"type": "string"}}}}}}
    data = {"items": [{"name": "产品甲", "code": "A001", "flag": "是"}]}
    # 「是」全篇只有一处，且离记录所在行很远：短值保护下仍直接采用
    blocks = {"p1-b1": {"page_no": 1, "type": "text", "body": "续用：是\n产品甲 编号 A001"}}
    located = locate_task_evidence(schema, data, {}, blocks)
    assert located["/items/0/name"]["state"] == "supported"
    [ref] = located["/items/0/flag"]["supports"]
    assert blocks["p1-b1"]["body"][ref["start"]:ref["end"]] == "是"
    assert blocks["p1-b1"]["body"][:ref["start"]].count("\n") == 0
    # 记录所在行由其余字段投票决定，两者都落在第 2 行
    for path in ("/items/0/name", "/items/0/code"):
        [ref] = located[path]["supports"]
        assert blocks["p1-b1"]["body"][:ref["start"]].count("\n") == 1


# --- 程序定位进阶：粘连文字、缩写句点、负数、纯符号、列表顺序、同块短值、夹词与拼合 ---

_STRING_SCHEMA = {"type": "object", "properties": {"v": {"type": "string"}}}
_NUMBER_SCHEMA = {"type": "object", "properties": {"v": {"type": "number"}}}


@pytest.mark.parametrize(("value", "body"), [
    ("234", "金额 1,234 元"),
    ("15", "剂量 15.5 mg"),
    ("AB", "批次 CAB"),
])
def test_short_values_never_cut_into_a_longer_number_or_word(value, body):
    assert _locate_one(value, body, schema=_STRING_SCHEMA)[0] is None


def test_number_values_never_cut_into_a_longer_number():
    assert _locate_one(234, "金额 1,234 元", schema=_NUMBER_SCHEMA)[0] is None
    assert _locate_one(15, "剂量 15.5 mg", schema=_NUMBER_SCHEMA)[0] is None


def test_comparison_marks_stay_distinct():
    assert _locate_one("≥18", "入选：年龄<18岁。", schema=_STRING_SCHEMA)[0] is None


def test_long_glued_values_are_found_but_short_ones_stay_strict():
    # 扫描件把相邻文字连在一起：长值允许边界贴着字母或数字
    ref, _ = _precise("Springfield", "CitySpringfieldZip62701", schema=_STRING_SCHEMA)
    assert ref["quote"] == "Springfield"
    # 更短的值保持严格，不落在连写串里
    assert _locate_one("ST", "CitySpringfieldST", schema=_STRING_SCHEMA)[0] is None


def test_a_dot_after_a_letter_is_not_a_decimal_point():
    # 缩写句点（NO.142081）不是小数点：142081 可定位，0.142081 不落在这里
    ref, _ = _precise("142081", "Operator No.142081 approved", schema=_STRING_SCHEMA)
    assert ref["quote"] == "142081"
    assert _locate_one(0.142081, "Operator No.142081 approved", schema=_NUMBER_SCHEMA)[0] is None


def test_number_glued_to_following_text_matches_its_decimal_prefix():
    # 35.0000268648102 是把 35.0000 和后面的编号连在一起
    ref, _ = _precise(35.0, "35.0000268648102", schema=_NUMBER_SCHEMA)
    assert ref["quote"] == "35.0"
    assert _locate_one(3.965, "3 9650", schema=_NUMBER_SCHEMA)[0] is None


@pytest.mark.parametrize("body", ["- $ 936", "-$936", "($936.00)", "(936)"])
def test_negative_numbers_accept_common_negative_writings(body):
    ref, _ = _precise(-936, body, schema=_NUMBER_SCHEMA)
    assert ref["quote"] == body[ref["start"]:ref["end"]]


def test_positive_number_inside_parentheses_still_matches():
    ref, _ = _precise(936, "adjustment (936) total", schema=_NUMBER_SCHEMA)
    assert ref["quote"] == "936"


def test_symbol_only_values_are_found_on_their_record_line():
    schema = {"type": "object", "properties": {"rows": {"type": "array", "items": {
        "type": "object", "properties": {
            "name": {"type": "string"}, "mark": {"type": "array", "items": {"type": "string"}}}}}}}
    data = {"rows": [{"name": "Alpha", "mark": ["*"]}, {"name": "Beta", "mark": []}]}
    body = "*  Alpha   10\nBeta     20"
    blocks = {"p1-t1": {"page_no": 1, "type": "table", "body": body}}
    located = locate_task_evidence(schema, data, {}, blocks)
    [ref] = located["/rows/0/mark/0"]["supports"]
    assert body[ref["start"]:ref["end"]] == "*"
    assert body[:ref["start"]].count("\n") == 0
    checked, issues = verify_task_evidence(schema, data, located, blocks, coverage="full")
    assert issues == []
    # 不在数组里的纯符号值仍跳过
    assert locate_task_evidence(_STRING_SCHEMA, {"v": "*"}, {}, blocks) == {}


def test_two_identical_adjacent_rows_each_map_to_their_own_line():
    schema = {"type": "object", "properties": {"rows": {"type": "array", "items": {
        "type": "object", "properties": {"kind": {"type": "string"}, "count": {"type": "integer"}}}}}}
    body = "kind\tcount\nSame\t7\nSame\t7"
    data = {"rows": [{"kind": "Same", "count": 7}, {"kind": "Same", "count": 7}]}
    blocks = {"p1-t1": {"page_no": 1, "type": "table", "body": body}}
    located = locate_task_evidence(schema, data, {}, blocks)
    for index in (0, 1):
        [ref] = located[f"/rows/{index}/kind"]["supports"]
        assert body[:ref["start"]].count("\n") == index + 1
        [ref] = located[f"/rows/{index}/count"]["supports"]
        assert body[:ref["start"]].count("\n") == index + 1
    checked, issues = verify_task_evidence(schema, data, located, blocks, coverage="full")
    assert issues == []


def test_record_chain_scales_to_500_records_with_ten_candidates():
    import time
    schema = {"type": "object", "properties": {"rows": {"type": "array", "items": {
        "type": "object", "properties": {"kind": {"type": "string"}, "flag": {"type": "string"}}}}}}
    body = "\n".join(["same same"] * 10)
    data = {"rows": [{"kind": "same", "flag": "same"} for _ in range(500)]}
    blocks = {"p1-t1": {"page_no": 1, "type": "table", "body": body}}
    start = time.perf_counter()
    located = locate_task_evidence(schema, data, {}, blocks)
    elapsed = time.perf_counter() - start
    assert elapsed < 1.0
    assert located["/rows/0/kind"]["state"] == "supported"
    assert located["/rows/499/kind"]["state"] == "supported"


def test_short_value_with_all_hits_in_one_block_keeps_that_block():
    entry, blocks = _locate_one("3", "第3章 共3个 3组", schema=_STRING_SCHEMA)
    assert entry is not None and entry["state"] == "supported"
    [ref] = entry["supports"]
    assert ref["granularity"] == "block" and ref["quote"] == blocks["p1-b1"]["body"]
    checked, issues = verify_task_evidence(
        _STRING_SCHEMA, {"v": "3"}, {"/v": entry}, blocks, coverage="full")
    assert issues == [] and checked["/v"]["supports"] == [ref]


def test_record_short_value_off_the_record_line_keeps_the_record_block():
    schema = {"type": "object", "properties": {"rows": {"type": "array", "items": {
        "type": "object", "properties": {"name": {"type": "string"}, "qty": {"type": "integer"}}}}}}
    body = "header\nItem A\nfiller\nmore\n7 and 7"
    blocks = {"p1-t1": {"page_no": 1, "type": "text", "body": body}}
    located = locate_task_evidence(schema, {"rows": [{"name": "Item A", "qty": 7}]}, {}, blocks)
    [ref] = located["/rows/0/qty"]["supports"]
    assert ref["granularity"] == "block" and ref["quote"] == body
    checked, issues = verify_task_evidence(
        schema, {"rows": [{"name": "Item A", "qty": 7}]}, located, blocks, coverage="full")
    assert issues == []


def test_words_with_intervening_source_words_match_in_order():
    ref, _ = _precise("CDRL A002 - Inspection Test Plan",
                      "CDRL FFP A002 - Inspection Test Plan FOB: Destination", schema=_STRING_SCHEMA)
    assert ref["quote"] == "CDRL FFP A002 - Inspection Test Plan"


def test_reversed_words_or_too_wide_a_span_never_match():
    assert _locate_one("Plan Test Inspection", "Inspection Test Plan", schema=_STRING_SCHEMA)[0] is None
    body = "Plan " + "filler " * 200 + "Inspection Test"
    assert _locate_one("Plan Inspection Test", body, schema=_STRING_SCHEMA)[0] is None


def test_value_assembled_from_several_passages_keeps_one_support_per_passage():
    value = "第一部分；第二部分"
    body = "第一部分在甲处\n第二部分在乙处"
    blocks = {"p1-b1": {"page_no": 1, "type": "text", "body": body}}
    located = locate_task_evidence(_STRING_SCHEMA, {"v": value}, {}, blocks)
    assert [ref["quote"] for ref in located["/v"]["supports"]] == ["第一部分", "第二部分"]
    checked, issues = verify_task_evidence(_STRING_SCHEMA, {"v": value}, located, blocks, coverage="full")
    assert issues == []


def test_value_with_one_missing_passage_is_not_located():
    blocks = {"p1-b1": {"page_no": 1, "type": "text", "body": "第一部分在甲处"}}
    assert locate_task_evidence(_STRING_SCHEMA, {"v": "第一部分；找不到的部分"}, {}, blocks) == {}


@pytest.mark.parametrize("value, body", [
    ("1.5mg/kg", "每次 11.5mg/kg 静脉滴注"),
    ("compliant", "The site was noncompliant"),
    ("234,567.89", "Total 1,234,567.89"),
    ("234567890", "Total 1,234,567,890"),
])
def test_glued_text_is_not_half_of_a_longer_word_or_number(value, body):
    assert _locate_one(value, body)[0] is None


@pytest.mark.parametrize("value, body, quote", [
    ("05/18/2009", "EMC CORP 05/19/200805/18/2009 419.29", "05/18/2009"),
    ("268648102", "35.0000268648102 EMC CORP", "268648102"),
    ("PO Box 1299", "CES Water, IncPO Box 1299Gainesville", "PO Box 1299"),
])
def test_glued_neighbors_still_locate_a_whole_date_code_or_phrase(value, body, quote):
    assert _precise(value, body)[0]["quote"] == quote


def test_decimal_is_not_the_front_of_a_more_precise_decimal():
    schema = {"type": "object", "properties": {"v": {"type": "number"}}}
    blocks = {"b1": {"page_no": 1, "type": "text", "body": "剂量 15.55 与 35.0000268648102"}}
    assert locate_task_evidence(schema, {"v": 15.5}, {}, blocks) == {}
    assert locate_task_evidence(schema, {"v": 35.0}, {}, blocks)["/v"]["supports"][0]["quote"] == "35.0"


def test_value_with_a_passage_too_short_to_certify_is_not_located():
    assert _locate_one("年龄满十八周岁；是", "入选：年龄满十八周岁。\n同意：是")[0] is None


def test_unrelated_plain_lists_do_not_pull_each_other_along_the_page():
    array = {"type": "array", "items": {"type": "string"}}
    schema = {"type": "object", "properties": {"a": array, "b": array}}
    body = "BBBB\n\nAAAA\n" + "其他内容\n" * 5 + "BBBB"
    located = locate_task_evidence(schema, {"a": ["AAAA"], "b": ["BBBB"]}, {},
                                   {"b1": {"page_no": 1, "type": "text", "body": body}})
    assert located["/b/0"]["supports"][0]["start"] == 0


def test_characters_that_fold_to_several_do_not_break_word_location():
    ref, _ = _precise("储存 温度 2～8℃ 避光…", "储存（原包装） 温度 2～8℃ 避光…")
    assert ref["quote"].startswith("储存") and "避光" in ref["quote"]


def test_a_quote_in_another_block_of_the_same_row_lands_on_that_block():
    blocks = {
        "p1-b1": {"page_no": 1, "type": "text", "body": "单价", "row": "p1-b1"},
        "p1-b2": {"page_no": 1, "type": "text", "body": "NSP", "row": "p1-b1"},
    }
    entry = {"state": "supported", "reason": None,
             "supports": [{"block_id": "p1-b1", "quote": "NSP"}], "context": []}
    checked, issues = verify_task_evidence(_STRING_SCHEMA, {"v": "NSP"}, {"/v": entry}, blocks, coverage="full")
    assert issues == []
    [ref] = checked["/v"]["supports"]
    assert ref["block_id"] == "p1-b2"
    assert (ref["start"], ref["end"]) == (0, 3) and ref["quote"] == "NSP"
    # 不带 row 的块行为不变：引文在本块找不到时维持整块引用。
    unrowed = {key: {k: v for k, v in block.items() if k != "row"} for key, block in blocks.items()}
    checked, issues = verify_task_evidence(
        _STRING_SCHEMA, {"v": "NSP"}, {"/v": entry}, unrowed, coverage="full")
    assert issues == []
    [ref] = checked["/v"]["supports"]
    assert ref["block_id"] == "p1-b1" and ref["granularity"] == "block"


def test_record_short_value_prefers_a_hit_in_the_same_row_over_adjacent_lines():
    schema = {"type": "object", "properties": {"rows": {"type": "array", "items": {
        "type": "object", "properties": {"name": {"type": "string"}, "qty": {"type": "integer"}}}}}}
    data = {"rows": [{"name": "Widget", "qty": 7}]}
    blocks = {
        "p1-b1": {"page_no": 1, "type": "text", "body": "Widget", "row": "p1-b1"},
        "p1-b3": {"page_no": 1, "type": "text", "body": "7"},
        "p1-b2": {"page_no": 1, "type": "text", "body": "filler\nfiller\nfiller\n7", "row": "p1-b1"},
    }
    located = locate_task_evidence(schema, data, {}, blocks)
    [ref] = located["/rows/0/qty"]["supports"]
    assert ref["block_id"] == "p1-b2" and ref["quote"] == "7"
    # 没有 row 信息时仍按记录行前后一行取最近命中。
    unrowed = {key: {k: v for k, v in block.items() if k != "row"} for key, block in blocks.items()}
    located = locate_task_evidence(schema, data, {}, unrowed)
    [ref] = located["/rows/0/qty"]["supports"]
    assert ref["block_id"] == "p1-b3"
