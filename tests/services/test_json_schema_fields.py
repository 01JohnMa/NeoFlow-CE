"""调用方直传标准 JSON Schema：转换为字段声明后与手写 fields 走同一条登记链路。"""

import pytest

from services.caller_contract import prepare_contract
from services.caller_field_set import CallerFieldSetError
from services.extract_schema import apply_null_policy, validate_value
from services.json_schema_fields import fields_from_json_schema, looks_like_json_schema

SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "description": "抽取发票信息。",
    "required": ["invoice_no"],
    "properties": {
        "invoice_no": {"type": "string", "title": "发票号码"},
        "amount": {"type": "number", "title": "金额", "description": "价税合计，单位元"},
        "pages": {"type": "integer"},
        "paid": {"type": "boolean", "title": "是否已付款"},
        "issued_on": {"type": "string", "format": "date", "title": "开票日期"},
        "kind": {"type": "string", "enum": ["专票", "普票"], "title": "发票类型"},
        "tags": {"type": "array", "items": {"type": "string"}},
        "seller": {"type": "object", "title": "销售方", "properties": {
            "name": {"type": "string", "title": "名称"}, "tax_id": {"type": "string"}}},
        "lines": {"type": "array", "title": "明细", "items": {"type": "object", "properties": {
            "item": {"type": "string", "title": "品名"}, "qty": {"type": "number"}}}},
        "email": {"type": "string", "format": "email"},
    },
}


def test_standard_schema_maps_to_field_declaration():
    fields, root = fields_from_json_schema(SCHEMA)

    assert root == "抽取发票信息。"
    by_key = {field["key"]: field for field in fields}
    assert by_key["invoice_no"] == {"key": "invoice_no", "label": "发票号码", "type": "string"}
    assert by_key["amount"] == {"key": "amount", "label": "金额", "description": "价税合计，单位元", "type": "number"}
    assert by_key["pages"]["type"] == "integer" and by_key["pages"]["label"] == "pages"
    assert by_key["paid"]["type"] == "boolean"
    assert by_key["issued_on"] == {"key": "issued_on", "label": "开票日期", "type": "date", "format": "yyyy-MM-dd"}
    assert by_key["kind"] == {"key": "kind", "label": "发票类型", "type": "enum", "options": ["专票", "普票"]}
    assert by_key["tags"]["type"] == "string[]"
    assert by_key["seller"]["type"] == "object"
    assert [f["key"] for f in by_key["seller"]["itemFields"]] == ["name", "tax_id"]
    assert by_key["lines"]["type"] == "product[]"
    assert [f["type"] for f in by_key["lines"]["itemFields"]] == ["string", "number"]
    assert by_key["email"]["type"] == "string"


def test_converted_schema_registers_like_hand_written_fields():
    fields, root = fields_from_json_schema(SCHEMA)
    contract = prepare_contract(fields, root_instruction=root)
    props = contract["definition"]["data_schema"]["properties"]

    assert contract["definition"]["data_schema"]["description"] == "抽取发票信息。"
    assert props["pages"]["type"] == "integer" and props["paid"]["type"] == "boolean"
    assert props["seller"]["type"] == "object"
    assert set(props["seller"]["properties"]) == {"name", "tax_id"}
    assert props["lines"]["items"]["properties"]["qty"]["type"] == "number"
    assert props["issued_on"] == {"type": "string", "format": "date", "description": "开票日期"}
    hand_written = [{"key": "invoice_no", "label": "发票号码", "type": "string"}]
    converted, _ = fields_from_json_schema({"type": "object", "properties": {
        "invoice_no": {"type": "string", "title": "发票号码"}}})
    assert prepare_contract(converted)["caller_contract_hash"] == prepare_contract(hand_written)["caller_contract_hash"]


