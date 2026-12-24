"""Document Ingestion（ADR-0012）单元测试 — 全部通过 ingest_document_files 这一个接口。

字节 fixture：真实可解析的最小 PNG/JPEG（Pillow 生成）、真实单页 PDF
（Pillow 由图片导出）、最小 docx（zip + [Content_Types].xml + word/）。
"""

import io
import zipfile
from unittest.mock import AsyncMock

import pytest
from PIL import Image
from pypdf import PdfReader
from starlette.datastructures import UploadFile

from api.exceptions import (
    EmptyFileError,
    FileContentMismatchError,
    FileSizeError,
    FileTypeError,
    ProcessingError,
    UnmergeableFileError,
)
from config.settings import settings
from services import document_ingestion as ingestion
from services.document_ingestion import ingest_document_files
from test_document_formats import _doc_bytes

USER_ID = "11111111-1111-4111-8111-111111111111"
TENANT_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"


def _png_bytes(width: int = 60, height: int = 60, color=(255, 0, 0)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buffer, format="PNG")
    return buffer.getvalue()


def _jpeg_bytes(width: int = 80, height: int = 40, color=(0, 0, 255)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buffer, format="JPEG", quality=90)
    return buffer.getvalue()


def _pdf_bytes(page_size=(60, 60), color=(0, 255, 0)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", page_size, color).save(buffer, format="PDF", resolution=72.0)
    return buffer.getvalue()


def _docx_bytes() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", "<document/>")
    return buffer.getvalue()


def _upload(data: bytes, name: str) -> UploadFile:
    return UploadFile(file=io.BytesIO(data), filename=name, headers={})


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "UPLOAD_FOLDER", str(tmp_path))
    captured = []
    mock = AsyncMock(side_effect=lambda row: captured.append(row))
    monkeypatch.setattr(ingestion.supabase_service, "create_document", mock)
    return captured, mock, tmp_path


def test_registry_extensions_sorted_and_word_enabled():
    extensions = ingestion.allowed_extensions()
    assert extensions == sorted(extensions)
    assert ".pdf" in extensions and ".png" in extensions
    assert ".docx" in extensions and ".doc" in extensions


@pytest.mark.parametrize(
    "data,name,expected_format",
    [
        (b"%PDF-1.7 fake", "a.pdf", "pdf"),
        (_png_bytes(), "a.png", "png"),
        (_jpeg_bytes(), "a.jpg", "jpeg"),
        (_docx_bytes(), "a.docx", "docx"),
        (_doc_bytes(), "legacy.doc", "doc"),
    ],
)
def test_sniff_matches_expected_rule(data, name, expected_format):
    rule = ingestion.sniff_physical_format(data)
    assert rule is not None and rule.format == expected_format


@pytest.mark.asyncio
async def test_single_pdf_passes_and_persists(store):
    captured, _mock, tmp_path = store
    data = _pdf_bytes()

    result = await ingest_document_files(
        [_upload(data, "report.pdf")], user_id=USER_ID, tenant_id=TENANT_ID
    )

    assert result["assembled"] is False
    assert result["source_file_count"] == 1
    assert result["file_extension"] == ".pdf"
    assert result["original_file_name"] == "report.pdf"

    row = captured[0]
    assert row["tenant_id"] == TENANT_ID and row["user_id"] == USER_ID
    assert row["status"] == "uploaded"
    assert row["mime_type"] == "application/pdf" == row["file_type"]
    assert row["file_extension"] == ".pdf"
    assert row["file_size"] == len(data)
    stored = tmp_path / row["file_name"]
    assert stored.exists() and stored.read_bytes() == data


@pytest.mark.asyncio
async def test_extension_case_normalized(store):
    captured, _mock, _tmp = store
    result = await ingest_document_files(
        [_upload(_png_bytes(), "PHOTO.PNG")], user_id=USER_ID, tenant_id=TENANT_ID
    )
    assert result["file_extension"] == ".png"
    assert captured[0]["file_name"].endswith(".png")


