"""调用方字段按模板当前发布版本继承说明，模板其余字段一并抽取（ADR-0032、ADR-0048）。纯函数，无 IO。

键相同，或键不在模板同层、没写 standard_key 但名称归一化后与模板同层恰好一个字段的 label 或别名
完全相等，才算同一字段：类型、说明、枚举选项逐项检查，任何一项对不上都只按名称抽，并标出要记入
模板字段库的字段；不做相似匹配。调用方自己写的说明、规则或 resolution=free 一律保留。

调用方的字段清单只补充或改写模板，不缩小范围：没被清单对应上的模板字段原样排在后面。
"""
import re
import unicodedata
from copy import deepcopy

from services.extract_provenance import fingerprint
from services.field_matching import _has_custom_description, _pointer, _shape, without_nullable

MODE = "template_v1"
VERSION = "template-matcher-v3"
# 这些结论的字段记入模板字段库：模板里没有，或同键/同名但写法不同
RECORDED_REASONS = frozenset({"new_field", "unknown_standard", "type_conflict", "label_conflict", "option_conflict"})
# 键不同但属于同一字段的结论：模板那一份不再另抽
_SAME_FIELD_REASONS = frozenset({"", "no_standard_description"})
_NOT_TEXT = re.compile(r"[\W_]+")
_QUOTED = re.compile(r"「([^」]+)」")


def compact_label(text):
    return _NOT_TEXT.sub("", unicodedata.normalize("NFKC", text or "")).casefold()


def labels_compatible(first, second):
    """去掉空白和标点后相同，或较短名称的字按顺序都出现在较长名称里。"""
    a, b = compact_label(first), compact_label(second)
    if not a or not b:
        return a == b
    short, long = sorted((a, b), key=len)
    remaining = iter(long)
    return all(char in remaining for char in short)


def _type_shape(node):
    """类型与格式；枚举只比是否为枚举，不比选项；对象只比到自身一层。"""
    node = without_nullable(node)
    shape = {"type": node.get("type"), "format": node.get("format"), "enum": "enum" in node}
    if isinstance(node.get("items"), dict):
        shape["items"] = _type_shape(node["items"])
    return shape


def _children(node):
    if isinstance(node.get("properties"), dict):
        return node["properties"], "/properties/"
    items = node.get("items")
    if isinstance(items, dict) and isinstance(items.get("properties"), dict):
        return items["properties"], "/items/properties/"
    return None, None


def _foreign_options(description, template_node, caller_node):
    template_options, caller_options = set(template_node.get("enum") or []), set(caller_node.get("enum") or [])
    return [token for token in _QUOTED.findall(description or "")
            if token in template_options and token not in caller_options]


def _verdict(entry, caller_node, standard, template_label, explicit, template_aliases=()):
    """单个字段对模板同层字段的结论；空串表示继承。"""
    if _type_shape(caller_node) != _type_shape(standard):
        return "type_conflict"
    label = entry.get("label") or entry["key"]
    aliases = {compact_label(alias) for alias in template_aliases if isinstance(alias, str)} - {""}
    if not explicit and label != entry["key"] and template_label and not (
        labels_compatible(label, template_label) or compact_label(label) in aliases
    ):
        return "label_conflict"
    description = standard.get("description") or ""
    if not description.strip() or compact_label(description) in {compact_label(template_label), compact_label(entry["key"])}:
        return "no_standard_description"
    if _foreign_options(description, standard, caller_node):
        return "option_conflict"
    return ""


def _name_index(template_props, ui, ui_prefix):
    """模板同层字段按归一化后的 label 或别名索引；同名多字段会落在同一集合里。"""
    index = {}
    for key in template_props:
        metadata = ui.get(ui_prefix + _pointer(key)) or {}
        names = [metadata.get("label")] + list(metadata.get("aliases") or [])
        for name in names:
            if not isinstance(name, str):
                continue
            normalized = compact_label(name)
            if normalized:
                index.setdefault(normalized, set()).add(key)
    return index


