"""按次字段集编译器：白名单校验、六类型编译、description 合成（ADR-0013/0015）。"""

import json

import pytest

from services.caller_field_set import (
    CallerFieldSetError,
    compile_caller_field_set,
)
from services.extract_schema import check_schema


V3_SLICE = {
    "fields": [
        {"key": "project_name", "label": "项目名称", "type": "string"},
        {
            "key": "blinding_method",
            "label": "盲法",
            "type": "enum",
            "options": ["开放", "单盲", "双盲"],
        },
        {
            "key": "planned_start_date",
            "label": "计划开始日期",
            "type": "date",
            "format": "yyyy-MM-dd",
        },
        {"key": "planned_subject_count", "label": "试验总设计例数", "type": "number"},
        {
            "key": "control_products",
            "label": "对照产品",
            "type": "product[]",
            "itemFields": [
                {"key": "name", "label": "产品名称", "type": "string"},
                {
                    "key": "dosage_form",
                    "label": "剂型",
                    "type": "enum",
                    "options": ["片剂", "缓释片", "胶囊剂"],
                },
                {"key": "specification_model", "label": "规格", "type": "string"},
            ],
        },
    ]
}


_ROOT_INSTRUCTION = "整体抽取说明：仅依据原文抽取下列字段；原文无依据的字段整体省略。"


def compile_slice() -> dict:
    return compile_caller_field_set(
        json.dumps(V3_SLICE, ensure_ascii=False), root_instruction=_ROOT_INSTRUCTION
    )


def test_compile_returns_definition_shape():
    definition = compile_slice()
    assert definition["target"] == "per_doc"
    schema = definition["data_schema"]
    assert schema["type"] == "object"
    assert schema["additionalProperties"] is False
    assert schema["description"] == _ROOT_INSTRUCTION
    assert set(schema["properties"]) == {
        "project_name",
        "blinding_method",
        "planned_start_date",
        "planned_subject_count",
        "control_products",
    }


def test_missing_root_instruction_rejected():
    with pytest.raises(CallerFieldSetError):
        compile_caller_field_set(json.dumps(V3_SLICE), root_instruction="")
    with pytest.raises(CallerFieldSetError):
        compile_caller_field_set(json.dumps(V3_SLICE), root_instruction="   ")


def test_compiled_schema_passes_internal_check_schema():
    assert check_schema(compile_slice()["data_schema"]) == []


def test_string_field_compiles_with_label_description():
    node = compile_slice()["data_schema"]["properties"]["project_name"]
    assert node == {"type": "string", "description": "项目名称"}


def test_label_missing_falls_back_to_key():
    payload = {"fields": [{"key": "project_scope", "type": "string"}]}
    node = compile_caller_field_set(json.dumps(payload), root_instruction=_ROOT_INSTRUCTION)["data_schema"]["properties"]["project_scope"]
    assert node["description"] == "project_scope"


def test_enum_field_keeps_options_label_only_description():
    node = compile_slice()["data_schema"]["properties"]["blinding_method"]
    assert node["type"] == "string"
    assert node["enum"] == ["开放", "单盲", "双盲"]
    assert node["description"] == "盲法"


def test_path_enum_description_stays_label_only():
    payload = {
        "fields": [
            {
                "key": "indication",
                "label": "适应症",
                "type": "enum",
                "options": ["肿瘤 / 实体瘤 / 肺癌", "心血管 / 高血压"],
            }
        ]
    }
    node = compile_caller_field_set(json.dumps(payload, ensure_ascii=False), root_instruction=_ROOT_INSTRUCTION)["data_schema"]["properties"]["indication"]
    assert node["description"] == "适应症"
    assert node["enum"] == ["肿瘤 / 实体瘤 / 肺癌", "心血管 / 高血压"]


def test_date_field_compiles_with_format_label_only():
    node = compile_slice()["data_schema"]["properties"]["planned_start_date"]
    assert node["type"] == "string"
    assert node["format"] == "date"
    assert node["description"] == "计划开始日期"


def test_number_field_label_only_description():
    node = compile_slice()["data_schema"]["properties"]["planned_subject_count"]
    assert node["type"] == "number"
    assert node["description"] == "试验总设计例数"


def test_string_array_field_compiles():
    payload = {
        "fields": [{"key": "investigators", "label": "研究者", "type": "string[]"}]
    }
    node = compile_caller_field_set(json.dumps(payload), root_instruction=_ROOT_INSTRUCTION)["data_schema"]["properties"]["investigators"]
    assert node["type"] == "array"
    assert node["items"] == {"type": "string"}
    assert node["description"] == "研究者"


def test_product_field_compiles_recursively_without_required():
    node = compile_slice()["data_schema"]["properties"]["control_products"]
    items = node["items"]
    assert items["type"] == "object"
    assert items["additionalProperties"] is False
    assert set(items["properties"]) == {"name", "dosage_form", "specification_model"}
    assert items["properties"]["dosage_form"]["enum"] == ["片剂", "缓释片", "胶囊剂"]
    schema = compile_slice()["data_schema"]
    assert "required" not in schema
    assert "required" not in items


def _reject(payload, match):
    with pytest.raises(CallerFieldSetError, match=match):
        compile_caller_field_set(
            json.dumps(payload, ensure_ascii=False), root_instruction=_ROOT_INSTRUCTION
        )


def test_reject_non_json():
    with pytest.raises(CallerFieldSetError, match="不是合法 JSON"):
        compile_caller_field_set("{oops", root_instruction=_ROOT_INSTRUCTION)


def test_reject_non_object_root():
    _reject([{"key": "a", "type": "string"}], "必须是 JSON 对象")


