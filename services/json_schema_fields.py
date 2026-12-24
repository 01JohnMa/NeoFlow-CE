"""调用方直传标准 JSON Schema 时转换为平台字段声明（纯函数，无 IO）。

转换产物与 fields 声明同构，后续登记、合同身份、字段匹配与抽取全部沿用字段声明链路。
只认结构与说明；无法如实执行的约束（取值范围、正则、多分支组合等）明确拒绝，不静默丢弃。
format 在 Draft 2020-12 里默认只是注解：date 映射为日期字段，其余字符串 format 按普通字符串处理。
"""

from typing import Any, Dict, List, Optional, Tuple

from services.caller_field_set import CallerFieldSetError

DATE_FORMAT = "yyyy-MM-dd"
# 只是说明或平台本就不能强制的关键字：读取 title/description/nullable，其余忽略
_ANNOTATIONS = frozenset({
    "title", "description", "required", "additionalProperties", "$schema", "$id", "$comment",
    "examples", "default", "nullable", "readOnly", "writeOnly", "deprecated",
})
_STRUCTURE = frozenset({"type", "properties", "items", "enum", "format", "$ref", "anyOf", "oneOf", "$defs", "definitions"})


def looks_like_json_schema(declaration: Any) -> bool:
    """字段声明以 fields 为键；带 properties 或根类型 object 而没有 fields 的对象按 JSON Schema 处理。"""
    return isinstance(declaration, dict) and "fields" not in declaration and (
        "properties" in declaration or declaration.get("type") == "object"
    )


