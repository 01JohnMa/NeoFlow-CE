"""Extract schema 契约：JSON Schema 子集的白名单校验与取值校验（#32 v3.1）。

本轮子集：type / properties / items / required / enum / description /
format / additionalProperties。
- 根节点必须是 object（schema 描述单个实例，target 决定外层形状）；
- 不支持的关键字明确拒绝，不静默忽略、不改写 schema；
- format 仅支持 date，其余在提交时拒绝；date 取值接受原文精度 YYYY / YYYY-MM / YYYY-MM-DD；
- 取值校验用 Draft 2020-12 + FormatChecker，错误带 JSON 路径。
"""

from datetime import date
import hashlib
import json
import re
from typing import Any, Dict, List

from services.field_matching import ANNOTATION, valid_audit

from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import SchemaError

SUPPORTED_KEYWORDS = frozenset({
    "type",
    "properties",
    "items",
    "required",
    "enum",
    "description",
    "format",
    "additionalProperties",
})
# x- 平台扩展命名空间(ADR-0016):显式注册制,未知关键字仍一律拒绝。
# x-neoflow-verbatim:标记顶层 string 字段为逐字字段——给模型看的 schema 里该字段换成 {start,end}
# 块范围,模型回块 id 时平台从原文切片;模型仍回文本时按证据块首末对齐(见 apply_verbatim_fields)。
# 嵌套字段里的标记不生效;未标记的 string 字段不做对齐。
# x-neoflow-catalog-key(ADR-0043):值为目录列名,该字段的值只能来自调用方目录对应列。
# x-neoflow-catalog-derived(ADR-0043 5a):值为 true,该字段的值依据目录 lookup 结果判断或照抄,不来自原文。
X_NEOFLOW_KEYWORDS = frozenset({
    "x-neoflow-verbatim", "x-neoflow-field-rule", ANNOTATION,
    "x-neoflow-catalog-key", "x-neoflow-catalog-derived",
})
SUPPORTED_TYPES = frozenset({
    "object",
    "array",
    "string",
    "number",
    "integer",
    "boolean",
    "null",
})
SUPPORTED_FORMATS = frozenset({"date"})
FORMAT_CHECKER = FormatChecker()
_SOURCE_PRECISION_DATE = re.compile(r"(\d{4})(?:-(\d{2})(?:-(\d{2}))?)?")


@FORMAT_CHECKER.checks("date")
def _source_precision_date(value: Any) -> bool:
    """日期按原文精度取值：原文只写到年或年月时为 YYYY / YYYY-MM，写到日时为合法的 YYYY-MM-DD。"""
    if not isinstance(value, str):
        return True
    match = _SOURCE_PRECISION_DATE.fullmatch(value)
    if match is None:
        return False
    year, month, day = (int(part) if part else 1 for part in match.groups())
    try:
        date(year, month, day)
    except ValueError:
        return False
    return True


def check_schema(schema: Any) -> List[str]:
    if not isinstance(schema, dict):
        return ["data_schema 必须是 JSON 对象"]

    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        return [f"data_schema 语法非法: {exc.message}"]

    errors = _check_keywords(schema, "$")
    if schema.get("type") != "object":
        errors.append("$.type 必须是 object（schema 根节点只描述单个实例）")
    return errors


def validate_value(schema: Dict[str, Any], value: Any) -> List[Dict[str, str]]:
    """按 schema 校验一次抽取结果；返回 [{json_path, message}]（空表示通过）。"""
    validator = Draft202012Validator(schema, format_checker=FORMAT_CHECKER)
    issues: List[Dict[str, str]] = []
    for error in sorted(validator.iter_errors(value), key=lambda item: list(item.absolute_path)):
        path = "$" + "".join(
            f"[{part}]" if isinstance(part, int) else f".{part}"
            for part in error.absolute_path
        )
        issues.append({"json_path": path, "message": error.message})
    return issues


def apply_null_policy(schema: Dict[str, Any], value: Any) -> Any:
    """null 政策平台化（ADR-0016 v2）：校验前先行整理模型输出。

    模型按「填满每个槽位」契约对无依据字段输出 null；本函数把
    非必填且不可空字段的 null 省略（省略语义平台侧兜底）。可空字段
    （校验器判定 None 合法：type 含 "null" 且 enum 等未排除 null）
    声明了 null 语义，null 原样保留（与 v1 透传一致）；
    必填字段的 null 留给 validate_value fail-closed（触发修复轮）。
    数组与嵌套对象按 items/properties 递归；无 schema 依据的键不动。
    """
    if not isinstance(value, dict) or not isinstance(schema, dict):
        return value
    required = set(schema.get("required") or [])
    properties = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    result: Dict[str, Any] = {}
    for key, item in value.items():
        node = properties.get(key)
        if (
            isinstance(node, dict)
            and isinstance(item, str)
            and not item.strip()
            and _declares_string(node)
        ):
            item = None
        if (
            isinstance(node, dict)
            and item == []
            and key not in required
            and _declares_array(node)
        ):
            item = None
        if (
            item is None
            and isinstance(node, dict)
            and key not in required
            and not _allows_null(node)
        ):
            continue
        if isinstance(node, dict):
            item = _apply_null_policy_node(node, item)
        result[key] = item
    return result


def _declares_string(node: Dict[str, Any]) -> bool:
    node_type = node.get("type")
    types = node_type if isinstance(node_type, list) else [node_type]
    return "string" in types


def _declares_array(node: Dict[str, Any]) -> bool:
    node_type = node.get("type")
    types = node_type if isinstance(node_type, list) else [node_type]
    return "array" in types


