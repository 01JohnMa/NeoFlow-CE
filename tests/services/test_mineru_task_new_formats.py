"""新增格式在 MinerU 任务路径上按原生文档处理、强制 Flash（沿用既有 mock 写法）。"""

import pytest

from services.mineru_task_adapter import MinerUTaskApiError
from test_document_formats import _doc_bytes, _ooxml_bytes, _ppt_bytes, _xls_bytes, _webp_bytes
from test_mineru_task_effective_tier import NativeScenario, parse_content

PDF = b"%PDF-1.7 synthetic"


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix,content,filename,sniffed", [
    ("xlsx", _ooxml_bytes("xl/"), "source.xlsx", "xlsx"),
    ("xls", _xls_bytes(), "source.xls", "xls"),
    ("pptx", _ooxml_bytes("ppt/"), "source.pptx", "pptx"),
    ("ppt", _ppt_bytes(), "source.ppt", "ppt"),
    ("rtf", b"{\\rtf1\\ansi synthetic}", "source.rtf", "rtf"),
    ("csv", "a,b\n1,2\n".encode(), "source.csv", "csv"),
    # 文本族内容互不区分，tsv 嗅探命中注册表第一个文本规则（csv），处理路径一致。
    ("tsv", "a\tb\n1\t2\n".encode(), "source.tsv", "tsv"),
])
async def test_new_native_formats_force_flash(tmp_path, suffix, content, filename, sniffed):
    scenario = NativeScenario(suffix=suffix)
    result = await parse_content(tmp_path, scenario, content, filename=filename)
    assert scenario.request_body["tier"] == "standard"
    assert result.engine["requested_tier"] == "standard"
    assert result.engine["effective_tier"] == result.engine["tier"] == "flash"
    assert result.engine["provider_file_suffix"] == suffix
    assert result.engine["source_physical_format"] == sniffed


@pytest.mark.asyncio
async def test_tsv_content_accepts_text_family_provider_suffix(tmp_path):
    # 文本族内容互相不可区分：provider 回报文本族任一后缀都算一致。
    scenario = NativeScenario(suffix="tsv")
    result = await parse_content(tmp_path, scenario, "a\tb\n".encode(), filename="source.tsv")
    assert result.engine["effective_tier"] == "flash"
    assert result.engine["provider_file_suffix"] == "tsv"


@pytest.mark.asyncio
async def test_text_content_rejects_provider_suffix_outside_the_family(tmp_path):
    scenario = NativeScenario(suffix="docx")
    with pytest.raises(MinerUTaskApiError, match="format"):
        await parse_content(tmp_path, scenario, "a,b\n".encode(), filename="source.csv")


@pytest.mark.asyncio
async def test_new_native_format_rejects_provider_pdf_suffix(tmp_path):
    scenario = NativeScenario(suffix="pdf")
    with pytest.raises(MinerUTaskApiError, match="format"):
        await parse_content(tmp_path, scenario, _ooxml_bytes("xl/"), filename="source.xlsx")


@pytest.mark.asyncio
async def test_webp_stays_an_image_not_a_native_document(tmp_path):
    scenario = NativeScenario(suffix="webp", artifact_tier="standard", task_tier="standard", mode="ocr")
    result = await parse_content(tmp_path, scenario, _webp_bytes(), filename="source.webp", method="ocr")
    assert result.engine["requested_tier"] == result.engine["effective_tier"] == "standard"
    assert result.engine["source_physical_format"] == "webp"


@pytest.mark.asyncio
async def test_pdf_content_named_like_new_office_still_parses_as_pdf(tmp_path):
    # 声明扩展名不改变物理格式判定：pdf 内容不享受原生文档降级。
    scenario = NativeScenario(suffix="pdf", artifact_tier="standard", task_tier="standard", mode="ocr")
    result = await parse_content(tmp_path, scenario, PDF, filename="pretend.xlsx", method="ocr")
    assert result.engine["source_physical_format"] == "pdf"
    assert result.engine["requested_tier"] == result.engine["effective_tier"] == "standard"


@pytest.mark.asyncio
async def test_doc_and_xls_and_ppt_content_never_confuse_each_other(tmp_path):
    doc = await parse_content(tmp_path, NativeScenario(suffix="doc"), _doc_bytes(), filename="source.doc")
    assert doc.engine["source_physical_format"] == "doc"
    xls = await parse_content(tmp_path, NativeScenario(suffix="xls"), _xls_bytes(), filename="source.xls")
    assert xls.engine["source_physical_format"] == "xls"
    ppt = await parse_content(tmp_path, NativeScenario(suffix="ppt"), _ppt_bytes(), filename="source.ppt")
    assert ppt.engine["source_physical_format"] == "ppt"