@pytest.mark.asyncio
async def test_text_renamed_pdf_rejected_with_declared_and_detected(store):
    captured, _mock, tmp_path = store
    with pytest.raises(FileContentMismatchError) as exc:
        await ingest_document_files(
            [_upload(b"hello world, definitely not a pdf", "contract.pdf")],
            user_id=USER_ID,
            tenant_id=TENANT_ID,
        )
    assert exc.value.code == "INVALID_FILE_CONTENT"
    assert ".pdf" in exc.value.detail and ".txt (txt)" in exc.value.detail
    assert not captured and not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_zero_byte_file_rejected(store):
    with pytest.raises(EmptyFileError):
        await ingest_document_files(
            [_upload(b"", "empty.pdf")], user_id=USER_ID, tenant_id=TENANT_ID
        )


@pytest.mark.asyncio
async def test_unknown_extension_rejected(store):
    with pytest.raises(FileTypeError):
        await ingest_document_files(
            [_upload(b"%PDF-1.4 whatever", "movie.mp4")],
            user_id=USER_ID,
            tenant_id=TENANT_ID,
        )


@pytest.mark.asyncio
async def test_missing_filename_rejected(store):
    with pytest.raises(FileTypeError):
        await ingest_document_files(
            [_upload(_pdf_bytes(), "")], user_id=USER_ID, tenant_id=TENANT_ID
        )


@pytest.mark.asyncio
async def test_per_file_size_cap(store, monkeypatch):
    monkeypatch.setattr(settings, "MAX_FILE_SIZE", 100)
    with pytest.raises(FileSizeError):
        await ingest_document_files(
            [_upload(b"%PDF-1.4 " + b"x" * 200, "big.pdf")],
            user_id=USER_ID,
            tenant_id=TENANT_ID,
        )


@pytest.mark.asyncio
async def test_images_and_pdf_assemble_in_submission_order(store):
    captured, _mock, tmp_path = store
    files = [
        _upload(_png_bytes(60, 120), "page1.png"),
        _upload(_pdf_bytes((120, 60)), "part2.pdf"),
        _upload(_jpeg_bytes(90, 90), "page3.jpg"),
    ]

    result = await ingest_document_files(files, user_id=USER_ID, tenant_id=TENANT_ID)

    assert result["assembled"] is True
    assert result["source_file_count"] == 3
    assert result["file_extension"] == ".pdf"
    assert "page1.png" in result["original_file_name"]
    assert "+" in result["original_file_name"]

    row = captured[0]
    merged = PdfReader(tmp_path / row["file_name"])
    assert len(merged.pages) == 3
    boxes = [(round(float(p.mediabox.width)), round(float(p.mediabox.height))) for p in merged.pages]
    assert boxes[0][0] < boxes[0][1]
    assert boxes[1][0] > boxes[1][1]
    assert boxes[2][0] == boxes[2][1]


@pytest.mark.asyncio
async def test_office_file_cannot_join_multifile_submission(store):
    with pytest.raises(UnmergeableFileError) as exc:
        await ingest_document_files(
            [_upload(_docx_bytes(), "spec.docx"), _upload(_png_bytes(), "shot.png")],
            user_id=USER_ID,
            tenant_id=TENANT_ID,
        )
    assert exc.value.code == "UNSUPPORTED_MERGE"
    assert "spec.docx" in exc.value.detail


@pytest.mark.asyncio
async def test_office_file_alone_is_accepted(store):
    data = _docx_bytes()
    result = await ingest_document_files(
        [_upload(data, "spec.docx")], user_id=USER_ID, tenant_id=TENANT_ID
    )
    assert result["assembled"] is False
    assert result["file_extension"] == ".docx"
    assert captured_row_extension(store) == ".docx"


def captured_row_extension(store):
    captured = store[0]
    return captured[0]["file_extension"]


