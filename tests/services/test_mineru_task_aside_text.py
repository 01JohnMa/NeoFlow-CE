"""Synthetic aside_text shapes observed in a MinerU 4.1.3 scanned insurance policy."""

from services.mineru_task_normalizer import normalize_task_middle


def document(blocks, *, pages=None):
    return {
        "schema": "docvortex.middle",
        "schema_version": "2.0",
        "metadata": {"file_suffix": "pdf", "producer": {"version": "4.1.3"}},
        "extensions": {"mineru": {"tier": "standard", "parse_mode": "ocr"}},
        "pages": pages or [{"page_idx": 0, "blocks": blocks}],
    }


def aside_block(index, text):
    # 实测形态：窄条 bbox（竖排页边旁注）+ 单个 text 内容节点。
    return {"index": index, "type": "aside_text", "bbox": [0.039, 0.242, 0.063, 0.863],
            "content": [{"type": "text", "content": text}]}


def test_aside_text_keeps_provider_type_and_verbatim_text():
    result = normalize_task_middle(document([
        aside_block(0, "尊敬的客户:为保障您的利益，请拨打我们的24小时服务热线95518核实保险单资料。"),
        {"index": 1, "type": "doc_title", "bbox": [0.1, 0.1, 0.9, 0.2],
         "content": [{"type": "text", "content": "财产保险单"}]},
    ]))
    aside, title = result.pages[0].blocks[0], result.pages[0].blocks[1]
    assert aside.type == "aside_text"
    assert aside.text == "尊敬的客户:为保障您的利益，请拨打我们的24小时服务热线95518核实保险单资料。"
    assert aside.source == "ocr"
    assert title.type == "doc_title"
    assert result.engine["normalizer"] == "docvortex-middle-2.0-v12"
    assert result.engine["provider_block_types"]["aside_text"] == 1


def test_aside_text_multiline_content_preserves_newlines():
    result = normalize_task_middle(document([
        aside_block(0, "第一联\n承保联"),
    ]))
    assert result.pages[0].blocks[0].text == "第一联\n承保联"


def test_margin_only_page_stays_unknown_but_body_page_parses():
    margin_only = document([aside_block(0, "第三联")])
    assert normalize_task_middle(margin_only).engine["coverage"]["page_states"] == {"1": "unknown"}

    with_body = document([
        aside_block(0, "第三联"),
        {"index": 1, "type": "text", "bbox": [0.1, 0.1, 0.9, 0.5],
         "content": [{"type": "text", "content": "保险金额合计人民币伍拾万元整"}]},
    ])
    assert normalize_task_middle(with_body).engine["coverage"]["page_states"] == {"1": "parsed"}


def test_repeated_margin_note_dedupes_and_keeps_first_id_addressable():
    from services.extract_service import render_document_source_with_blocks

    page = {"page_idx": 0, "blocks": [
        aside_block(0, "第三联"),
        {"index": 1, "type": "doc_title", "bbox": [0.1, 0.1, 0.9, 0.2],
         "content": [{"type": "text", "content": "财产保险单"}]},
    ]}
    page_two = {"page_idx": 1, "blocks": [
        aside_block(0, "第三联"),
        {"index": 1, "type": "text", "bbox": [0.1, 0.1, 0.9, 0.5],
         "content": [{"type": "text", "content": "特别约定内容"}]},
    ]}
    result = normalize_task_middle(document(None, pages=[page, page_two]))
    source, visible_blocks = render_document_source_with_blocks(
        [p.to_dict() for p in result.pages])
    # 重复旁注全文去重：只保留首次出现的块，正文不受页边内容污染。
    assert source.count("第三联") == 1
    assert "[p1-b1|页脚] 第三联" in source
    assert "p1-b1" in visible_blocks and "p2-b1" not in visible_blocks
    assert "[页 1]\n[p1-b2] 财产保险单" in source
    assert source.index("[p1-b2]") < source.index("## 页眉与页脚")


def test_aside_text_with_unknown_node_kind_keeps_text_and_flags_the_page():
    bad = aside_block(0, "text")
    bad["content"] = [{"type": "aside_text", "content": "nested aside"}]
    result = normalize_task_middle(document([bad]))
    assert result.pages[0].blocks[0].text == "nested aside"
    assert any("content kind 'aside_text'" in warning for warning in result.warnings)
