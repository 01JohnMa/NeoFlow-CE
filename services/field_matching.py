"""Deterministic, configuration-scoped business description inheritance at admission."""
from copy import deepcopy
from services.extract_provenance import fingerprint

ANNOTATION = "x-neoflow-field-resolution"
MODE = "hybrid_v1"


def _pointer(key):
    return key.replace("~", "~0").replace("/", "~1")


def without_nullable(node):
    """可空是调用方的返回偏好，不属于字段形状或模板知识。"""
    result = {}
    for key, value in node.items():
        if key == "type" and isinstance(value, list) and "null" in value:
            kinds = [kind for kind in value if kind != "null"]
            result[key] = kinds[0] if len(kinds) == 1 else kinds
        elif key == "enum" and isinstance(value, list) and None in value:
            result[key] = [item for item in value if item is not None]
        elif key == "properties" and isinstance(value, dict):
            result[key] = {name: without_nullable(child) for name, child in value.items()}
        elif key == "items" and isinstance(value, dict):
            result[key] = without_nullable(value)
        else:
            result[key] = value
    return result


def _shape(node):
    """Descriptions/annotations are not shape; enum and required order are immaterial."""
    node = without_nullable(node)
    result = {}
    for key, value in node.items():
        if key == "description" or key.startswith("x-neoflow-"):
            continue
        if key == "properties":
            result[key] = {name: _shape(child) for name, child in value.items()}
        elif key == "items" and isinstance(value, dict):
            result[key] = _shape(value)
        elif key in {"enum", "required"}:
            result[key] = sorted(value, key=fingerprint)
        else:
            result[key] = value
    return result



def _inherit_descriptions(target, standard):
    result = deepcopy(target)
    if standard.get("description"):
        result["description"] = standard["description"]
    for key, node in result.get("properties", {}).items():
        result["properties"][key] = _inherit_descriptions(node, standard["properties"][key])
    if isinstance(result.get("items"), dict):
        result["items"] = _inherit_descriptions(result["items"], standard["items"])
    return result


def _has_custom_description(entry):
    return "description" in entry or any(_has_custom_description(e) for e in entry.get("itemFields", []))


def _nested_label_conflict(entry, standard, ui, prefix):
    for child in entry.get("itemFields", []):
        key = child["key"]
        node = standard.get("items", {}).get("properties", {}).get(key, {})
        path = prefix + "/items/properties/" + _pointer(key)
        known_label = (ui.get(path) or {}).get("label", "")
        if (child.get("label") or key) not in {key, known_label, node.get("description", "")}:
            return True
        if _nested_label_conflict(child, node, ui, path):
            return True
    return False


def resolve_fields(entries, properties, *, selection, revision):
    """Resolve only this published snapshot. Returns properties and frozen audit."""
    if (not isinstance(selection, dict) or set(selection) != {"mode", "revision_id"}
            or selection.get("mode") != MODE
            or not isinstance(selection.get("revision_id"), str) or not selection["revision_id"]):
        raise ValueError("field_resolution 必须包含 mode=hybrid_v1 和固定 revision_id")
    if not revision or selection["revision_id"] != revision.get("id"):
        raise ValueError("field_resolution.revision_id 与所选配置当前发布版本不一致；请确认新版本后重试")
    definition = revision.get("definition") or {}
    catalog = definition.get("data_schema") or {}
    standards = catalog.get("properties") or {}
    ui = definition.get("ui") or {}
    labels = {key: (ui.get('/properties/' + _pointer(key)) or {}).get('label', '') for key in standards}
    aliases = {}
    for key, label in labels.items():
        if isinstance(label, str) and label:
            aliases.setdefault(label, set()).add(key)
    digest = fingerprint({"data_schema": catalog, "ui": ui})
    audit = {"mode": MODE, "revision_id": revision["id"], "catalog_sha256": digest, "fields": {}}
    result = deepcopy(properties)
    for entry in entries:
        key = entry["key"]
        node = result[key]
        source, standard_key, reason = "none", None, "no_match"
        if entry.get("resolution") == "free":
            reason = "explicit_free"
        elif "rule_ref" in entry:
            reason = "explicit_rule"
        elif _has_custom_description(entry):
            reason = "custom_description"
        else:
            if "standard_key" in entry:
                source, standard_key = "explicit_key", entry["standard_key"]
                reason = "unknown_standard" if standard_key not in standards else ""
            elif key in standards:
                source, standard_key, reason = "exact_key", key, ""
            else:
                candidates = aliases.get(key, set()) | aliases.get(entry.get("label", ""), set())
                if len(candidates) == 1:
                    source, standard_key, reason = "unique_alias", next(iter(candidates)), ""
                elif candidates:
                    reason = "ambiguous_alias"
            if standard_key in standards:
                standard = standards[standard_key]
                label = entry.get("label") or key
                label_candidates = aliases.get(label, set())
                allowed_labels = {standard_key, labels[standard_key], standard.get("description", "")}
                if not entry.get("label") or key == standard_key:
                    allowed_labels.add(key)
                if len(label_candidates) > 1:
                    reason = "ambiguous_alias"
                elif label_candidates and standard_key not in label_candidates:
                    reason = "label_conflict"
                elif label not in allowed_labels:
                    reason = "label_conflict"
                elif standard_key in catalog.get("required", []) or _shape(node) != _shape(standard):
                    reason = "shape_conflict"
                elif _nested_label_conflict(entry, standard, ui, "/properties/" + _pointer(standard_key)):
                    reason = "nested_label_conflict"
                elif not standard.get("description"):
                    reason = "missing_standard_description"
                else:
                    reason = ""
                    result[key] = _inherit_descriptions(node, standard)
        record = {"status": "matched" if not reason else "free", "source": source,
                  "standard_key": standard_key, "reason": reason}
        audit["fields"]['/properties/' + _pointer(key)] = record
        def record_children(children, prefix):
            for child in children:
                path = prefix + '/items/properties/' + _pointer(child['key'])
                audit['fields'][path] = {**record, "source": "parent" if not reason else "none"}
                record_children(child.get('itemFields', []), path)
        record_children(entry.get('itemFields', []), '/properties/' + _pointer(key))
    return result, audit


def valid_audit(value):
    """Validate stored structure, never consult a mutable catalog at execution time."""
    if (not isinstance(value, dict) or set(value) != {'mode', 'revision_id', 'catalog_sha256', 'fields'}
            or value.get('mode') != MODE or not isinstance(value.get('revision_id'), str)
            or not value['revision_id'] or not isinstance(value.get('fields'), dict)):
        return False
    digest = value.get('catalog_sha256')
    if not isinstance(digest, str) or len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest):
        return False
    for path, record in value['fields'].items():
        if (not isinstance(path, str) or not path.startswith('/properties/') or not isinstance(record, dict)
                or set(record) != {'status', 'source', 'standard_key', 'reason'}
                or not isinstance(record.get('status'), str)
                or record['status'] not in {'matched', 'free'}
                or not isinstance(record.get('source'), str)
                or record['source'] not in {'none', 'exact_key', 'explicit_key', 'unique_alias', 'parent'}
                or not isinstance(record.get('reason'), str)
                or (record.get('standard_key') is not None and not isinstance(record['standard_key'], str))):
            return False
    return True
