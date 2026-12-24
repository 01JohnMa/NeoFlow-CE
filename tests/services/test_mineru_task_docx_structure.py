"""Synthetic DOCX content shapes observed in a completed task artifact."""

import pytest

from services.mineru_task_normalizer import MinerUTaskOutputError, normalize_task_middle


def document(block_type, content):
    return {
        "schema": "docvortex.middle",
        "schema_version": "2.0",
        "metadata": {"file_suffix": "docx"},
        "extensions": {"mineru": {"tier": "flash", "parse_mode": "txt"}},
        "pages": [{"page_idx": 0, "blocks": [{"index": 0, "type": block_type, "content": content}]}],
    }


def text(value):
    return {"type": "text", "content": value}


def test_nested_index_preserves_titles_and_order():
    result = normalize_task_middle(document("index", [
        {"type": "paragraph_title", "content": [text("Chapter "), text("1")]},
        {"type": "index", "content": [
            {"type": "paragraph_title", "content": [text("Section 1.1")]},
            {"type": "index", "content": [
                {"type": "paragraph_title", "content": [text("Section 1.1.1")]},
            ]},
        ]},
        {"type": "paragraph_title", "content": [text("Chapter 2")]},
    ]))
    assert result.pages[0].blocks[0].text == "Chapter 1\nSection 1.1\nSection 1.1.1\nChapter 2"


@pytest.mark.parametrize("block_type", ["text", "list"])
def test_hyperlink_preserves_inline_text_and_spacing(block_type):
    result = normalize_task_middle(document(block_type, [
        {"type": "text", "content": [
            text("Before "),
            {"type": "hyperlink", "url": "https://example.invalid/private", "content": [text("reference "), text("42")]},
            text(" after"),
        ]},
    ]))
    assert result.pages[0].blocks[0].text == "Before reference 42 after"


def test_top_level_hyperlink_joins_adjacent_runs_without_merging_other_paragraphs():
    result = normalize_task_middle(document("text", [
        text("Previous paragraph"),
        text("Before "),
        {"type": "hyperlink", "content": [text("reference")]},
        text(" after"),
        text("Next paragraph"),
    ]))
    assert result.pages[0].blocks[0].text == "Previous paragraph\nBefore reference after\nNext paragraph"


def test_unknown_index_child_is_not_silently_dropped():
    result = normalize_task_middle(document("index", [
        {"type": "index", "content": [{"type": "unrecognized", "content": "x"}]},
    ]))
    assert result.pages[0].blocks[0].text == "x"
    assert any("content kind 'unrecognized'" in warning for warning in result.warnings)


def test_hyperlink_outside_inline_text_is_not_assumed_safe():
    # 位置不对的链接不当作正常行内链接：只保留可见文字，目标不跟随，并上报这一页。
    result = normalize_task_middle(document("table", [
        {"type": "hyperlink", "content": [text("reference")]},
    ]))
    assert result.pages[0].blocks[0].text == "reference"
    assert any("content kind 'hyperlink'" in warning for warning in result.warnings)
