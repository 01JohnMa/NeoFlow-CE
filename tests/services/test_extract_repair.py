from copy import deepcopy

import pytest

from services.extract_repair import (
    FieldRepairError,
    field_repair_plan,
    merge_field_repair,
    task_review_schema,
)
from services.extract_schema import apply_null_policy, validate_value


def schema_with(properties, required=()):
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


def test_field_repair_freezes_correct_fields_and_preserves_original_inputs():
    schema = schema_with({
        "owner": {"type": "string", "description": "Document owner"},
        "amount": {"type": "number"},
        "tags": {"type": "array", "items": {"type": "string"}},
    }, required=["owner", "amount"])
    schema["description"] = "Extract only the named contract."
    value = {"owner": "Example Owner", "amount": "wrong", "tags": ["keep"]}
    original_schema, original_value = deepcopy(schema), deepcopy(value)

    plan = field_repair_plan(schema, value)

    assert plan["fields"] == ["amount"]
    assert plan["schema"] == {
        "type": "object",
        "properties": {"amount": {"type": "number"}},
        "required": ["amount"],
        "additionalProperties": False,
        "description": "Extract only the named contract.",
    }
    merged = merge_field_repair(plan, {"amount": 42})
    assert merged == {"owner": "Example Owner", "amount": 42, "tags": ["keep"]}
    assert validate_value(schema, merged) == []
    merged["tags"].append("changed")
    assert plan["frozen"] == {"owner": "Example Owner", "tags": ["keep"]}
    assert schema == original_schema
    assert value == original_value


def test_missing_required_fields_use_literal_keys_and_schema_order():
    schema = schema_with({
        "a.b[0]": {"type": "string"},
        "a": {"type": "string"},
        "quote'key/part": {"type": "number"},
    }, required=["quote'key/part", "a.b[0]", "a"])

    plan = field_repair_plan(schema, {"a": "keep"})

    assert plan["fields"] == ["a.b[0]", "quote'key/part"]
    assert plan["frozen"] == {"a": "keep"}
    assert merge_field_repair(plan, {"a.b[0]": "text", "quote'key/part": 7}) == {
        "a": "keep", "a.b[0]": "text", "quote'key/part": 7,
    }


@pytest.mark.parametrize("nested_schema,broken,repaired", [
    (
        {"type": "object", "properties": {"x[0]": {"type": "number"}},
         "required": ["x[0]"]},
        {"x[0]": "wrong"},
        {"x[0]": 3},
    ),
    (
        {"type": "array", "items": {
            "type": "object", "properties": {"x.y": {"type": "string"}},
            "required": ["x.y"],
        }},
        [{}],
        [{"x.y": "fixed"}],
    ),
])
def test_nested_errors_repair_the_exact_top_level_field(nested_schema, broken, repaired):
    schema = schema_with({"a.b[0]": nested_schema, "a": {"type": "string"}})
    plan = field_repair_plan(schema, {"a.b[0]": broken, "a": "keep"})

    assert plan["fields"] == ["a.b[0]"]
    assert plan["schema"]["properties"]["a.b[0]"] == nested_schema
    assert merge_field_repair(plan, {"a.b[0]": repaired}) == {
        "a": "keep", "a.b[0]": repaired,
    }


def test_business_issue_targets_literal_field_key():
    schema = schema_with({"criteria.list[0]": {"type": "string"}, "criteria": {"type": "string"}})
    value = {"criteria.list[0]": "1) one\n3) three", "criteria": "keep"}
    plan = field_repair_plan(schema, value, [
        {"key": "criteria.list[0]", "code": "incomplete_list"},
    ])

    assert plan["fields"] == ["criteria.list[0]"]
    assert merge_field_repair(plan, {"criteria.list[0]": "1) one\n2) two\n3) three"}) == {
        "criteria": "keep", "criteria.list[0]": "1) one\n2) two\n3) three",
    }


@pytest.mark.parametrize("repaired", [
    {"amount": 12, "owner": "changed"},
    {"amount": 12, "owner": "keep"},
    {"amount": 12, "unexpected": "new"},
    {"amount": "wrong"},
    {},
    [],
])
def test_repair_rejects_invalid_shape_or_attempted_frozen_field_overwrite(repaired):
    schema = schema_with({"owner": {"type": "string"}, "amount": {"type": "number"}}, ["amount"])
    plan = field_repair_plan(schema, {"owner": "keep", "amount": "wrong"})
    original = deepcopy(plan)

    with pytest.raises(FieldRepairError):
        merge_field_repair(plan, repaired)
    assert plan == original


def test_optional_null_omission_uses_existing_policy_and_keeps_other_fields():
    schema = schema_with({"owner": {"type": "string"}, "amount": {"type": "number"}})
    plan = field_repair_plan(schema, {"owner": "keep", "amount": "wrong"})
    repaired = apply_null_policy(plan["schema"], {"amount": None})

    assert merge_field_repair(plan, repaired) == {"owner": "keep"}


