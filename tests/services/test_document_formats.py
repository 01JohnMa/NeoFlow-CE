"""白名单扩充后的格式嗅探、错配校验与 CFB/OOXML 区分（ADR-0012 的 Physical Format）。

OLE 样本在测试里现场生成最小 MS-CFB（一个 FAT 扇区 + 一个目录扇区），
不提交二进制 fixture；OOXML 样本按成员名生成。
"""

import io
import os
import zipfile
from unittest.mock import AsyncMock

import pytest
from PIL import Image
from pypdf import PdfReader
from starlette.datastructures import UploadFile

from api.exceptions import FileContentMismatchError, UnmergeableFileError
from config.settings import settings
from services import document_ingestion as ingestion
from services.document_ingestion import ingest_document_files

USER_ID = "11111111-1111-4111-8111-111111111111"
TENANT_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"

SECTOR = 512
FREESECT = 0xFFFFFFFF
ENDOFCHAIN = 0xFFFFFFFE
FATSECT = 0xFFFFFFFD


def _directory_entry(name, *, kind=2, left=FREESECT, right=FREESECT, child=FREESECT):
    """一条 MS-CFB 目录项：名字 UTF-16LE、名字字节长度、类型、左右兄弟、子节点。"""
    raw = bytearray(128)
    encoded = name.encode("utf-16-le") + b"\x00\x00"
    raw[0:len(encoded)] = encoded
    raw[0x40:0x42] = len(encoded).to_bytes(2, "little")
    raw[0x42] = kind
    raw[0x44:0x48] = left.to_bytes(4, "little")
    raw[0x48:0x4C] = right.to_bytes(4, "little")
    raw[0x4C:0x50] = child.to_bytes(4, "little")
    return bytes(raw)


def cfb_bytes(entries):
    """最小 CFB：头部 + 一个 FAT 扇区 + 一个目录扇区，entries[0] 应为 Root Entry。"""
    header = bytearray(512)
    header[0:8] = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
    header[0x1E:0x20] = (9).to_bytes(2, "little")  # 扇区大小 2**9 = 512
    header[0x2C:0x30] = (1).to_bytes(4, "little")  # FAT 扇区数
    header[0x30:0x34] = (1).to_bytes(4, "little")  # 首个目录扇区
    header[0x3C:0x40] = ENDOFCHAIN.to_bytes(4, "little")  # mini FAT
    header[0x40:0x44] = ENDOFCHAIN.to_bytes(4, "little")  # mini 流
    header[0x44:0x48] = ENDOFCHAIN.to_bytes(4, "little")  # DIFAT 链
    header[0x48:0x4C] = (0).to_bytes(4, "little")  # DIFAT 链数量
    for index in range(109):
        header[0x4C + 4 * index:0x50 + 4 * index] = FREESECT.to_bytes(4, "little")
    header[0x4C:0x50] = (0).to_bytes(4, "little")  # DIFAT[0] = FAT 扇区 0
    fat = bytearray(SECTOR)
    fat[0:4] = FATSECT.to_bytes(4, "little")
    fat[4:8] = ENDOFCHAIN.to_bytes(4, "little")  # 目录扇区 1 无后继
    for index in range(2, SECTOR // 4):
        fat[4 * index:4 * index + 4] = FREESECT.to_bytes(4, "little")
    directory = b"".join(entries)
    directory += b"\x00" * (SECTOR - len(directory))
    return bytes(header) + bytes(fat) + directory


def _ooxml_bytes(prefix):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr(prefix + "document.xml", "<document/>")
    return buf.getvalue()


def _webp_bytes():
    buf = io.BytesIO()
    Image.new("RGB", (40, 40), (0, 128, 0)).save(buf, format="WEBP")
    return buf.getvalue()


def _pdf_bytes():
    buf = io.BytesIO()
    Image.new("RGB", (60, 60), (0, 255, 0)).save(buf, format="PDF", resolution=72.0)
    return buf.getvalue()


def _upload(data, name):
    return UploadFile(file=io.BytesIO(data), filename=name, headers={})


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "UPLOAD_FOLDER", str(tmp_path))
    captured = []
    mock = AsyncMock(side_effect=lambda row: captured.append(row))
    monkeypatch.setattr(ingestion.supabase_service, "create_document", mock)
    return captured, mock, tmp_path


def _doc_bytes():
    root = _directory_entry("Root Entry", kind=5, child=1)
    word = _directory_entry("WordDocument")
    return cfb_bytes([root, word])


def _xls_bytes():
    root = _directory_entry("Root Entry", kind=5, child=1)
    workbook = _directory_entry("Workbook")
    return cfb_bytes([root, workbook])


