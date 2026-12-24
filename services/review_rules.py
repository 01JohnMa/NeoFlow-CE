"""审核的规则（审核点清单）校验与归一。"""

from typing import Any

from services.category_rules import name_key, optional_text, reject_unknown_keys

MAX_CHECKS = 200
MAX_NAME_CHARS = 200
MAX_REQUIREMENT_CHARS = 2000
MAX_INSTRUCTIONS_CHARS = 5000
MAX_DOCUMENT_LABELS = 10
MAX_LABEL_CHARS = 50
SEVERITIES = ("high", "medium", "low")


class ReviewRulesError(ValueError):
    """规则不合格；``message`` 直接给用户看。"""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def normalize_review_rules(raw: Any, *, allow_empty: bool = False) -> dict:
    """返回字段齐全的规则；``allow_empty`` 只给模板草稿用，允许还没有审核点。"""
    if not isinstance(raw, dict):
        raise ReviewRulesError("规则必须是一个对象")
    reject_unknown_keys(raw, {"checks", "instructions", "document_labels"}, "规则", ReviewRulesError)

    checks = [] if raw.get("checks") is None else raw["checks"]
    if not isinstance(checks, list):
        raise ReviewRulesError("审核点清单必须是一个列表")
    if not checks and not allow_empty:
        raise ReviewRulesError("至少需要一个审核点")
    if len(checks) > MAX_CHECKS:
        raise ReviewRulesError(f"审核点最多 {MAX_CHECKS} 个")

    return {
        "checks": _unique([_normalize_check(i, item) for i, item in enumerate(checks, start=1)],
                          lambda check: check["name"], "审核点"),
        "instructions": optional_text(
            raw.get("instructions"), "补充说明", MAX_INSTRUCTIONS_CHARS, ReviewRulesError),
        "document_labels": _normalize_labels(raw.get("document_labels")),
    }


def _normalize_check(index: int, item: Any) -> dict:
    if isinstance(item, str):
        item = {"name": item}
    if not isinstance(item, dict):
        raise ReviewRulesError(f"第 {index} 个审核点必须是名称或对象")
    reject_unknown_keys(item, {"name", "requirement", "severity"}, f"第 {index} 个审核点", ReviewRulesError)
    name = item.get("name")
    name = name.strip() if isinstance(name, str) else ""
    if not name:
        raise ReviewRulesError(f"第 {index} 个审核点没有名称")
    if len(name) > MAX_NAME_CHARS:
        raise ReviewRulesError(f"第 {index} 个审核点的名称超过 {MAX_NAME_CHARS} 字")
    requirement = optional_text(
        item.get("requirement"), f"审核点「{name}」的要求", MAX_REQUIREMENT_CHARS, ReviewRulesError)
    severity = item.get("severity")
    if severity is None:
        severity = "medium"
    if severity not in SEVERITIES:
        raise ReviewRulesError(f"审核点「{name}」的严重程度只能是 high、medium 或 low")
    return {"name": name, "requirement": requirement, "severity": severity}


def _normalize_labels(value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ReviewRulesError("文档标签必须是一个列表")
    if len(value) > MAX_DOCUMENT_LABELS:
        raise ReviewRulesError(f"文档标签最多 {MAX_DOCUMENT_LABELS} 个")
    labels = []
    for item in value:
        label = item.strip() if isinstance(item, str) else ""
        if not label or len(label) > MAX_LABEL_CHARS:
            raise ReviewRulesError(f"每个文档标签必须是 1–{MAX_LABEL_CHARS} 字的文字")
        labels.append(label)
    return _unique(labels, str, "文档标签")


def _unique(items: list, name_of, label: str) -> list:
    seen: set[str] = set()
    for item in items:
        name = name_of(item)
        if name_key(name) in seen:
            raise ReviewRulesError(f"{label}「{name}」重复")
        seen.add(name_key(name))
    return items
