"""Block types are kept exactly as MinerU 4.1.3 sends them; nothing is translated or gated."""

import pytest

from services.mineru_task_normalizer import (
    _KNOWN_BLOCK_TYPES,
    MinerUTaskOutputError,
    normalize_task_middle,
)
from services.parse_result import (
    FOOTER_BLOCK_TYPES,
    PAGE_DECORATION_BLOCK_TYPES,
    TITLE_BLOCK_TYPES,
    VISUAL_BLOCK_TYPES,
)

BOX = [0.1, 0.1, 0.9, 0.2]


def document(blocks):
    return {
        "schema": "docvortex.middle",
        "schema_version": "2.0",
        "metadata": {"file_suffix": "pdf", "producer": {"version": "4.1.3"}},
        "extensions": {"mineru": {"tier": "standard", "parse_mode": "ocr"}},
        "pages": [{"page_idx": 0, "blocks": blocks}],
    }


def text_node(value):
    return {"type": "text", "content": value}


def block(kind, content, index=0, **extra):
    return {"index": index, "type": kind, "bbox": BOX, "content": content, **extra}


# docvortex.schema.PAGE_BLOCK_TYPES 的 16 种，各用一个最小的合法形态。
SAMPLES = {
    "text": [text_node("正文")],
    "ref_text": [text_node("参考文献")],
    "page_footnote": [text_node("页面脚注")],
    "header": [text_node("页眉")],
    "footer": [text_node("页脚")],
    "page_number": [text_node("9")],
    "aside_text": [text_node("页边")],
    "doc_title": [text_node("文档标题")],
    "paragraph_title": [text_node("段落标题")],
    "list": [text_node("条目")],
    "index": [text_node("目录项")],
    "equation": "x^{2}",
    "table": [{"type": "table_body", "content": "<table><tr><td>1</td></tr></table>"}],
    "image": [{"type": "image_body", "content": "", "image_path": "images/a.png"}],
    "chart": [{"type": "chart_body", "content": "", "image_path": "images/b.png"}],
    "code": [{"type": "code_body", "content": "print(1)"}],
}


def test_every_page_level_type_has_a_sample():
    assert set(SAMPLES) == set(_KNOWN_BLOCK_TYPES)


@pytest.mark.parametrize("kind", sorted(SAMPLES))
def test_block_type_is_exactly_the_provider_type(kind):
    result = normalize_task_middle(document([block(kind, SAMPLES[kind])]))
    assert result.pages[0].blocks[0].type == kind
    assert result.engine["provider_block_types"] == {kind: 1}
    assert not any("unrecognized" in warning for warning in result.warnings)


def test_semantic_groups_use_provider_names_and_do_not_overlap():
    assert VISUAL_BLOCK_TYPES <= _KNOWN_BLOCK_TYPES
    assert PAGE_DECORATION_BLOCK_TYPES <= _KNOWN_BLOCK_TYPES
    assert TITLE_BLOCK_TYPES <= _KNOWN_BLOCK_TYPES
    assert not (VISUAL_BLOCK_TYPES & PAGE_DECORATION_BLOCK_TYPES)
    assert FOOTER_BLOCK_TYPES == {"footer", "page_number", "aside_text"}


def test_code_block_with_caption_and_footnote_is_supported_without_fallback():
    result = normalize_task_middle(document([block("code", [
        {"type": "code_caption", "content": [text_node("清单 1")]},
        {"type": "code_body", "content": "for i in range(3):\n    print(i)"},
        {"type": "code_footnote", "content": [text_node("示例")]},
    ], sub_type="code", guess_lang="python")]))
    code = result.pages[0].blocks[0]
    assert code.type == "code"
    assert code.text == "清单 1\nfor i in range(3):\n    print(i)\n示例"  # 缩进与换行原样保留
    assert not any("unrecognized" in warning for warning in result.warnings)
    assert result.engine["coverage"]["page_states"] == {"1": "parsed"}