def _ppt_bytes():
    root = _directory_entry("Root Entry", kind=5, child=1)
    presentation = _directory_entry("PowerPoint Document")
    return cfb_bytes([root, presentation])


# ---------------------------------------------------------------- 嗅探

@pytest.mark.parametrize("data,expected", [
    (_ooxml_bytes("word/"), "docx"),
    (_ooxml_bytes("xl/"), "xlsx"),
    (_ooxml_bytes("ppt/"), "pptx"),
    (_doc_bytes(), "doc"),
    (_xls_bytes(), "xls"),
    (_ppt_bytes(), "ppt"),
    (b"{\\rtf1\\ansi synthetic}", "rtf"),
    (_webp_bytes(), "webp"),
    ("a,b\n1,2\n".encode(), "txt"),
    ("名称,金额\n".encode("gbk"), "txt"),
])
def test_new_formats_sniff_to_their_rule(data, expected):
    rule = ingestion.sniff_physical_format(data)
    assert rule is not None and rule.format == expected


def test_text_sniff_rejects_nul_bytes():
    assert ingestion.sniff_physical_format(b"a\x00b") is None


def test_ole_distinguishes_streams_and_ignores_embedded_objects():
    # root 直接子项：WordDocument、ObjectPool（子存储）；Workbook 藏在 ObjectPool 里。
    root = _directory_entry("Root Entry", kind=5, child=1)
    word = _directory_entry("WordDocument", right=2)
    pool = _directory_entry("ObjectPool", kind=1, child=4, right=FREESECT)
    tail = _directory_entry("SummaryInformation", right=FREESECT)
    embedded = _directory_entry("Workbook")
    data = cfb_bytes([root, word, pool, tail, embedded])
    assert ingestion.sniff_physical_format(data).format == "doc"
    assert not ingestion._sniff_xls(data)
    assert not ingestion._sniff_ppt(data)


def test_ole_left_sibling_subtree_counts_as_root_child():
    # SummaryInformation 的左兄弟子树里挂着 Book：Book 也是根的直接子项。
    root = _directory_entry("Root Entry", kind=5, child=1)
    word = _directory_entry("WordDocument", right=2)
    summary = _directory_entry("SummaryInformation", left=3, right=FREESECT)
    book = _directory_entry("Book")
    data = cfb_bytes([root, word, summary, book])
    assert ingestion._cfb_root_stream_names(data) == {"WordDocument", "SummaryInformation", "Book"}
    assert ingestion.sniff_physical_format(data).format == "doc"
    assert ingestion._sniff_xls(data)


def test_ole_parse_failure_is_not_any_ole_format():
    bogus = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64
    assert ingestion.sniff_physical_format(bogus) is None


def test_ooxml_members_are_mutually_exclusive():
    assert ingestion._sniff_docx(_ooxml_bytes("xl/")) is False
    assert ingestion._sniff_xlsx(_ooxml_bytes("word/")) is False
    ambiguous = io.BytesIO()
    with zipfile.ZipFile(ambiguous, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", "<document/>")
        archive.writestr("xl/workbook.xml", "<workbook/>")
    assert ingestion._ooxml_member(ambiguous.getvalue()) is None


def test_rtf_sniff_tolerates_leading_whitespace():
    assert ingestion.sniff_physical_format(b"  \n{\\rtf1 }").format == "rtf"


# ---------------------------------------------------------------- 校验与错配

@pytest.mark.asyncio
@pytest.mark.parametrize("data,name", [
    (_ooxml_bytes("xl/"), "book.xlsx"),
    (_xls_bytes(), "book.xls"),
    ("a,b\n1,2\n".encode(), "book.csv"),
    ("a\tb\n1\t2\n".encode(), "book.tsv"),
    (_ooxml_bytes("ppt/"), "deck.pptx"),
    (_ppt_bytes(), "deck.ppt"),
    (b"{\\rtf1\\ansi }", "note.rtf"),
    (_webp_bytes(), "shot.webp"),
    ("plain text".encode(), "note.txt"),
])
async def test_extension_and_content_match_passes_validation(store, data, name):
    captured, _mock, tmp_path = store
    result = await ingest_document_files(
        [_upload(data, name)], user_id=USER_ID, tenant_id=TENANT_ID
    )
    assert result["file_extension"] == ingestion._EXTENSION_INDEX[
        os.path.splitext(name)[1].lower()
    ].extensions[0]
    assert captured[0]["file_name"].endswith(result["file_extension"])
    assert (tmp_path / captured[0]["file_name"]).read_bytes() == data


@pytest.mark.asyncio
async def test_xls_content_renamed_to_doc_is_mismatch(store):
    with pytest.raises(FileContentMismatchError) as exc:
        await ingest_document_files(
            [_upload(_xls_bytes(), "legacy.doc")], user_id=USER_ID, tenant_id=TENANT_ID
        )
    assert ".xls (xls)" in exc.value.detail


@pytest.mark.asyncio
async def test_xlsx_content_renamed_to_docx_is_mismatch(store):
    with pytest.raises(FileContentMismatchError) as exc:
        await ingest_document_files(
            [_upload(_ooxml_bytes("xl/"), "book.docx")], user_id=USER_ID, tenant_id=TENANT_ID
        )
    assert ".xlsx (xlsx)" in exc.value.detail


@pytest.mark.asyncio
async def test_ppt_content_renamed_to_doc_is_mismatch(store):
    with pytest.raises(FileContentMismatchError) as exc:
        await ingest_document_files(
            [_upload(_ppt_bytes(), "deck.doc")], user_id=USER_ID, tenant_id=TENANT_ID
        )
    assert ".ppt (ppt)" in exc.value.detail


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["list.txt", "list.csv", "list.tsv"])
async def test_text_family_accepts_declared_extension_and_keeps_it(store, name):
    captured, _mock, _tmp = store
    result = await ingest_document_files(
        [_upload("张三\t李四\n王五\t赵六\n".encode("gbk"), name)],
        user_id=USER_ID, tenant_id=TENANT_ID,
    )
    declared = os.path.splitext(name)[1].lower()
    assert result["file_extension"] == declared
    assert captured[0]["file_name"].endswith(declared)