def fields_from_json_schema(schema: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """返回 (字段声明列表, 根级说明)。根级说明来自根 description，没有时为 None。"""
    root, _ = _resolve(schema, schema, "$", set())
    if _single_type(root, "$") != "object":
        raise CallerFieldSetError("data_schema 根节点必须是 type=object 的 JSON Schema")
    fields = _object_fields(root, schema, "$")
    description = root.get("description")
    root_instruction = description.strip() if isinstance(description, str) and description.strip() else None
    return fields, root_instruction


def _object_fields(node: Dict[str, Any], root: Dict[str, Any], where: str) -> List[Dict[str, Any]]:
    properties = node.get("properties")
    if not isinstance(properties, dict) or not properties:
        raise CallerFieldSetError(f"{where}.properties 必须是非空对象")
    return [_field(key, child, root, f"{where}.properties.{key}") for key, child in properties.items()]


def _field(key: str, raw: Any, root: Dict[str, Any], where: str) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        raise CallerFieldSetError(f"{where} 必须是 JSON Schema 对象")
    node, nullable = _resolve(raw, root, where, set())
    field: Dict[str, Any] = {"key": key, "label": _text(node.get("title")) or key}
    description = _text(node.get("description"))
    if description and description != field["label"]:
        field["description"] = description
    kind = _single_type(node, where)
    if kind == "string":
        if "enum" in node:
            field.update(type="enum", options=_string_options(node["enum"], where))
        elif node.get("format") == "date":
            field.update(type="date", format=DATE_FORMAT)
        else:
            field["type"] = "string"
    elif kind in ("number", "integer", "boolean"):
        if "enum" in node:
            raise CallerFieldSetError(f"{where}.enum 只支持字符串候选值")
        field["type"] = kind
    elif kind == "object":
        field.update(type="object", itemFields=_object_fields(node, root, where))
    elif kind == "array":
        items = node.get("items")
        if not isinstance(items, dict):
            raise CallerFieldSetError(f"{where}.items 必须是 JSON Schema 对象")
        items, _ = _resolve(items, root, f"{where}.items", set())
        item_kind = _single_type(items, f"{where}.items")
        if item_kind == "string" and "enum" in items:
            raise CallerFieldSetError(f"{where}.items.enum 多选枚举数组暂不支持，请改为字符串数组或单选枚举")
        if item_kind == "string":
            field["type"] = "string[]"
        elif item_kind == "object":
            field.update(type="product[]", itemFields=_object_fields(items, root, f"{where}.items"))
            item_description = _text(items.get("description"))
            if item_description:  # 字段声明没有「单条记录」的说明位，并入数组字段的说明
                field["description"] = "\n".join(filter(None, (field.get("description"), f"每项：{item_description}")))
        else:
            raise CallerFieldSetError(f"{where}.items 只支持字符串或对象数组")
    else:
        raise CallerFieldSetError(f"{where}.type 不支持 {kind}")
    if nullable:
        field["nullable"] = True
    return field


def _resolve(node: Dict[str, Any], root: Dict[str, Any], where: str, seen: set) -> Tuple[Dict[str, Any], bool]:
    """展开本地 $ref 与「X 或 null」的 anyOf/oneOf，并检查关键字白名单。

    第二个返回值表示调用方是否把 null 声明为合法取值。
    """
    unknown = sorted(set(node) - _ANNOTATIONS - _STRUCTURE)
    if unknown:
        raise CallerFieldSetError(f"{where} 含平台无法执行的约束：" + ", ".join(unknown))
    if "$ref" in node:
        ref = node["$ref"]
        if not isinstance(ref, str) or not ref.startswith(("#/$defs/", "#/definitions/")):
            raise CallerFieldSetError(f"{where}.$ref 只支持本文档内 #/$defs/ 或 #/definitions/ 引用")
        if ref in seen:
            raise CallerFieldSetError(f"{where}.$ref 存在循环引用：{ref}")
        section, name = ref[2:].split("/", 1)
        target = (root.get(section) or {}).get(name)
        if not isinstance(target, dict):
            raise CallerFieldSetError(f"{where}.$ref 指向不存在的定义：{ref}")
        merged = {**target, **{k: v for k, v in node.items() if k != "$ref"}}
        return _resolve(merged, root, where, seen | {ref})
    for combinator in ("anyOf", "oneOf"):
        if combinator in node:
            branches = node[combinator]
            if not isinstance(branches, list):
                raise CallerFieldSetError(f"{where}.{combinator} 必须是数组")
            null_branch = any(isinstance(b, dict) and b.get("type") == "null" for b in branches)
            real = [b for b in branches if not (isinstance(b, dict) and b.get("type") == "null")]
            if len(real) != 1 or not isinstance(real[0], dict):
                raise CallerFieldSetError(f"{where}.{combinator} 只支持「某一类型或 null」两种取值")
            branch, branch_nullable = _resolve(real[0], root, where, seen)
            merged = {**branch, **{k: v for k, v in node.items() if k != combinator}}
            resolved, nullable = _resolve(merged, root, where, seen)
            return resolved, nullable or null_branch or branch_nullable
    return node, _declares_null(node)


def _declares_null(node: Dict[str, Any]) -> bool:
    """按 type、enum 与 OpenAPI nullable 注解判断 null 是否在声明范围内。"""
    if node.get("nullable") is True:
        return True
    kind = node.get("type")
    if isinstance(kind, list):
        if "null" not in kind:
            return False
        enum = node.get("enum")
        return not (isinstance(enum, list) and None not in enum)
    if kind is None and isinstance(node.get("enum"), list):
        return None in node["enum"]
    return False


def _single_type(node: Dict[str, Any], where: str) -> str:
    kind = node.get("type")
    if kind is None and "properties" in node:
        kind = "object"
    if kind is None and "enum" in node:
        kind = "string"
    if isinstance(kind, list):
        kinds = [k for k in kind if k != "null"]
        if len(kinds) != 1:
            raise CallerFieldSetError(f"{where}.type 只支持单一类型（可附带 null）")
        kind = kinds[0]
    if not isinstance(kind, str):
        raise CallerFieldSetError(f"{where} 缺少 type")
    return kind


def _string_options(values: Any, where: str) -> List[str]:
    if not isinstance(values, list):
        raise CallerFieldSetError(f"{where}.enum 必须是数组")
    options = [v for v in values if v is not None]
    if not options or any(not isinstance(v, str) or not v for v in options):
        raise CallerFieldSetError(f"{where}.enum 只支持非空字符串候选值")
    return options


def _text(value: Any) -> Optional[str]:
    return value.strip() if isinstance(value, str) and value.strip() else None
