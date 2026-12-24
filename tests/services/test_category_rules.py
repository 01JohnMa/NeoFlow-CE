"""分类 / 拆分规则归一。"""

import pytest

from services.category_rules import CategoryRulesError, normalize_rules


def test_normalizes_and_fills_every_key():
    assert normalize_rules("classify", {"categories": [" 发票 ", {"name": "合同", "description": "  "}]}) == {
        "categories": [{"name": "发票", "description": None}, {"name": "合同", "description": None}],
        "instructions": None,
        "max_pages": None,
    }
    assert normalize_rules("split", {"categories": ["a"], "instructions": " x "}) == {
        "categories": [{"name": "a", "description": None}],
        "instructions": "x",
        "allow_uncategorized": "include",
    }


def test_limits_are_inclusive():
    rules = normalize_rules("classify", {
        "categories": [{"name": "n" * 200, "description": "d" * 2000}],
        "instructions": "i" * 5000,
        "max_pages": 1,
    })
    assert rules["max_pages"] == 1


@pytest.mark.parametrize(
    "kind, raw, message",
    [
        ("classify", None, "规则必须是一个对象"),
        ("classify", {"categories": []}, "至少需要一个类别"),
        ("classify", {"categories": "发票"}, "必须是一个列表"),
        ("classify", {"categories": ["a", {"name": " "}]}, "第 2 个类别没有名称"),
        ("classify", {"categories": [1]}, "第 1 个类别必须是名称或对象"),
        ("classify", {"categories": ["发票", "发票 "]}, "类别「发票」重复"),
        ("classify", {"categories": ["ＡBC", "abc"]}, "类别「abc」重复"),
        ("classify", {"categories": ["n" * 201]}, "名称超过 200 字"),
        ("classify", {"categories": [{"name": "a", "description": "d" * 2001}]}, "类别「a」的说明超过 2000 字"),
        ("classify", {"categories": [{"name": "a", "desc": "x"}]}, "第 1 个类别里有不认识的字段：desc"),
        ("classify", {"categories": ["a"], "instructions": "i" * 5001}, "补充说明超过 5000 字"),
        ("classify", {"categories": ["a"], "max_pages": 0}, "max_pages"),
        ("classify", {"categories": ["a"], "max_pages": True}, "max_pages"),
        ("classify", {"categories": ["a"], "allow_uncategorized": "omit"}, "不认识的字段：allow_uncategorized"),
        ("split", {"categories": ["a"], "max_pages": 1}, "不认识的字段：max_pages"),
        ("split", {"categories": ["a"], "allow_uncategorized": "drop"}, "allow_uncategorized"),
    ],
)
def test_rejects_with_message_naming_the_item(kind, raw, message):
    with pytest.raises(CategoryRulesError) as error:
        normalize_rules(kind, raw)
    assert message in error.value.message


def test_allow_empty_only_relaxes_the_category_count():
    assert normalize_rules("split", {}, allow_empty=True)["categories"] == []
    with pytest.raises(CategoryRulesError):
        normalize_rules("split", {"categories": [""]}, allow_empty=True)