def test_reject_top_level_metadata_keys():
    payload = dict(V3_SLICE, scene="PRJ_BASIC_INFO", trialType="药物", registrationType="注册类")
    _reject(payload, "顶层只接受 fields")


def test_reject_missing_or_empty_fields():
    _reject({"fields": []}, "必须是非空数组")
    _reject({}, "必须是非空数组")


def test_reject_non_object_entry():
    _reject({"fields": ["oops"]}, "必须是对象")


def test_reject_bad_keys():
    _reject({"fields": [{"key": "a", "type": "string", "hint": "x"}]}, "不支持的键")
    _reject({"fields": [{"key": "a", "type": "string", "required": True}]}, "不支持的键")


def test_reject_duplicate_keys_in_same_level():
    payload = {
        "fields": [
            {"key": "a", "type": "string"},
            {"key": "a", "label": "重复", "type": "string"},
        ]
    }
    _reject(payload, "同级字段键名重复")


def test_reject_duplicate_keys_inside_item_fields():
    payload = {
        "fields": [
            {
                "key": "products",
                "type": "product[]",
                "itemFields": [
                    {"key": "name", "type": "string"},
                    {"key": "name", "type": "string"},
                ],
            }
        ]
    }
    _reject(payload, "同级字段键名重复")


def test_reject_blank_key():
    _reject({"fields": [{"key": " ", "type": "string"}]}, "key 必须是非空字符串")
    _reject({"fields": [{"type": "string"}]}, "key 必须是非空字符串")


def test_reject_unknown_type():
    _reject({"fields": [{"key": "a", "type": "text"}]}, "只支持")


def test_reject_type_inapplicable_keys():
    _reject(
        {"fields": [{"key": "a", "type": "string", "options": ["x"]}]},
        "不接受这些键",
    )
    _reject(
        {"fields": [{"key": "a", "type": "enum", "format": "yyyy-MM-dd", "options": ["x"]}]},
        "不接受这些键",
    )


def test_reject_bad_date_format():
    _reject(
        {"fields": [{"key": "a", "type": "date", "format": "dd/MM/yyyy"}]},
        r"a\.format 必须是 yyyy-MM-dd",
    )
    _reject({"fields": [{"key": "a", "type": "date"}]}, r"a\.format 必须是 yyyy-MM-dd")


def test_reject_enum_without_options():
    _reject({"fields": [{"key": "a", "type": "enum"}]}, "必须是非空字符串数组")
    _reject(
        {"fields": [{"key": "a", "type": "enum", "options": []}]},
        "必须是非空字符串数组",
    )
    _reject(
        {"fields": [{"key": "a", "type": "enum", "options": ["x", 1]}]},
        "必须是非空字符串数组",
    )


def test_reject_product_without_item_fields():
    _reject({"fields": [{"key": "a", "type": "product[]"}]}, "itemFields 必须是非空数组")


def test_reject_explicit_null():
    _reject(
        {"fields": [{"key": "a", "type": "string", "label": None}]},
        "显式 null",
    )


def test_nullable_is_accepted_for_every_type_and_compiles_to_null_union():
    payload = {"fields": [
        {"key": "s", "type": "string", "nullable": True},
        {"key": "ss", "type": "string[]", "nullable": True},
        {"key": "n", "type": "number", "nullable": True},
        {"key": "i", "type": "integer", "nullable": True},
        {"key": "b", "type": "boolean", "nullable": True},
        {"key": "d", "type": "date", "format": "yyyy-MM-dd", "nullable": True},
        {"key": "e", "type": "enum", "options": ["A", "B"], "nullable": True},
        {"key": "o", "type": "object", "nullable": True,
         "itemFields": [{"key": "inner", "type": "string", "nullable": True}]},
        {"key": "p", "type": "product[]", "nullable": True,
         "itemFields": [{"key": "name", "type": "string", "nullable": True}]},
    ]}
    definition = compile_caller_field_set(json.dumps(payload), root_instruction=_ROOT_INSTRUCTION)
    props = definition["data_schema"]["properties"]
    assert props["s"]["type"] == ["string", "null"]
    assert props["ss"]["type"] == ["array", "null"] and props["ss"]["items"] == {"type": "string"}
    assert props["n"]["type"] == ["number", "null"]
    assert props["i"]["type"] == ["integer", "null"]
    assert props["b"]["type"] == ["boolean", "null"]
    assert props["d"]["type"] == ["string", "null"] and props["d"]["format"] == "date"
    assert props["e"]["type"] == ["string", "null"] and props["e"]["enum"] == ["A", "B", None]
    assert props["o"]["type"] == ["object", "null"]
    assert props["o"]["properties"]["inner"]["type"] == ["string", "null"]
    assert props["p"]["type"] == ["array", "null"]
    assert props["p"]["items"]["properties"]["name"]["type"] == ["string", "null"]
    assert check_schema(definition["data_schema"]) == []


def test_nullable_only_accepts_true_even_nested():
    for value in (False, "true", 1, []):
        _reject(
            {"fields": [{"key": "a", "type": "string", "nullable": value}]},
            "只接受 true",
        )
    _reject(
        {"fields": [{"key": "p", "type": "product[]", "itemFields": [
            {"key": "a", "type": "string", "nullable": False}]}]},
        "只接受 true",
    )


def test_rule_field_rejects_nullable():
    _reject(
        {"fields": [{"key": "a", "type": "string", "nullable": True,
                     "rule_ref": {"id": "text.full_content", "version": "1"}}]},
        "规则字段不支持 nullable",
    )