def test_pydantic_style_refs_and_nullable_types_are_resolved():
    schema = {
        "title": "Protocol", "type": "object",
        "$defs": {"Site": {"title": "Site", "type": "object", "properties": {
            "name": {"title": "Name", "type": "string"},
            "pi": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None, "title": "Pi"}}}},
        "properties": {
            "protocol_no": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None, "title": "Protocol No"},
            "sample_size": {"type": ["integer", "null"], "title": "Sample Size"},
            "lead_site": {"$ref": "#/$defs/Site"},
            "sites": {"type": "array", "items": {"$ref": "#/$defs/Site"}, "title": "Sites"},
        },
    }

    fields, root = fields_from_json_schema(schema)

    by_key = {field["key"]: field for field in fields}
    assert root is None
    assert by_key["protocol_no"] == {"key": "protocol_no", "label": "Protocol No", "type": "string", "nullable": True}
    assert by_key["sample_size"]["type"] == "integer" and by_key["sample_size"]["nullable"] is True
    assert by_key["lead_site"]["type"] == "object" and by_key["lead_site"]["label"] == "Site"
    assert "nullable" not in by_key["lead_site"]
    assert by_key["sites"]["type"] == "product[]"
    assert [f["key"] for f in by_key["sites"]["itemFields"]] == ["name", "pi"]
    assert by_key["sites"]["itemFields"][1]["nullable"] is True
    prepare_contract(fields)


@pytest.mark.parametrize("schema", [
    {"type": "object", "properties": {
        "a": {"anyOf": [{"type": "string"}, {"type": "null"}]}}},
    {"type": "object", "properties": {
        "a": {"oneOf": [{"type": "number"}, {"type": "null"}]}}},
    {"type": "object", "properties": {"a": {"type": ["integer", "null"]}}},
    {"type": "object", "properties": {"a": {"type": ["string", "null"], "enum": ["A", None]}}},
    {"type": "object", "properties": {"a": {"enum": ["A", None]}}},
    {"type": "object", "properties": {"a": {"type": "string", "nullable": True}}},
    {"type": "object", "$defs": {"Note": {"anyOf": [{"type": "string"}, {"type": "null"}]}},
     "properties": {"a": {"$ref": "#/$defs/Note"}}},
    {"type": "object", "$defs": {"Base": {"type": "string"}},
     "properties": {"a": {"anyOf": [{"$ref": "#/$defs/Base"}, {"type": "null"}]}}},
])
def test_schema_null_declarations_are_flagged_nullable(schema):
    fields, _ = fields_from_json_schema(schema)
    assert fields[0]["nullable"] is True


def test_record_description_of_an_array_is_kept_in_the_field_description():
    record = {"type": "object", "description": "一行算一条", "properties": {"name": {"type": "string"}}}
    schema = {"type": "object", "$defs": {"Row": record}, "properties": {
        "rows": {"type": "array", "description": "全部明细行", "items": {"$ref": "#/$defs/Row"}},
        "bare": {"type": "array", "items": record}}}
    fields, _ = fields_from_json_schema(schema)
    assert fields[0]["description"] == "全部明细行\n每项：一行算一条"
    assert fields[1]["description"] == "每项：一行算一条"


def test_null_type_without_null_in_enum_is_not_nullable():
    schema = {"type": "object", "properties": {"a": {"type": ["string", "null"], "enum": ["A", "B"]}}}
    fields, _ = fields_from_json_schema(schema)
    assert fields[0] == {"key": "a", "label": "a", "type": "enum", "options": ["A", "B"]}


def test_equivalent_schema_and_hand_written_nullable_share_contract_hash():
    schema = {"type": "object", "properties": {
        "note": {"anyOf": [{"type": "string"}, {"type": "null"}], "title": "备注"}}}
    converted, root = fields_from_json_schema(schema)
    assert converted == [{"key": "note", "label": "备注", "type": "string", "nullable": True}]
    hand_written = [{"key": "note", "label": "备注", "type": "string", "nullable": True}]
    assert (prepare_contract(converted, root_instruction=root)["caller_contract_hash"]
            == prepare_contract(hand_written, root_instruction=root)["caller_contract_hash"])

    plain, _ = fields_from_json_schema({"type": "object", "properties": {
        "note": {"type": "string", "title": "备注"}}})
    assert "nullable" not in plain[0]


