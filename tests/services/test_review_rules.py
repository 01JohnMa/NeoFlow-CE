"""审核规则归一与内置清单。"""

import pytest

from services import review_library
from services.review_rules import ReviewRulesError, normalize_review_rules


def test_rules_are_completed_and_trimmed():
    rules = normalize_review_rules({
        "checks": [" 签字齐全 ", {"name": "金额一致", "requirement": "  ", "severity": "high"},
                   {"name": "日期", "requirement": " 不早于下单日 "}],
        "instructions": " ",
        "document_labels": [" 订单 "],
    })
    assert rules == {
        "checks": [
            {"name": "签字齐全", "requirement": None, "severity": "medium"},
            {"name": "金额一致", "requirement": None, "severity": "high"},
            {"name": "日期", "requirement": "不早于下单日", "severity": "medium"},
        ],
        "instructions": None,
        "document_labels": ["订单"],
    }
    assert normalize_review_rules(rules) == rules


def test_drafts_may_be_empty_and_200_checks_fit():
    assert normalize_review_rules({}, allow_empty=True) == {
        "checks": [], "instructions": None, "document_labels": []}
    assert len(normalize_review_rules({"checks": [str(n) for n in range(200)]})["checks"]) == 200


@pytest.mark.parametrize("raw", [
    None,
    {},
    {"checks": []},
    {"checks": "金额一致"},
    {"checks": ["a"], "scene": "合同"},
    {"checks": [1]},
    {"checks": [""]},
    {"checks": ["x" * 201]},
    {"checks": [str(n) for n in range(201)]},
    {"checks": ["ABC", "ａｂｃ"]},
    {"checks": [{"name": "a", "requirement": "x" * 2001}]},
    {"checks": [{"name": "a", "requirement": 1}]},
    {"checks": [{"name": "a", "severity": "urgent"}]},
    {"checks": [{"name": "a", "weight": 1}]},
    {"checks": ["a"], "instructions": "x" * 5001},
    {"checks": ["a"], "document_labels": "发票"},
    {"checks": ["a"], "document_labels": [""]},
    {"checks": ["a"], "document_labels": ["x" * 51]},
    {"checks": ["a"], "document_labels": ["PO", "po"]},
    {"checks": ["a"], "document_labels": [str(n) for n in range(11)]},
])
def test_invalid_rules_are_refused_in_chinese(raw):
    with pytest.raises(ReviewRulesError) as caught:
        normalize_review_rules(raw)
    assert any("一" <= char <= "鿿" for char in caught.value.message)


def test_every_shipped_library_file_is_valid():
    files = sorted(review_library.LIBRARY_DIR.glob("*.json"))
    assert files
    entries = [review_library.load_entry(path) for path in files]
    assert len({entry["id"] for entry in entries}) == len(entries)
    assert all(entry["name"] and entry["rules"]["checks"] for entry in entries)
    assert review_library.load_library() == entries


def test_a_broken_library_file_is_left_out(tmp_path, monkeypatch):
    (tmp_path / "02.json").write_text('{"name": "好", "rules": {"checks": ["a"]}}', encoding="utf-8")
    (tmp_path / "01.json").write_text("{", encoding="utf-8")
    monkeypatch.setattr(review_library, "LIBRARY_DIR", tmp_path)
    assert [entry["id"] for entry in review_library.load_library()] == ["02"]
