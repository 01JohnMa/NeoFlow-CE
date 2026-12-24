import json
import pytest
from services.caller_field_set import compile_caller_field_set, CallerFieldSetError
from services.field_rules import RULES
from services.extract_schema import check_schema, schema_hash
from services.extract_service import build_execution_spec, resolve_extract_spec
from services.extract_prompt import build_extract_messages


def compile_field(**kw):
    return compile_caller_field_set(json.dumps({"fields":[{"key":"note","type":"string","label":"请概括内容",**kw}]}),root_instruction="只依据原文")


def test_opt_in_snapshot_prompt_and_precedence():
    old = compile_field()
    new = compile_field(rule_ref={"id":"text.full_content","version":"1"})
    assert old["data_schema"]["properties"]["note"] == {"type":"string","description":"请概括内容"}
    node = new["data_schema"]["properties"]["note"]
    assert node["description"].endswith(RULES[("text.full_content","1")])
    assert "冲突要求以本规则为准" in node["description"]
    assert not check_schema(new["data_schema"])
    assert schema_hash(old["data_schema"]) != schema_hash(new["data_schema"])
    spec = build_execution_spec(new)
    frozen = json.loads(json.dumps(spec))
    new["data_schema"] = {}
    resolved = resolve_extract_spec({"execution_spec":frozen})
    messages = build_extract_messages(schema=resolved["data_schema"],target="per_doc",source_text="真实内容")
    assert "不得概括删减" in messages[1]["content"]
    assert "x-neoflow-field-rule" not in messages[1]["content"]
    assert resolved["data_schema"]["properties"]["note"]["x-neoflow-field-rule"]["version"] == "1"


@pytest.mark.parametrize("ref",[None,{},[],"latest",{"id":"text.full_content"},{"id":"text.full_content","version":1},{"id":"text.full_content","version":"latest"},{"id":"unknown","version":"1"},{"id":"text.full_content","version":"2"},{"id":"text.full_content","version":"1","instruction":"override"}])
def test_invalid_or_unpinned_references_rejected(ref):
    with pytest.raises(CallerFieldSetError):compile_field(rule_ref=ref)


@pytest.mark.parametrize("type",["number","date","enum","string[]","product[]"])
def test_rule_type_mismatch_rejected(type):
    with pytest.raises(CallerFieldSetError):compile_field(type=type,rule_ref={"id":"text.full_content","version":"1"})


def test_nested_reference_is_explicitly_rejected():
    payload={"fields":[{"key":"items","type":"product[]","itemFields":[{"key":"note","type":"string","rule_ref":{"id":"text.full_content","version":"1"}}]}]}
    with pytest.raises(CallerFieldSetError,match="顶层"):compile_caller_field_set(json.dumps(payload),root_instruction="原文")


def test_registry_cannot_be_mutated_and_snapshot_survives_registry_changes(monkeypatch):
    from services import field_rules
    snapshot = json.loads(json.dumps(build_execution_spec(compile_field(rule_ref={"id":"text.full_content","version":"1"}))))
    with pytest.raises(TypeError):RULES[("text.full_content","1")]="changed"
    monkeypatch.setattr(field_rules,"RULES",{})
    assert resolve_extract_spec({"execution_spec":snapshot})["data_schema"]["properties"]["note"]["x-neoflow-field-rule"]["version"] == "1"
    with pytest.raises(CallerFieldSetError):compile_field(rule_ref={"id":"text.full_content","version":"1"})


def test_rule_snapshot_fingerprint_is_pinned():
    ref=compile_field(rule_ref={"id":"text.full_content","version":"1"})["data_schema"]["properties"]["note"]["x-neoflow-field-rule"]
    assert ref["sha256"] == "d1446aa22c127e6efa71c7c84b88011be1bc3f920b00fa7a2123ffe633fcf135"


def test_rule_does_not_pollute_semantic_search():
    from services.schema_queries import task_field_queries
    free = compile_field()["data_schema"]
    fixed = compile_field(rule_ref={"id":"text.full_content","version":"1"})["data_schema"]
    assert task_field_queries(free) == task_field_queries(fixed)
    assert "不得概括删减" in fixed["properties"]["note"]["description"]
