"""txt 直读解析：解码、按行切块、分页与抽取流水线的可用性。"""

import pytest

from services.extract_context import build_task_context
from services.parser_adapter import ParserAdapter, parse_with_retry
from services.text_parse import (
    TextParseAdapter,
    decode_text,
    is_text_file,
    parse_text_bytes,
)


def test_utf8_and_bom_and_gb18030_decoding():
    assert decode_text(b"hello") == "hello"
    assert decode_text(b"\xef\xbb\xbfhello") == "hello"
    assert decode_text("名称\t金额\n".encode("gbk")) == "名称\t金额\n"


def test_nonempty_lines_become_text_blocks_with_ids_and_order():
    result = parse_text_bytes("第一行\n\n第二行\n".encode())
    assert len(result.pages) == 1
    page = result.pages[0]
    assert page.page_no == 1
    assert [block.id for block in page.blocks] == ["p1-b1", "p1-b2"]
    assert [block.reading_order for block in page.blocks] == [1, 2]
    assert [block.text for block in page.blocks] == ["第一行", "第二行"]
    assert all(block.type == "text" for block in page.blocks)
    assert all(block.source == "native-text" and block.confidence == 1.0 for block in page.blocks)
    assert result.markdown == "第一行\n\n第二行"


def test_pages_hold_at_most_100_lines_and_ids_restart_per_page():
    lines = [f"line {index}" for index in range(250)]
    result = parse_text_bytes("\n".join(lines).encode())
    assert [page.page_no for page in result.pages] == [1, 2, 3]
    assert [len(page.blocks) for page in result.pages] == [100, 100, 50]
    assert result.pages[0].blocks[0].id == "p1-b1"
    assert result.pages[0].blocks[-1].id == "p1-b100"
    assert result.pages[1].blocks[0].id == "p2-b1"
    assert result.pages[2].blocks[-1].id == "p3-b50"
    assert result.pages[2].blocks[-1].text == "line 249"


def test_blank_only_file_has_no_pages():
    result = parse_text_bytes(b"\n\n  \n")
    assert result.pages == []
    assert result.engine["coverage"]["status"] == "incomplete"


def test_blank_lines_do_not_count_toward_a_page():
    data = ("\n".join(["line"] * 60 + [""] * 80 + ["line"] * 60)).encode()
    result = parse_text_bytes(data)
    assert [len(page.blocks) for page in result.pages] == [100, 20]


def test_coverage_lists_pages_and_states():
    result = parse_text_bytes("a\nb\n".encode())
    coverage = result.engine["coverage"]
    assert coverage["reported_pages"] == [1]
    assert coverage["page_states"] == {"1": "parsed"}
    assert coverage["status"] == "complete"


def test_is_text_file_requires_txt_extension_and_text_family(tmp_path):
    plain = tmp_path / "note.txt"
    plain.write_bytes("hello".encode())
    assert is_text_file(str(plain)) is True
    csv = tmp_path / "note.csv"
    csv.write_bytes("hello".encode())
    assert is_text_file(str(csv)) is False
    binary = tmp_path / "fake.txt"
    binary.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    assert is_text_file(str(binary)) is False
    missing = tmp_path / "absent.txt"
    assert is_text_file(str(missing)) is False


@pytest.mark.asyncio
async def test_parse_with_retry_dispatches_txt_to_direct_read(tmp_path):
    path = tmp_path / "note.txt"
    path.write_bytes("甲\n乙\n".encode())

    class Exploding(ParserAdapter):
        name = "exploding"

        async def parse(self, file_path, params=None):
            raise AssertionError("txt 不得经过任何解析后端")

    result = await parse_with_retry(
        Exploding(), str(path), {"backend": "mineru-task-api"}
    )
    assert result.engine["backend"] == "text-parse"
    assert [block.text for page in result.pages for block in page.blocks] == ["甲", "乙"]


@pytest.mark.asyncio
async def test_parse_with_retry_leaves_non_txt_to_the_backend(tmp_path):
    path = tmp_path / "doc.pdf"
    path.write_bytes(b"%PDF-1.7 synthetic")
    calls = []

    class Recording(ParserAdapter):
        name = "recording"

        async def parse(self, file_path, params=None):
            calls.append(file_path)
            from services.parse_result import ParseResult
            return ParseResult(markdown="ok")

    result = await parse_with_retry(Recording(), str(path), {"backend": "mineru-task-api"})
    assert calls == [str(path)]
    assert result.markdown == "ok"


@pytest.mark.asyncio
async def test_text_adapter_reads_file_bytes(tmp_path):
    path = tmp_path / "note.txt"
    path.write_bytes("第一页内容".encode())
    result = await TextParseAdapter().parse(str(path))
    assert result.pages[0].blocks[0].text == "第一页内容"


def _render_page(page_data):
    from services.extract_service import render_page_source
    return render_page_source(page_data)


def _render_document(pages):
    from services.extract_service import render_document_source_with_blocks
    return render_document_source_with_blocks(pages)[0]


def test_txt_parse_result_feeds_extract_context(tmp_path):
    path = tmp_path / "note.txt"
    path.write_bytes(("合同名称：测试\n甲方：张三\n乙方：李四\n" * 90).encode())
    from services.parse_service import annotate_parse_provenance

    result = parse_text_bytes(path.read_bytes())
    annotate_parse_provenance(result, str(path), {"backend": "mineru-task-api"})
    parse_data = result.to_dict()
    schema = {"type": "object", "properties": {"合同名称": {"type": "string"}}}

    view, trace = build_task_context(
        parse_data, schema, budget_tokens=100000,
        render_page=_render_page, estimate_tokens=len, render_document=_render_document,
    )
    assert trace["mode"] == "whole"
    assert trace["selected_pages"] == [1, 2, 3]
    assert trace["source_document_hash"] == parse_data["engine"]["source_document_hash"]
    assert any("合同名称：测试" in block["text"] for page in view["pages"] for block in page["blocks"])
    assert parse_data["engine"]["coverage"]["page_states"] == {"1": "parsed", "2": "parsed", "3": "parsed"}