def _allows_null(node: Dict[str, Any]) -> bool:
    """节点是否声明 null 语义：以 Draft 2020-12 对 None 的校验结果为准，
    type、enum 及未来的组合关键字统一判定。type 含 "null" 但 enum 未列
    null 的字段，None 过不了 enum 校验，视为不可空——null 由省略政策兜底，
    避免修复轮「无依据填 null」与 enum 校验互相顶牛的死循环（评审 S1）。
    """
    return Draft202012Validator(node).is_valid(None)


def _apply_null_policy_node(node: Dict[str, Any], value: Any) -> Any:
    if isinstance(value, dict):
        return apply_null_policy(node, value)
    if isinstance(value, list):
        items = node.get("items") if isinstance(node.get("items"), dict) else None
        if items is not None:
            return [
                _apply_null_policy_node(items, entry)
                for entry in value
                if not (entry is None and not _allows_null(items))
            ]
    return value


def schema_hash(schema: Dict[str, Any]) -> str:
    canonical = json.dumps(schema, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _check_keywords(node: Any, path: str) -> List[str]:
    if not isinstance(node, dict):
        return [f"{path} 必须是 JSON 对象"]

    errors: List[str] = []
    for key in node:
        if key not in SUPPORTED_KEYWORDS and key not in X_NEOFLOW_KEYWORDS:
            errors.append(f"{path}.{key} 不在本轮支持的关键字内")
        if key == ANNOTATION:
            if path != "$" or not valid_audit(node[key]):
                errors.append(f"{path}.{key} 必须为根级固定版本字段匹配审计")
        elif key == "x-neoflow-field-rule":
            ref = node[key]
            if (node.get("type") != "string" or not isinstance(ref, dict)
                    or set(ref) != {"id", "version", "sha256", "source_description"}
                    or not isinstance(ref.get("source_description"), str)
                    or any(not isinstance(ref.get(k), str) or not ref[k].strip() for k in ("id", "version"))
                    or not isinstance(ref.get("sha256"), str) or len(ref["sha256"]) != 64
                    or any(c not in "0123456789abcdef" for c in ref["sha256"])):
                errors.append(f"{path}.{key} 必须为 string 字段的固定规则 id/version/sha256 注解")
        elif key == "x-neoflow-catalog-key":
            # ADR-0043：值为目录列名，只允许用在 type 为 string（可带 null）的字段上。
            column = node[key]
            node_type = node.get("type")
            types = node_type if isinstance(node_type, list) else [node_type]
            string_only = types and "string" in types and set(types) <= {"string", "null"}
            if not isinstance(column, str) or not column.strip():
                errors.append(f"{path}.{key} 必须是非空字符串（目录列名）")
            if not string_only:
                errors.append(f"{path}.{key} 仅支持 type 为 string 的字段")
        elif key == "x-neoflow-catalog-derived":
            # ADR-0043 5a：只接受 true，只允许叶字段（非 object/array，可带 null），不能与 catalog-key 同标。
            node_type = node.get("type")
            types = node_type if isinstance(node_type, list) else [node_type]
            leaf_only = (
                "properties" not in node and "items" not in node
                if node_type is None else bool(types) and all(
                    isinstance(item, str) and item in {"string", "number", "integer", "boolean", "null"}
                    for item in types
                )
            )
            if node[key] is not True:
                errors.append(f"{path}.{key} 只接受 true")
            if not leaf_only:
                errors.append(f"{path}.{key} 仅支持非 object/array 的叶字段")
            if "x-neoflow-catalog-key" in node:
                errors.append(f"{path}.{key} 不能与 x-neoflow-catalog-key 同时标注")
        elif key in X_NEOFLOW_KEYWORDS:
            node_type = node.get("type")
            types = node_type if isinstance(node_type, list) else [node_type]
            if node.get(key) is not True:
                errors.append(f"{path}.{key} 只接受 true")
            elif "string" not in types or len(types) != 1:
                errors.append(f"{path}.{key} 仅支持 type 为 string 的字段")

    node_type = node.get("type")
    if node_type is not None:
        types = node_type if isinstance(node_type, list) else [node_type]
        if not types or any(str(item) not in SUPPORTED_TYPES for item in types):
            errors.append(f"{path}.type 非法: {node_type}")

    fmt = node.get("format")
    if fmt is not None and fmt not in SUPPORTED_FORMATS:
        errors.append(f"{path}.format 不支持: {fmt}（仅支持 {sorted(SUPPORTED_FORMATS)}）")

    required = node.get("required")
    if required is not None and (
        not isinstance(required, list) or any(not isinstance(item, str) for item in required)
    ):
        errors.append(f"{path}.required 必须是字符串数组")

    enum = node.get("enum")
    if enum is not None and (not isinstance(enum, list) or not enum):
        errors.append(f"{path}.enum 必须是非空数组")

    additional = node.get("additionalProperties")
    if additional is not None and not isinstance(additional, bool):
        errors.append(f"{path}.additionalProperties 仅支持布尔值")

    properties = node.get("properties")
    if properties is not None:
        if not isinstance(properties, dict):
            errors.append(f"{path}.properties 必须是对象")
        else:
            for name, subschema in properties.items():
                errors.extend(_check_keywords(subschema, f"{path}.properties.{name}"))

    items = node.get("items")
    if items is not None:
        if not isinstance(items, dict):
            errors.append(f"{path}.items 必须是 JSON 对象（不支持元组形式）")
        else:
            errors.extend(_check_keywords(items, f"{path}.items"))

    return errors
