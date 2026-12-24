"""分类 / 拆分的规则（类别清单）校验与归一（ADR-0047 决定 1）。"""

import unicodedata
from typing import Any, Literal

MAX_NAME_CHARS = 200
MAX_DESCRIPTION_CHARS = 2000
MAX_INSTRUCTIONS_CHARS = 5000
UNCATEGORIZED_MODES = ("include", "forbid", "omit")

_RULE_KEYS = {
    "classify": {"categories", "instructions", "max_pages"},
    "split": {"categories", "instructions", "allow_uncategorized"},
}


class CategoryRulesError(ValueError):
    """规则不合格；``message`` 直接给用户看。"""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def normalize_rules(kind: Literal["classify", "split"], raw: Any, *, allow_empty: bool = False) -> dict:
    """返回字段齐全的规则；``allow_empty`` 只给模板草稿用，允许还没有类别。"""
    if not isinstance(raw, dict):
        raise CategoryRulesError("规则必须是一个对象")
    reject_unknown_keys(raw, _RULE_KEYS[kind], "规则")

    categories = raw.get("categories")
    if categories is None:
        categories = []
    if not isinstance(categories, list):
        raise CategoryRulesError("类别清单必须是一个列表")
    if not categories and not allow_empty:
        raise CategoryRulesError("至少需要一个类别")

    normalized = []
    seen: set[str] = set()
    for index, item in enumerate(categories, start=1):
        category = _normalize_category(index, item)
        key = name_key(category["name"])
        if key in seen:
            raise CategoryRulesError(f"类别「{category['name']}」重复")
        seen.add(key)
        normalized.append(category)

    rules: dict = {
        "categories": normalized,
        "instructions": optional_text(raw.get("instructions"), "补充说明", MAX_INSTRUCTIONS_CHARS),
    }
    if kind == "classify":
        max_pages = raw.get("max_pages")
        if max_pages is not None and (type(max_pages) is not int or max_pages < 1):
            raise CategoryRulesError("max_pages（最多查看页数）必须是不小于 1 的整数")
        rules["max_pages"] = max_pages
    else:
        mode = raw.get("allow_uncategorized")
        if mode is None:
            mode = "include"
        if mode not in UNCATEGORIZED_MODES:
            raise CategoryRulesError("allow_uncategorized（未归类页的处理方式）只能是 include、forbid 或 omit")
        rules["allow_uncategorized"] = mode
    return rules


def _normalize_category(index: int, item: Any) -> dict:
    if isinstance(item, str):
        item = {"name": item}
    if not isinstance(item, dict):
        raise CategoryRulesError(f"第 {index} 个类别必须是名称或对象")
    reject_unknown_keys(item, {"name", "description"}, f"第 {index} 个类别")
    name = item.get("name")
    name = name.strip() if isinstance(name, str) else ""
    if not name:
        raise CategoryRulesError(f"第 {index} 个类别没有名称")
    if len(name) > MAX_NAME_CHARS:
        raise CategoryRulesError(f"第 {index} 个类别的名称超过 {MAX_NAME_CHARS} 字")
    description = optional_text(item.get("description"), f"类别「{name}」的说明", MAX_DESCRIPTION_CHARS)
    return {"name": name, "description": description}


def name_key(name: str) -> str:
    """名称查重用的键：全角半角、大小写不同视为同一个名称。"""
    return unicodedata.normalize("NFKC", name).casefold()


# 以下两个校验审核规则（services/review_rules.py）也用，``error`` 是要抛的错误类。
def optional_text(value: Any, label: str, limit: int, error: type[ValueError] = CategoryRulesError) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise error(f"{label}必须是文字")
    text = value.strip()
    if len(text) > limit:
        raise error(f"{label}超过 {limit} 字")
    return text or None


def reject_unknown_keys(value: dict, allowed: set[str], label: str, error: type[ValueError] = CategoryRulesError) -> None:
    unknown = sorted(str(key) for key in value if key not in allowed)
    if unknown:
        raise error(f"{label}里有不认识的字段：{'、'.join(unknown)}")