def test_algorithm_body_keeps_inline_text_and_formula_order():
    result = normalize_task_middle(document([block("code", [
        {"type": "algorithm_body", "content": [
            text_node("for each x, set "), {"type": "equation_inline", "content": "y=x^{2}"},
        ]},
    ], sub_type="algorithm")]))
    assert result.pages[0].blocks[0].text == "for each x, set $y=x^{2}$"
    assert not any("unrecognized" in warning for warning in result.warnings)


def test_inline_code_span_is_kept_verbatim():
    result = normalize_task_middle(document([block("text", [text_node(
        [text_node("调用 "), {"type": "code_inline", "content": "get_value()"}, text_node(" 返回值")])])]))
    assert result.pages[0].blocks[0].text == "调用 get_value() 返回值"
    assert not any("unrecognized" in warning for warning in result.warnings)


def test_unrecognized_block_type_is_kept_named_and_blocks_the_parsed_state():
    result = normalize_task_middle(document([
        block("brand_new_type", [text_node("来自新类型的文字")]),
        block("text", [text_node("正常正文")], index=1),
    ]))
    kept = result.pages[0].blocks[0]
    assert kept.type == "brand_new_type" and kept.text == "来自新类型的文字"
    assert result.engine["provider_block_types"] == {"brand_new_type": 1, "text": 1}
    assert any("block type 'brand_new_type'" in warning for warning in result.warnings)
    # 有正文也不行：不能让走了兜底的页面为"字段不存在"作证。
    assert result.engine["coverage"]["page_states"] == {"1": "unknown"}
    assert result.engine["coverage"]["status"] == "incomplete"


def test_unrecognized_block_with_image_only_is_flagged_and_keeps_the_asset():
    result = normalize_task_middle(document([
        block("seal_stamp", [{"type": "seal_body", "content": "", "image_path": "images/seal.png"}]),
    ]))
    assert result.pages[0].blocks[0].image_path == "images/seal.png"
    assert result.engine["artifact_image_refs"] == {"p1-b1": ["images/seal.png"]}
    assert result.engine["coverage"]["page_states"] == {"1": "unknown"}


@pytest.mark.parametrize("path", ["../escape.png", "/abs/escape.png", "images/../../x.png", "C:\\x.png"])
def test_unsafe_asset_reference_still_fails_inside_an_unrecognized_block(path):
    with pytest.raises(MinerUTaskOutputError, match="Unsafe"):
        normalize_task_middle(document([block("brand_new_type", [
            {"type": "brand_new_body", "content": "x", "image_path": path},
        ])]))


@pytest.mark.parametrize("box", [None, [0, 0, 1], [0.5, 0.5, 0.1, 0.1], [0, 0, 2, 1]])
def test_bad_geometry_still_fails_for_an_unrecognized_block(box):
    bad = block("brand_new_type", [text_node("x")])
    bad["bbox"] = box
    with pytest.raises(MinerUTaskOutputError, match="bbox"):
        normalize_task_middle(document([bad]))


def test_unrecognized_block_with_non_array_content_is_structural_corruption():
    with pytest.raises(MinerUTaskOutputError, match="array"):
        normalize_task_middle(document([block("brand_new_type", "just a string")]))


@pytest.mark.parametrize("kind", [None, "", 5])
def test_block_without_a_usable_type_is_structural_corruption(kind):
    with pytest.raises(MinerUTaskOutputError, match="no type"):
        normalize_task_middle(document([block(kind, [text_node("x")])]))


def test_downstream_treats_unknown_types_as_body_and_footer_types_as_decoration():
    from services.extract_service import render_document_source_with_blocks

    result = normalize_task_middle(document([
        block("brand_new_type", [text_node("新类型文字")], index=0),
        block("page_number", [text_node("第 3 页")], index=1),
        block("aside_text", [text_node("页边备注")], index=2),
    ]))
    source, visible = render_document_source_with_blocks([page.to_dict() for page in result.pages])
    assert "[p1-b1] 新类型文字" in source  # 未知类型默认当正文
    assert "[p1-b2|页脚] 第 3 页" in source and "[p1-b3|页脚] 页边备注" in source
    assert visible["p1-b2"]["type"] == "page_number"
