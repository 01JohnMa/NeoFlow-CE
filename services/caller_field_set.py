"""按次字段集（Per-call Field Set）的准入编译：调用方声明 → 执行 data_schema。

纯函数、无 IO。声明是对端线上格式（v3 干净六键），JSON Schema 仍是内部唯一
执行契约（ADR-0013）：编译产物与 Configuration 的 data_schema 同构，稳定后可
直接模板化。校验 fail-closed——白名单外的键与显式 null 一律拒绝，坏声明在
受理时以 422 暴露，不藏进抽取质量里。

通用抽取说明（根级 description）来自调用方所引用 Configuration 的
Root Instruction（root_instruction，ADR-0015：每模版各自维护的整体抽取说明），
由准入路由从已发布 Revision 取值传入；本模块不再内置任何场景文案。

未引用规则时字段 description 只存「标签」（ADR-0016：类型级取值指导不再烘焙进存储描述——
它会污染检索词、且与填满槽位契约冲突；指导统一进 extract_prompt.RULES 固定规则，
场景文案进 root_instruction）。
"""

import json
from services.field_matching import ANNOTATION, resolve_fields
from services.template_field_matching import match_fields_to_template
from services.field_rules import FieldRuleError, apply_field_rule
from typing import Any, Dict, List, Mapping, Optional

FIELD_TYPES = frozenset({"string", "string[]", "number", "integer", "boolean", "date", "enum", "object", "product[]"})

_ENTRY_KEYS = frozenset({"key", "label", "type", "options", "format", "itemFields", "rule_ref", "nullable"})

_KEYS_BY_TYPE: Dict[str, frozenset] = {
    "string": frozenset({"key", "label", "type", "rule_ref"}),
    "string[]": frozenset({"key", "label", "type"}),
    "number": frozenset({"key", "label", "type"}),
    "integer": frozenset({"key", "label", "type"}),
    "boolean": frozenset({"key", "label", "type"}),
    "date": frozenset({"key", "label", "type", "format"}),
    "enum": frozenset({"key", "label", "type", "options"}),
    "object": frozenset({"key", "label", "type", "itemFields"}),
    "product[]": frozenset({"key", "label", "type", "itemFields"}),
}

_DATE_FORMAT = "yyyy-MM-dd"


class CallerFieldSetError(ValueError):
    """声明不合法；消息面向 422 直接展示给调用方。"""


def compile_caller_field_set(payload: str, *, root_instruction: str, published_revision: Optional[Dict[str, Any]] = None,
                             match_template: bool = False) -> Dict[str, Any]:
    """把调用方声明 JSON 字符串编译为执行 definition（target + data_schema）。

    root_instruction 是该次调用所引用 Configuration 的整体抽取说明（ADR-0015），
    烘焙为编译产物 data_schema 的根级 description；为空直接拒绝（fail-closed）。
    任何结构违规抛 CallerFieldSetError；产物与 Configuration 的 definition
    同构，可直接交给 build_execution_spec 冻结。

    match_template=True 且声明不带 field_resolution 时，按 published_revision 逐字段继承说明（ADR-0032），
    匹配记录放在返回值的 field_matching 里，由调用方冻结进 execution_spec，不进 data_schema。
    """
    root = (root_instruction or "").strip()
    if not root:
        raise CallerFieldSetError("缺少整体抽取说明（root_instruction）：所引用配置需补填并重新发布")
    try:
        declaration = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise CallerFieldSetError(f"data_schema 不是合法 JSON: {exc.msg} (line {exc.lineno} col {exc.colno})") from exc
    if not isinstance(declaration, dict):
        raise CallerFieldSetError("data_schema 必须是 JSON 对象")
    unknown = set(declaration) - {"fields", "field_resolution"}
    if unknown:
        raise CallerFieldSetError(
            "data_schema 顶层只接受 fields/field_resolution，不支持这些键：" + ", ".join(sorted(unknown))
        )
    fields = declaration.get("fields")
    if not isinstance(fields, list) or not fields:
        raise CallerFieldSetError("fields 必须是非空数组")

    hybrid = "field_resolution" in declaration
    by_template = match_template and not hybrid
    properties = _compile_properties(fields, "fields", hybrid=hybrid or by_template)
    audit = template_audit = None
    if hybrid:
        try:
            properties, audit = resolve_fields(fields, properties, selection=declaration["field_resolution"], revision=published_revision)
        except ValueError as exc:
            raise CallerFieldSetError(str(exc)) from exc
    elif by_template:
        try:
            properties, template_audit = match_fields_to_template(fields, properties, revision=published_revision)
        except ValueError as exc:
            raise CallerFieldSetError(str(exc)) from exc
    return {
        "target": "per_doc",
        "data_schema": {
            "type": "object",
            "description": root,
            "properties": properties,
            **({ANNOTATION: audit} if hybrid else {}),
            "additionalProperties": False,
        },
        **({"field_matching": template_audit} if by_template else {}),
    }