NULLABLE_SCHEMA = {
    "type": "object",
    "properties": {
        "text": {"anyOf": [{"type": "string"}, {"type": "null"}]},
        "amount": {"anyOf": [{"type": "number"}, {"type": "null"}]},
        "day": {"anyOf": [{"type": "string", "format": "date"}, {"type": "null"}]},
        "kind": {"type": ["string", "null"], "enum": ["A", "B", None]},
        "tags": {"anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "null"}]},
        "box": {"anyOf": [{"type": "object", "properties": {"inner": {"type": "string"}}}, {"type": "null"}]},
        "items": {"type": "array", "items": {"type": "object", "properties": {
            "name": {"type": "string"},
            "alias": {"anyOf": [{"type": "string"}, {"type": "null"}]}}}},
        "plain": {"type": "string"},
    },
}


def test_nullable_survives_compilation_and_null_policy_keeps_the_key():
    fields, root = fields_from_json_schema(NULLABLE_SCHEMA)
    schema = prepare_contract(fields, root_instruction=root)["definition"]["data_schema"]
    props = schema["properties"]
    assert props["text"]["type"] == ["string", "null"]
    assert props["amount"]["type"] == ["number", "null"]
    assert props["day"]["type"] == ["string", "null"] and props["day"]["format"] == "date"
    assert props["kind"]["type"] == ["string", "null"] and props["kind"]["enum"] == ["A", "B", None]
    assert props["tags"]["type"] == ["array", "null"] and props["tags"]["items"] == {"type": "string"}
    assert props["box"]["type"] == ["object", "null"]
    assert props["items"]["items"]["properties"]["alias"]["type"] == ["string", "null"]

    value = apply_null_policy(schema, {
        "text": None, "amount": None, "day": None, "kind": None, "tags": None, "box": None,
        "items": [{"name": None, "alias": None}], "plain": None,
    })
    assert set(value) == {"text", "amount", "day", "kind", "tags", "box", "items"}
    assert value["items"] == [{"alias": None}]
    assert validate_value(schema, value) == []


@pytest.mark.parametrize(("schema", "message"), [
    ({"type": "object", "properties": {"a": {"type": "string", "pattern": "^x"}}}, "pattern"),
    ({"type": "object", "properties": {"a": {"type": "number", "minimum": 0}}}, "minimum"),
    ({"type": "object", "properties": {"a": {"oneOf": [{"type": "string"}, {"type": "number"}]}}}, "oneOf"),
    ({"type": "object", "properties": {"a": {"type": "array", "items": {"type": "number"}}}}, "items"),
    ({"type": "object", "properties": {"a": {"type": "array", "items": {"type": "string", "enum": ["x"]}}}}, "多选"),
    ({"type": "object", "properties": {"a": {"type": "integer", "enum": [1, 2]}}}, "enum"),
    ({"type": "object", "properties": {"a": {"$ref": "https://example.com/s.json"}}}, "$ref"),
    ({"type": "object", "$defs": {"N": {"$ref": "#/$defs/N"}}, "properties": {"a": {"$ref": "#/$defs/N"}}}, "循环"),
    ({"type": "object", "properties": {}}, "properties"),
    ({"type": "object", "properties": {"a": {"type": ["string", "number"]}}}, "单一类型"),
])
def test_constraints_the_platform_cannot_honor_are_rejected(schema, message):
    with pytest.raises(CallerFieldSetError) as exc:
        fields_from_json_schema(schema)
    assert message in str(exc.value)


def test_field_declaration_is_not_mistaken_for_json_schema():
    assert looks_like_json_schema({"type": "object", "properties": {"a": {"type": "string"}}})
    assert looks_like_json_schema({"properties": {"a": {"type": "string"}}})
    assert not looks_like_json_schema({"fields": ["a"], "root_instruction": "x"})
    assert not looks_like_json_schema(["a"])