def test_date_and_enum_validation_match_existing_format_checker():
    schema = schema_with({
        "date": {"type": "string", "format": "date"},
        "category": {"type": "string", "enum": ["yes", "no"]},
    })
    plan = field_repair_plan(schema, {"date": "2026-02-30", "category": "maybe"})

    assert plan["fields"] == ["date", "category"]
    with pytest.raises(FieldRepairError, match="format"):
        merge_field_repair(plan, {"date": "2026-02-30", "category": "yes"})
    assert merge_field_repair(plan, {"date": "2026-02-28", "category": "yes"}) == {
        "date": "2026-02-28", "category": "yes",
    }


@pytest.mark.parametrize("value", [None, [], {"field": "valid", "extra": 1}])
def test_root_errors_require_whole_result_repair(value):
    schema = schema_with({"field": {"type": "string"}})
    assert field_repair_plan(schema, value) is None


@pytest.mark.parametrize("root_constraint", [
    {"enum": [{"field": 1}]},
    {"allOf": [{"required": ["field"]}]},
])
def test_root_cross_field_constraints_require_whole_result_repair(root_constraint):
    schema = schema_with({"field": {"type": "string"}})
    schema.update(root_constraint)
    assert field_repair_plan(schema, {"field": 1}) is None
    assert task_review_schema(schema) is None


def test_no_error_or_unlocatable_business_issue_does_not_create_a_field_repair():
    schema = schema_with({"field": {"type": "string"}})
    assert field_repair_plan(schema, {"field": "valid"}) is None
    assert field_repair_plan(schema, {"field": "valid"}, [{"key": "unknown"}]) is None
    assert field_repair_plan(schema, {"field": "valid"}, [{"message": "whole result conflict"}]) is None


def test_undeclared_required_field_requires_whole_result_repair():
    schema = schema_with({"field": {"type": "string"}}, ["undeclared"])
    assert field_repair_plan(schema, {"field": "valid"}) is None


def test_task_review_allows_omission_or_null_without_rewriting_field_rules():
    schema = schema_with({
        "__evidence__": {"type": "string", "description": "Original caller field"},
        "a/b~c": {"type": ["string", "null"], "enum": ["A", "B"]},
        "date": {"type": "string", "format": "date"},
    }, required=["__evidence__", "date"])
    schema["description"] = "Only extract the requested values."
    before = deepcopy(schema)

    review = task_review_schema(schema)

    assert validate_value(review, {}) == []
    assert validate_value(review, {key: None for key in schema["properties"]}) == []
    assert validate_value(review, {"__evidence__": "value", "a/b~c": "A", "date": "2026-11-04"}) == []
    assert validate_value(review, {"unexpected": "value"})
    assert review["description"] == schema["description"]
    assert review["properties"]["__evidence__"]["anyOf"][0]["description"] == "Original caller field"
    review["properties"]["a/b~c"]["anyOf"][0]["enum"].append("changed")
    assert schema == before


@pytest.mark.parametrize("patch", [
    {"amount": "12"},
    {"category": "C"},
    {"date": "2026-02-30"},
])
def test_task_review_non_null_values_keep_original_type_enum_and_date_checks(patch):
    schema = schema_with({
        "amount": {"type": "number"},
        "category": {"type": "string", "enum": ["A", "B"]},
        "date": {"type": "string", "format": "date"},
    })

    assert validate_value(task_review_schema(schema), patch)


def test_review_normalizes_original_nested_fields_and_preserves_top_level_clear_intent():
    schema = schema_with({
        "owner": {"type": "string"},
        "note": {"type": "string"},
        "products": {"type": "array", "items": {"type": "object", "properties": {
            "name": {"type": "string"}, "note": {"type": "string"},
        }, "required": ["name"], "additionalProperties": False}},
    }, required=["owner"])
    prior = {"owner": "keep", "note": "old", "products": [{"name": "old"}]}
    patch = {"note": None, "products": [None, {"name": "new", "note": None}]}
    before = deepcopy((schema, prior, patch))
    value_schema = {**schema, "required": list(schema["properties"])}

    reviewed = apply_null_policy(value_schema, patch)

    assert reviewed == {"note": None, "products": [{"name": "new"}]}
    assert validate_value(task_review_schema(schema), reviewed) == []
    plan = field_repair_plan(schema, prior, [{"key": key} for key in reviewed])
    normalized = apply_null_policy(plan["schema"], reviewed)
    assert merge_field_repair(plan, normalized) == {"owner": "keep", "products": [{"name": "new"}]}
    assert (schema, prior, patch) == before


@pytest.mark.parametrize("node,can_clear", [
    ({"type": "string"}, False),
    ({"type": ["string", "null"]}, True),
    ({"type": ["string", "null"], "enum": ["A"]}, False),
])
def test_required_field_clear_is_decided_by_original_schema(node, can_clear):
    schema = schema_with({"field": node}, required=["field"])
    patch = {"field": None}
    assert validate_value(task_review_schema(schema), patch) == []
    plan = field_repair_plan(schema, {"field": "A"}, [{"key": "field"}])
    normalized = apply_null_policy(plan["schema"], patch)

    if can_clear:
        assert merge_field_repair(plan, normalized) == {"field": None}
    else:
        with pytest.raises(FieldRepairError):
            merge_field_repair(plan, normalized)
