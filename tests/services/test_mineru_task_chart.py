"""Synthetic chart shapes observed in a MinerU 4.1.3 standard/ocr parse of a scanned report."""

import pytest

from services.mineru_task_normalizer import (
    MinerUTaskOutputError,
    normalize_task_middle,
)


def document(blocks):
    return {
        "schema": "docvortex.middle",
        "schema_version": "2.0",
        "metadata": {"file_suffix": "pdf", "producer": {"version": "4.1.3"}},
        "extensions": {"mineru": {"tier": "standard", "parse_mode": "ocr"}},
        "pages": [{"page_idx": 0, "blocks": blocks}],
    }


def chart_block(index, *, body="", footnotes=(), caption=None):
    # 实测形态：chart 容器 + chart_body（空字符串 + 图片资源）+ 若干 chart_footnote 文本。
    box = [0.074, 0.232, 0.925, 0.75]
    content = [{"type": "chart_body", "index": index, "bbox": box,
                "image_path": f"images/page_0_chart_{index}.jpg", "content": body}]
    if caption:
        content.append({"type": "chart_caption", "content": [{"type": "text", "content": caption}]})
    for text in footnotes:
        content.append({"type": "chart_footnote", "content": [{"type": "text", "content": text}]})
    return {"index": index, "type": "chart", "bbox": box, "content": content}


def test_chart_is_an_uninterpreted_visual_and_keeps_footnote_text():
    result = normalize_task_middle(document([
        chart_block(0, footnotes=("0.67~25Hz AC50 25mm/s 10mm/mV", "2026-07-19 16:16:31")),
    ]))
    block = result.pages[0].blocks[0]
    assert block.type == "chart"
    assert block.source == "unknown"
    assert block.image_path == "images/page_0_chart_0.jpg"
    assert block.text.startswith("0.67~25Hz AC50 25mm/s 10mm/mV\n2026-07-19 16:16:31\n")
    assert "Image placeholder" in block.text
    assert result.engine["provider_block_types"]["chart"] == 1
    assert result.engine["image_placeholders"] == ["p1-b1"]
    # 图内容未经解释：该页不能当作"已完整解析"。
    assert result.engine["coverage"]["page_states"] == {"1": "unknown"}
    assert result.engine["coverage"]["uninterpreted_image_pages"] == [1]


def test_chart_caption_and_nonempty_body_text_are_retained():
    result = normalize_task_middle(document([
        chart_block(0, body="<table><tr><td>1</td></tr></table>", caption="图 1 心电图"),
    ]))
    text = result.pages[0].blocks[0].text
    assert "图 1 心电图" in text
    assert "<table><tr><td>1</td></tr></table>" in text


def test_chart_body_without_asset_reference_fails_visibly():
    bad = chart_block(0)
    del bad["content"][0]["image_path"]
    with pytest.raises(MinerUTaskOutputError):
        normalize_task_middle(document([bad]))


def test_chart_with_unknown_child_kind_keeps_text_and_flags_the_page():
    bad = chart_block(0, footnotes=("ECG note",))
    bad["content"].append({"type": "chart_legend", "content": "legend text"})
    result = normalize_task_middle(document([bad]))
    assert "legend text" in result.pages[0].blocks[0].text
    assert any("content kind 'chart_legend'" in warning for warning in result.warnings)
