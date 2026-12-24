"""Extract schema 契约测试：白名单、nullable/enum 语义、format 与取值校验。"""

import pytest

from services.extract_schema import apply_null_policy, check_schema, schema_hash, validate_value


def _schema(**overrides):
    base = {
        "type": "object",
        "properties": {
            "report_no": {"type": "string", "description": "报告编号"},
            "conclusion": {"type": ["string", "null"], "enum": ["合格", "不合格", None]},
            "line_items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"amount": {"type": "number"}},
                    "required": ["amount"],
                },
            },
        },
        "required": ["report_no"],
        "additionalProperties": False,
    }
    base.update(overrides)
    return base


class TestCheckSchema:
    def test_valid_schema_passes(self):
        assert check_schema(_schema()) == []

    def test_root_must_be_object(self):
        errors = check_schema({"type": "array", "items": {"type": "string"}})
        assert any("object" in item for item in errors)

    def test_unsupported_keyword_rejected(self):
        errors = check_schema(_schema(anyOf=[{"type": "string"}]))
        assert any("anyOf" in item for item in errors)

    def test_business_field_named_like_keyword_allowed(self):
        schema = _schema(
            properties={
                "format": {"type": "string"},
                "items": {"type": "string"},
                "required": {"type": "string"},
            }
        )
        assert check_schema(schema) == []

    def test_unknown_format_rejected_and_date_accepted(self):
        bad = _schema(properties={"d": {"type": "string", "format": "email"}})
        assert any("format" in item for item in check_schema(bad))
        good = _schema(properties={"d": {"type": "string", "format": "date"}})
        assert check_schema(good) == []

    def test_additional_properties_must_be_bool(self):
        bad = _schema(additionalProperties={"type": "string"})
        assert any("additionalProperties" in item for item in check_schema(bad))

    def test_empty_enum_rejected(self):
        bad = _schema(properties={"c": {"type": "string", "enum": []}})
        assert any("enum" in item for item in check_schema(bad))

    def test_nested_keyword_error_reports_path(self):
        bad = _schema(
            properties={
                "buyer": {
                    "type": "object",
                    "properties": {"name": {"type": "string", "minLength": 1}},
                }
            }
        )
        errors = check_schema(bad)
        assert any("$.properties.buyer.properties.name" in item for item in errors)


class TestValidateValue:
    def test_valid_value_passes(self):
        value = {
            "report_no": "WT-1",
            "conclusion": None,
            "line_items": [{"amount": 1.5}],
        }
        assert validate_value(_schema(), value) == []

    def test_missing_required_reports_root(self):
        issues = validate_value(_schema(), {"conclusion": "合格"})
        assert issues and issues[0]["json_path"] == "$"

    def test_array_item_error_reports_index(self):
        value = {"report_no": "WT-1", "line_items": [{"amount": 1}, {"amount": "x"}]}
        issues = validate_value(_schema(), value)
        assert any(item["json_path"] == "$.line_items[1].amount" for item in issues)

    def test_enum_violation_reports_path(self):
        value = {"report_no": "WT-1", "conclusion": "待定"}
        issues = validate_value(_schema(), value)
        assert any(item["json_path"] == "$.conclusion" for item in issues)

    def test_nullable_type_alone_does_not_allow_null_when_enum_lacks_null(self):
        schema = _schema(
            properties={
                "report_no": {"type": "string"},
                "conclusion": {"type": ["string", "null"], "enum": ["A", "B"]},
            }
        )
        issues = validate_value(schema, {"report_no": "WT-1", "conclusion": None})
        assert any(item["json_path"] == "$.conclusion" for item in issues)

    def test_null_in_enum_allows_null(self):
        schema = _schema(
            properties={
                "report_no": {"type": "string"},
                "conclusion": {"type": ["string", "null"], "enum": ["A", None]},
            }
        )
        assert validate_value(schema, {"report_no": "WT-1", "conclusion": None}) == []

    def test_date_format_is_enforced(self):
        schema = _schema(
            properties={
                "report_no": {"type": "string"},
                "sampling_date": {"type": "string", "format": "date"},
            }
        )
        assert validate_value(schema, {"report_no": "WT-1", "sampling_date": "2025-08-14"}) == []
        issues = validate_value(schema, {"report_no": "WT-1", "sampling_date": "2025-13-01"})
        assert issues and issues[0]["json_path"] == "$.sampling_date"

    def test_date_accepts_the_precision_the_source_states(self):
        schema = _schema(properties={"report_no": {"type": "string"}, "d": {"type": "string", "format": "date"}})
        for value in ("2017", "2017-12", "2017-12-31"):
            assert validate_value(schema, {"report_no": "WT-1", "d": value}) == [], value
        for value in ("2017-13", "2017-02-30", "2017-1", "17-12", "0000", "2017年12月", "2017-12-31T00:00"):
            assert validate_value(schema, {"report_no": "WT-1", "d": value}), value

    def test_additional_property_rejected(self):
        issues = validate_value(_schema(), {"report_no": "WT-1", "extra": 1})
        assert issues