def _compile_properties(fields: List[Any], where: str, *, hybrid: bool = False) -> Dict[str, Any]:
    properties: Dict[str, Any] = {}
    seen: set = set()
    for index, entry in enumerate(fields):
        node_where = f"{where}[{index}]"
        if not isinstance(entry, dict):
            raise CallerFieldSetError(f"{node_where} 必须是对象")
        for name, value in entry.items():
            if value is None:
                raise CallerFieldSetError(
                    f"{node_where}.{name} 为显式 null；不适用的属性不要输出"
                )
        extra = {"description", "resolution", "standard_key"} if hybrid else set()
        unknown = set(entry) - _ENTRY_KEYS - extra
        if unknown:
            raise CallerFieldSetError(
                f"{node_where} 含不支持的键：" + ", ".join(sorted(unknown))
            )

        key = entry.get("key")
        if not isinstance(key, str) or not key.strip() or key != key.strip():
            raise CallerFieldSetError(f"{node_where}.key 必须是非空字符串且不含首尾空白")
        if key in seen:
            raise CallerFieldSetError(f"同级字段键名重复：{key}")
        seen.add(key)

        field_type = entry.get("type")
        if field_type not in FIELD_TYPES:
            raise CallerFieldSetError(
                f"{key}.type 只支持 {'/'.join(sorted(FIELD_TYPES))}，实际：{field_type!r}"
            )

        allowed = _KEYS_BY_TYPE[field_type]
        mismatched = set(entry) - allowed - extra - {"nullable"}
        if mismatched:
            raise CallerFieldSetError(
                f"{key}（type={field_type}）不接受这些键：" + ", ".join(sorted(mismatched))
            )

        if "nullable" in entry and entry["nullable"] is not True:
            raise CallerFieldSetError(f"{node_where}.nullable 只接受 true")

        label = entry.get("label")
        if "label" in entry and not isinstance(label, str):
            raise CallerFieldSetError(f"{key}.label 必须是字符串")

        if hybrid:
            for attr in ("description", "standard_key"):
                if attr in entry and (not isinstance(entry[attr], str) or not entry[attr].strip()):
                    raise CallerFieldSetError(f"{node_where}.{attr} 必须是非空字符串")
            if "resolution" in entry and entry["resolution"] != "free":
                raise CallerFieldSetError(f"{node_where}.resolution 仅接受 free")
            if where != "fields" and ("standard_key" in entry or "resolution" in entry):
                raise CallerFieldSetError(f"{node_where} 嵌套字段匹配由父字段决定")
        node = _compile_node(entry, key, label, field_type, node_where, hybrid=hybrid)
        if entry.get("nullable") is True:
            node["type"] = [node["type"], "null"]
            if "enum" in node:
                node["enum"] = [*node["enum"], None]
        if "description" in entry:
            node["description"] = entry["description"]
        if "rule_ref" in entry:
            if "nullable" in entry:
                raise CallerFieldSetError(f"{node_where}.nullable 规则字段不支持 nullable")
            if where != "fields":
                raise CallerFieldSetError(f"{node_where}.rule_ref 本版仅支持顶层 string 字段")
            try:
                node = apply_field_rule(node, entry["rule_ref"])
            except FieldRuleError as exc:
                raise CallerFieldSetError(f"{node_where}: {exc}") from exc
        properties[key] = node
    return properties


def _compile_node(
    entry: Mapping[str, Any],
    key: str,
    label: Optional[str],
    field_type: str,
    node_where: str,
    *, hybrid: bool = False,
) -> Dict[str, Any]:
    """按类型编译单个字段为 JSON Schema 片段；description 只存标签（ADR-0016）。"""
    base = label or key

    if field_type == "enum":
        options = entry.get("options")
        if (
            not isinstance(options, list)
            or not options
            or any(not isinstance(item, str) or not item for item in options)
        ):
            raise CallerFieldSetError(f"{key}.options 必须是非空字符串数组")
        return {"type": "string", "enum": list(options), "description": base}

    if field_type == "date":
        if entry.get("format") != _DATE_FORMAT:
            raise CallerFieldSetError(f"{key}.format 必须是 {_DATE_FORMAT}")
        return {"type": "string", "format": "date", "description": base}

    if field_type in ("number", "integer", "boolean"):
        return {"type": field_type, "description": base}

    if field_type == "string":
        return {"type": "string", "description": base}

    if field_type == "string[]":
        return {"type": "array", "items": {"type": "string"}, "description": base}

    item_fields = entry.get("itemFields")
    if not isinstance(item_fields, list) or not item_fields:
        raise CallerFieldSetError(f"{key}.itemFields 必须是非空数组")
    if field_type == "object":
        return {
            "type": "object",
            "properties": _compile_properties(item_fields, f"{node_where}.itemFields", hybrid=hybrid),
            "additionalProperties": False,
            "description": base,
        }
    return {
        "type": "array",
        "items": {
            "type": "object",
            "properties": _compile_properties(item_fields, f"{node_where}.itemFields", hybrid=hybrid),
            "additionalProperties": False,
        },
        "description": base,
    }