@pytest.mark.asyncio
async def test_merged_total_cap(store, monkeypatch):
    monkeypatch.setattr(settings, "MAX_MERGED_FILE_SIZE", 150)
    with pytest.raises(FileSizeError) as exc:
        await ingest_document_files(
            [_upload(b"%PDF-1.4 " + b"a" * 100, "a.pdf"),
             _upload(b"%PDF-1.5 " + b"b" * 100, "b.pdf")],
            user_id=USER_ID,
            tenant_id=TENANT_ID,
        )
    assert "合并后" in exc.value.detail


@pytest.mark.asyncio
async def test_bad_file_named_in_mixed_batch_rejects_whole_batch(store):
    captured, _mock, tmp_path = store
    with pytest.raises(FileContentMismatchError) as exc:
        await ingest_document_files(
            [_upload(_png_bytes(), "good.png"),
             _upload(b"plain text", "evil.pdf"),
             _upload(_jpeg_bytes(), "also-good.jpg")],
            user_id=USER_ID,
            tenant_id=TENANT_ID,
        )
    assert "evil.pdf" in exc.value.detail
    assert not captured and not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_empty_submission_rejected():
    with pytest.raises(Exception):
        await ingest_document_files([], user_id=USER_ID, tenant_id=TENANT_ID)


@pytest.mark.asyncio
async def test_db_failure_rolls_back_file(store, monkeypatch):
    captured, _mock, tmp_path = store
    monkeypatch.setattr(
        ingestion.supabase_service,
        "create_document",
        AsyncMock(side_effect=RuntimeError("db down")),
    )
    with pytest.raises(ProcessingError):
        await ingest_document_files(
            [_upload(_pdf_bytes(), "report.pdf")], user_id=USER_ID, tenant_id=TENANT_ID
        )
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_separate_ingestion_keeps_each_file_its_own_document_in_order(store):
    captured, _mock, tmp_path = store
    pdf, docx = _pdf_bytes(), _docx_bytes()

    results = await ingestion.ingest_documents_separately(
        [_upload(pdf, "b.pdf"), _upload(docx, "a.docx")], user_id=USER_ID, tenant_id=TENANT_ID
    )

    assert [r["original_file_name"] for r in results] == ["b.pdf", "a.docx"]
    assert [r["file_extension"] for r in results] == [".pdf", ".docx"]
    assert all(r["assembled"] is False and r["source_file_count"] == 1 for r in results)
    assert len({r["document_id"] for r in results}) == 2
    assert [row["id"] for row in captured] == [r["document_id"] for r in results]
    assert (tmp_path / captured[0]["file_name"]).read_bytes() == pdf
    assert (tmp_path / captured[1]["file_name"]).read_bytes() == docx


@pytest.mark.asyncio
async def test_separate_ingestion_rejects_whole_batch_before_persisting(store):
    captured, _mock, tmp_path = store

    with pytest.raises(EmptyFileError):
        await ingestion.ingest_documents_separately(
            [_upload(_pdf_bytes(), "ok.pdf"), _upload(b"", "empty.pdf")],
            user_id=USER_ID, tenant_id=TENANT_ID,
        )

    assert captured == []
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_separate_ingestion_rolls_back_stored_documents_when_a_later_save_fails(
    store, monkeypatch
):
    _captured, _mock, tmp_path = store
    created = []

    async def create(row):
        if created:
            raise RuntimeError("db down")
        created.append(row["id"])

    deleted = AsyncMock()
    monkeypatch.setattr(ingestion.supabase_service, "create_document", create)
    monkeypatch.setattr(ingestion.supabase_service, "delete_document", deleted)

    with pytest.raises(ProcessingError):
        await ingestion.ingest_documents_separately(
            [_upload(_pdf_bytes(), "a.pdf"), _upload(_png_bytes(), "b.png")],
            user_id=USER_ID, tenant_id=TENANT_ID,
        )

    deleted.assert_awaited_once_with(created[0])
    assert list(tmp_path.iterdir()) == []