class TestSchemaHash:
    def test_hash_is_key_order_insensitive(self):
        first = {"type": "object", "required": ["a"], "properties": {"a": {"type": "string"}}}
        second = {"properties": {"a": {"type": "string"}}, "required": ["a"], "type": "object"}
        assert schema_hash(first) == schema_hash(second)


class TestApplyNullPolicy:
    """ADR-0016 v2：模型填满槽位输出 null，平台校验前执行省略/保留政策。"""

    SCHEMA = {
        "type": "object",
        "properties": {
            "report_no": {"type": "string"},
            "note": {"type": ["string", "null"]},
            "memo": {"type": "string"},
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"name": {"type": "string"}, "alias": {"type": ["string", "null"]}},
                },
            },
        },
        "required": ["report_no"],
        "additionalProperties": False,
    }

    def test_non_nullable_optional_null_omitted_required_null_kept(self):
        value = apply_null_policy(self.SCHEMA, {"report_no": None, "memo": None})
        assert value == {"report_no": None}

    def test_nullable_optional_null_kept(self):
        value = apply_null_policy(self.SCHEMA, {"report_no": "WT-1", "note": None})
        assert value == {"report_no": "WT-1", "note": None}

    def test_nullable_required_null_kept_when_required_allows(self):
        schema = dict(self.SCHEMA, required=["report_no", "note"])
        assert apply_null_policy(schema, {"report_no": "WT-1", "note": None}) == {
            "report_no": "WT-1",
            "note": None,
        }

    def test_recurses_into_array_items(self):
        value = apply_null_policy(
            self.SCHEMA,
            {"report_no": "WT-1", "items": [{"name": "A", "alias": None}, {"name": None, "alias": "x"}]},
        )
        assert value["items"][0] == {"name": "A", "alias": None}
        assert value["items"][1] == {"alias": "x"}

    def test_optional_empty_array_omitted_required_kept(self):
        assert apply_null_policy(self.SCHEMA, {"report_no": "WT-1", "items": []}) == {"report_no": "WT-1"}
        schema = dict(self.SCHEMA, required=["report_no", "items"])
        assert apply_null_policy(schema, {"report_no": "WT-1", "items": []}) == {
            "report_no": "WT-1",
            "items": [],
        }

    def test_non_dict_value_passes_through(self):
        assert apply_null_policy(self.SCHEMA, None) is None
        assert apply_null_policy(self.SCHEMA, "x") == "x"

    def test_unknown_keys_untouched(self):
        value = apply_null_policy(self.SCHEMA, {"report_no": "WT-1", "extra": None})
        assert value == {"report_no": "WT-1", "extra": None}


class TestNullPolicyMatchesValidatorOnNull:
    """评审 S1：可空判定必须与校验器对 None 的裁决一致。

    type 含 "null" 但 enum 未列 null 时，None 过不了 enum 校验——
    省略政策若放行 null，修复轮会让模型「无依据填 null」与校验互相
    顶牛，Job 死循环。省略/保留必须跟 is_valid(None) 对齐。
    """

    def test_enum_without_null_omits_top_level_null(self):
        schema = _schema(
            properties={
                "report_no": {"type": "string"},
                "conclusion": {"type": ["string", "null"], "enum": ["合格", "不合格"]},
            }
        )
        assert apply_null_policy(schema, {"report_no": "WT-1", "conclusion": None}) == {
            "report_no": "WT-1",
        }

    def test_enum_without_null_omits_null_in_array_items(self):
        schema = _schema(
            properties={
                "report_no": {"type": "string"},
                "tags": {"type": "array", "items": {"type": ["string", "null"], "enum": ["a", "b"]}},
            }
        )
        assert apply_null_policy(schema, {"report_no": "WT-1", "tags": ["a", None, "b"]}) == {
            "report_no": "WT-1",
            "tags": ["a", "b"],
        }

    def test_nullable_without_enum_still_keeps_null(self):
        schema = _schema(
            properties={
                "report_no": {"type": "string"},
                "note": {"type": ["string", "null"]},
            }
        )
        assert apply_null_policy(schema, {"report_no": "WT-1", "note": None}) == {
            "report_no": "WT-1",
            "note": None,
        }

    def test_enum_with_null_still_keeps_null(self):
        schema = _schema(
            properties={
                "report_no": {"type": "string"},
                "conclusion": {"type": ["string", "null"], "enum": ["合格", None]},
            }
        )
        assert apply_null_policy(schema, {"report_no": "WT-1", "conclusion": None}) == {
            "report_no": "WT-1",
            "conclusion": None,
        }