@pytest.mark.asyncio
async def test_binary_content_named_as_text_extension_is_mismatch(store):
    with pytest.raises(FileContentMismatchError) as exc:
        await ingest_document_files(
            [_upload(_doc_bytes(), "legacy.txt")], user_id=USER_ID, tenant_id=TENANT_ID
        )
    assert ".doc (doc)" in exc.value.detail


@pytest.mark.asyncio
async def test_binary_rule_mismatch_still_requires_exact_rule(store):
    # 二进制格式不享受文本类放宽：png 内容声明 .webp 仍拒绝。
    png = io.BytesIO()
    Image.new("RGB", (20, 20), (1, 2, 3)).save(png, format="PNG")
    with pytest.raises(FileContentMismatchError) as exc:
        await ingest_document_files(
            [_upload(png.getvalue(), "shot.webp")], user_id=USER_ID, tenant_id=TENANT_ID
        )
    assert ".png (png)" in exc.value.detail


@pytest.mark.asyncio
async def test_webp_merges_with_pdf_like_other_images(store):
    captured, _mock, tmp_path = store
    result = await ingest_document_files(
        [_upload(_pdf_bytes(), "a.pdf"), _upload(_webp_bytes(), "b.webp")],
        user_id=USER_ID, tenant_id=TENANT_ID,
    )
    assert result["assembled"] is True
    assert result["file_extension"] == ".pdf"
    merged = PdfReader(tmp_path / captured[0]["file_name"])
    assert len(merged.pages) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("data,name", [
    (_ooxml_bytes("xl/"), "book.xlsx"),
    (_xls_bytes(), "book.xls"),
    ("a,b\n".encode(), "book.csv"),
    ("a\tb\n".encode(), "book.tsv"),
    (_ooxml_bytes("ppt/"), "deck.pptx"),
    (_ppt_bytes(), "deck.ppt"),
    (b"{\\rtf1 }", "note.rtf"),
    ("plain text".encode(), "note.txt"),
])
async def test_new_office_and_text_formats_cannot_join_multifile_submission(store, data, name):
    with pytest.raises(UnmergeableFileError) as exc:
        await ingest_document_files(
            [_upload(data, name), _upload(_pdf_bytes(), "extra.pdf")],
            user_id=USER_ID, tenant_id=TENANT_ID,
        )
    assert name in exc.value.detail


@pytest.mark.parametrize("filename,expected", [
    ("list.csv", "csv"), ("list.tsv", "tsv"), ("list.txt", "txt"), ("noext", "txt"),
])
def test_text_content_resolves_by_extension_within_text_family(filename, expected):
    assert ingestion.resolve_physical_format(filename, "a,b\n1,2\n".encode()).format == expected


def test_binary_content_ignores_a_text_extension():
    assert ingestion.resolve_physical_format("fake.csv", _doc_bytes()).format == "doc"