def _match(entries, caller_props, template_props, ui, path_prefix, ui_prefix, audit, inherited_from_parent):
    result = {}
    covered = set()
    name_index = _name_index(template_props, ui, ui_prefix)
    for entry in entries:
        key = entry["key"]
        node = deepcopy(caller_props[key])
        path = path_prefix + _pointer(key)
        explicit = "standard_key" in entry
        overridden = entry.get("resolution") == "free" or "rule_ref" in entry or _has_custom_description(entry)
        name_matched = False
        if explicit:
            standard_key = entry["standard_key"]
        elif key in template_props or overridden:
            standard_key = key
        else:
            candidates = name_index.get(compact_label(entry.get("label") or key), set())
            name_matched = len(candidates) == 1
            standard_key = next(iter(candidates)) if name_matched else key
        standard = template_props.get(standard_key)
        metadata = ui.get(ui_prefix + _pointer(standard_key)) or {}
        template_label = metadata.get("label", "")
        template_aliases = metadata.get("aliases")
        if not isinstance(template_aliases, list):
            template_aliases = []
        if overridden:
            reason = "caller_override"
        elif standard is None:
            reason = "unknown_standard" if explicit else "new_field"
        else:
            reason = _verdict(entry, node, standard, template_label, explicit, template_aliases)
        matched = reason == ""
        if reason in _SAME_FIELD_REASONS or (explicit and overridden):
            covered.add(standard_key)
        source = ("parent" if inherited_from_parent else "unique_alias" if name_matched
                  else "explicit_key" if explicit else "exact_key")
        audit[path] = {"status": "matched" if matched else "free",
                       "source": source if matched else "none",
                       "standard_key": standard_key if standard is not None else None, "reason": reason}
        if matched:
            node["description"] = standard["description"]
            # 逐字标记随说明一起继承：调用方只传字段名，否则模板上的标记对真实调用不起作用。
            if standard.get("x-neoflow-verbatim") is True:
                node["x-neoflow-verbatim"] = True
            child_props, child_infix = _children(node)
            standard_children, standard_infix = _children(standard)
            if child_props and standard_children is not None and child_infix == standard_infix:
                matched_children = _match(entry.get("itemFields", []), child_props, standard_children, ui,
                                          path + child_infix, ui_prefix + _pointer(standard_key) + standard_infix,
                                          audit, True)
                if child_infix == "/properties/":
                    node["properties"] = matched_children
                else:
                    node["items"]["properties"] = matched_children
        result[key] = node
    for key, standard in template_props.items():
        if key in covered or key in result:
            continue
        result[key] = deepcopy(standard)
        audit[path_prefix + _pointer(key)] = {"status": "added", "source": "template", "standard_key": key,
                                              "reason": "template_only"}
    return result


def match_fields_to_template(entries, properties, *, revision):
    """返回（继承并补齐后的 properties, 冻结的匹配记录）。revision 是模板当前发布版本。"""
    if not revision or not revision.get("id"):
        raise ValueError("模板没有可用的已发布修订")
    definition = revision.get("definition") or {}
    catalog = definition.get("data_schema") or {}
    ui = definition.get("ui") or {}
    fields = {}
    result = _match(entries, properties, catalog.get("properties") or {}, ui, "/properties/", "/properties/",
                    fields, False)
    audit = {"mode": MODE, "matcher_version": VERSION, "revision_id": revision["id"],
             "catalog_sha256": fingerprint({"data_schema": catalog, "ui": ui}), "fields": fields}
    return result, audit


def library_rows(audit, entries, properties):
    """要记入模板字段库的字段：路径、名称、编译后的节点、形状摘要、记入原因。"""
    rows = []

    def walk(items, props, prefix):
        for entry in items:
            path = prefix + _pointer(entry["key"])
            record = audit["fields"].get(path)
            node = props[entry["key"]]
            if record and record["reason"] in RECORDED_REASONS:
                node = without_nullable(node)
                rows.append({"path": path, "label": entry.get("label") or entry["key"], "node": node,
                             "shape_sha256": fingerprint(_shape(node)), "reason": record["reason"]})
            elif record and record["status"] == "matched":
                child_props, infix = _children(node)
                if child_props:
                    walk(entry.get("itemFields", []), child_props, path + infix)

    walk(entries, properties, "/properties/")
    return rows