class TestEmptyStringPolicy:
    """空串占位视为无依据(裁决 2026-10-13):string 节点的 ""/纯空白按 null 走政策。"""

    def test_optional_string_empty_omitted(self):
        schema = {
            "type": "object",
            "properties": {"memo": {"type": "string"}, "note": {"type": ["string", "null"]}},
            "required": ["note"],
        }
        assert apply_null_policy(schema, {"memo": "", "note": "  "}) == {"note": None}

    def test_required_string_empty_kept_as_null(self):
        schema = {"type": "object", "properties": {"title": {"type": "string"}}, "required": ["title"]}
        assert apply_null_policy(schema, {"title": ""}) == {"title": None}

    def test_nullable_string_empty_becomes_null(self):
        schema = {"type": "object", "properties": {"note": {"type": ["string", "null"]}}}
        assert apply_null_policy(schema, {"note": ""}) == {"note": None}

    def test_non_string_nodes_untouched(self):
        schema = {"type": "object", "properties": {"n": {"type": "number"}}}
        assert apply_null_policy(schema, {"n": ""}) == {"n": ""}


class TestXNeoflowNamespace:
    """x- 扩展命名空间注册制(ADR-0016 2c 前置):仅 x-neoflow-verbatim、仅 string 字段、仅 true。"""

    def test_verbatim_marker_accepted_on_string_field(self):
        errors = check_schema(_schema(properties={
            "criteria": {"type": "string", "x-neoflow-verbatim": True},
        }))
        assert errors == []

    def test_verbatim_marker_rejected_on_non_string(self):
        errors = check_schema(_schema(properties={
            "count": {"type": "number", "x-neoflow-verbatim": True},
        }))
        assert any("仅支持 type 为 string" in e for e in errors)

    def test_verbatim_marker_rejected_when_not_true(self):
        errors = check_schema(_schema(properties={
            "criteria": {"type": "string", "x-neoflow-verbatim": "yes"},
        }))
        assert any("只接受 true" in e for e in errors)

    def test_unknown_x_keywords_still_rejected(self):
        errors = check_schema(_schema(properties={
            "criteria": {"type": "string", "x-neoflow-future": True},
        }))
        assert any("不在本轮支持的关键字内" in e for e in errors)

    def test_arbitrary_vendor_prefix_rejected(self):
        errors = check_schema(_schema(properties={
            "criteria": {"type": "string", "x-other-vendor": True},
        }))
        assert any("不在本轮支持的关键字内" in e for e in errors)


class TestCatalogDerivedKeyword:
    """x-neoflow-catalog-derived(ADR-0043 5a):仅 true、仅叶字段、不能与 catalog-key 同标。"""

    def test_derived_marker_accepted_on_leaf_fields(self):
        schema = _schema(properties={
            "region": {"type": ["string", "null"], "x-neoflow-catalog-derived": True},
            "match_status": {"type": "string", "enum": ["确定匹配", "模糊匹配", "未匹配"],
                             "x-neoflow-catalog-derived": True},
            "confirmed": {"type": "boolean", "x-neoflow-catalog-derived": True},
            "score": {"type": ["number", "null"], "x-neoflow-catalog-derived": True},
            "status": {"enum": ["确定匹配", "模糊匹配", "未匹配"], "x-neoflow-catalog-derived": True},
            "centers": {"type": "array", "items": {
                "type": "object", "properties": {
                    "match_status": {"type": "string", "x-neoflow-catalog-derived": True},
                },
            }},
        })
        assert check_schema(schema) == []

    def test_derived_marker_rejected_when_not_true(self):
        errors = check_schema(_schema(properties={
            "region": {"type": "string", "x-neoflow-catalog-derived": "yes"},
        }))
        assert any("x-neoflow-catalog-derived" in e and "只接受 true" in e for e in errors)

    @pytest.mark.parametrize("node", [
        {"type": "object", "properties": {"name": {"type": "string"}}},
        {"type": "array", "items": {"type": "string"}},
        {"properties": {"name": {"type": "string"}}},
        {"type": ["string", "array"]},
    ])
    def test_derived_marker_rejected_on_non_leaf_fields(self, node):
        errors = check_schema(_schema(properties={
            "x": {**node, "x-neoflow-catalog-derived": True},
        }))
        assert any("x-neoflow-catalog-derived" in e and "叶字段" in e for e in errors)

    def test_derived_marker_rejected_together_with_catalog_key(self):
        for node in (
            {"type": "string", "x-neoflow-catalog-key": "name", "x-neoflow-catalog-derived": True},
            {"type": "string", "x-neoflow-catalog-derived": True, "x-neoflow-catalog-key": "name"},
        ):
            errors = check_schema(_schema(properties={"institution": node}))
            assert any("不能与 x-neoflow-catalog-key 同时标注" in e for e in errors)
