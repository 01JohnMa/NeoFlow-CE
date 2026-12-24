"""Schema 检索词：断言可空枚举不把 None 拼成文本。"""

from services.schema_queries import task_field_queries


def test_nullable_enum_options_are_queried_without_none():
    schema = {"type": "object", "properties": {
        "kind": {"type": ["string", "null"], "enum": ["A", "B", None], "description": "类型"}}}
    expected = {"kind": "kind 类型 A B"}
    assert task_field_queries(schema) == expected
    assert "None" not in task_field_queries(schema)["kind"]
