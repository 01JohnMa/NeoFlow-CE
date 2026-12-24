"""Document Ingestion —— 一次提交，一份 Document（ADR-0012）。

四个上传入口（web 上传、直接 parse、直接 extract、SDK 会话）共用本模块：
逐文件校验（扩展名 ∈ registry、Physical Format 嗅探一致、非空、单文件不超限）
→ 多文件时按提交顺序拼装为一份 PDF（图片转 PDF 页；Office 原生解析、不参与
拼装）→ 落盘 + 建 documents 行。入口层不再各自持有校验或持久化逻辑。
调用方要求分开解析时（ingest_documents_separately），每个文件各成一份 Document。

嗅探结果只判定 Physical Format，绝不写入 Document Kind（GLOSSARY.md：Kind 由
操作员选择）。
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
import uuid
import zipfile
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, List, Sequence, Tuple

import aiofiles
from fastapi import UploadFile
from loguru import logger
from PIL import Image, ImageOps
from pypdf import PdfReader, PdfWriter

from api.exceptions import (
    EmptyFileError,
    FileContentMismatchError,
    FileSizeError,
    FileTypeError,
    ProcessingError,
    UnmergeableFileError,
    ValidationError,
)
from config.settings import settings
from services.supabase_service import supabase_service


def _sniff_pdf(data: bytes) -> bool:
    return b"%PDF-" in data[:1024]


def _sniff_png(data: bytes) -> bool:
    return data.startswith(b"\x89PNG\r\n\x1a\n")


def _sniff_jpeg(data: bytes) -> bool:
    return data.startswith(b"\xff\xd8\xff")


def _sniff_tiff(data: bytes) -> bool:
    return data.startswith(b"II*\x00") or data.startswith(b"MM\x00*")


def _sniff_bmp(data: bytes) -> bool:
    return data.startswith(b"BM")


def _sniff_webp(data: bytes) -> bool:
    return len(data) >= 12 and data.startswith(b"RIFF") and data[8:12] == b"WEBP"


def _ooxml_member(data: bytes) -> str | None:
    """OOXML 包的内容成员前缀（word/、xl/、ppt/）；结构不合法或同时含多个前缀时返回 None。"""
    if not data.startswith(b"PK\x03\x04"):
        return None
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = archive.namelist()
    except (zipfile.BadZipFile, OSError):
        return None
    if "[Content_Types].xml" not in names:
        return None
    members = [prefix for prefix in ("word/", "xl/", "ppt/") if any(
        name.startswith(prefix) for name in names
    )]
    return members[0] if len(members) == 1 else None


def _sniff_docx(data: bytes) -> bool:
    return _ooxml_member(data) == "word/"


def _sniff_xlsx(data: bytes) -> bool:
    return _ooxml_member(data) == "xl/"


def _sniff_pptx(data: bytes) -> bool:
    return _ooxml_member(data) == "ppt/"


_OLE_SIGNATURE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_MAX_REGULAR_SECTOR = 0xFFFFFFFA
_DIR_ENTRY_SIZE = 128


def _u32(data: bytes, offset: int) -> int | None:
    if offset < 0 or offset + 4 > len(data):
        return None
    return int.from_bytes(data[offset:offset + 4], "little")


def _cfb_root_stream_names(data: bytes) -> set[str] | None:
    """MS-CFB 目录根存储直接子项的名字；结构读不出来按 None（不是这种格式）处理。

    只从根条目的 child 出发遍历左右兄弟树：嵌入对象藏在子存储里，不影响判断。
    """
    if len(data) < 512 or not data.startswith(_OLE_SIGNATURE):
        return None
    sector_shift = int.from_bytes(data[0x1E:0x20], "little")
    if sector_shift < 9 or sector_shift > 12:
        return None
    sector_size = 1 << sector_shift

    def sector_offset(index: int) -> int:
        return (index + 1) * sector_size

    first_dir = _u32(data, 0x30)
    if first_dir is None or first_dir >= _MAX_REGULAR_SECTOR:
        return None
    fat_sectors = []
    for index in range(109):
        value = _u32(data, 0x4C + 4 * index)
        if value is None:
            return None
        if value < _MAX_REGULAR_SECTOR:
            fat_sectors.append(value)
    difat_chain = _u32(data, 0x44)
    difat_count = _u32(data, 0x48)
    if difat_chain is None or difat_count is None:
        return None
    per_sector = sector_size // 4
    visited_difat = set()
    for _ in range(min(difat_count, 4096)):
        if difat_chain >= _MAX_REGULAR_SECTOR or difat_chain in visited_difat:
            break
        visited_difat.add(difat_chain)
        offset = sector_offset(difat_chain)
        if offset + sector_size > len(data):
            return None
        for index in range(per_sector - 1):
            value = int.from_bytes(data[offset + 4 * index:offset + 4 * index + 4], "little")
            if value < _MAX_REGULAR_SECTOR:
                fat_sectors.append(value)
        difat_chain = int.from_bytes(data[offset + 4 * (per_sector - 1):offset + 4 * per_sector], "little")
    fat = []
    for sector in fat_sectors:
        offset = sector_offset(sector)
        if offset + sector_size > len(data):
            return None
        fat.extend(
            int.from_bytes(data[offset + 4 * index:offset + 4 * index + 4], "little")
            for index in range(per_sector)
        )

    def follow(start: int) -> list[int] | None:
        chain = []
        current = start
        for _ in range(len(fat) + 1):
            if current >= _MAX_REGULAR_SECTOR:
                return chain
            if current >= len(fat):
                return None
            chain.append(current)
            current = fat[current]
        return None

    dir_sectors = follow(first_dir)
    if dir_sectors is None:
        return None
    entries = []
    for sector in dir_sectors:
        offset = sector_offset(sector)
        if offset + sector_size > len(data):
            return None
        for entry_offset in range(offset, offset + sector_size, _DIR_ENTRY_SIZE):
            raw = data[entry_offset:entry_offset + _DIR_ENTRY_SIZE]
            name_length = int.from_bytes(raw[0x40:0x42], "little")
            kind = raw[0x42]
            left = int.from_bytes(raw[0x44:0x48], "little")
            right = int.from_bytes(raw[0x48:0x4C], "little")
            child = int.from_bytes(raw[0x4C:0x50], "little")
            name = ""
            if 4 <= name_length <= 64 and name_length % 2 == 0:
                name = raw[:name_length - 2].decode("utf-16-le", errors="ignore")
            entries.append((kind, name, left, right, child))
    if not entries:
        return None
    names = set()
    pending = [entries[0][4]]
    visited = set()
    while pending:
        index = pending.pop()
        if index >= _MAX_REGULAR_SECTOR:
            continue
        if index in visited:
            continue
        if index >= len(entries):
            return None
        visited.add(index)
        _kind, name, left, right, _child = entries[index]
        names.add(name)
        pending.extend((right, left))
    return names


def _sniff_doc(data: bytes) -> bool:
    streams = _cfb_root_stream_names(data)
    return streams is not None and "worddocument" in {name.lower() for name in streams}


def _sniff_xls(data: bytes) -> bool:
    streams = _cfb_root_stream_names(data)
    return streams is not None and bool({name.lower() for name in streams} & {"workbook", "book"})


def _sniff_ppt(data: bytes) -> bool:
    streams = _cfb_root_stream_names(data)
    return streams is not None and "powerpoint document" in {name.lower() for name in streams}


def _sniff_rtf(data: bytes) -> bool:
    return data.lstrip()[:5].lower() == b"{\\rtf"


def _sniff_text(data: bytes) -> bool:
    """文本类嗅探：不含 NUL 且能按 UTF-8（可带 BOM）或 GB18030 解码。"""
    if not data or b"\x00" in data:
        return False
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            data.decode(encoding)
            return True
        except UnicodeDecodeError:
            continue
    return False


@dataclass(frozen=True)
class FormatRule:
    format: str
    extensions: Tuple[str, ...]
    mime_type: str
    mergeable: bool
    sniff: Callable[[bytes], bool]
    family: str = "binary"


TEXT_FAMILY = "text"
# MinerU 按原生文档解析、强制走 Flash 的格式（Office 与 csv/tsv/rtf；txt 直读不走 MinerU）。
NATIVE_DOCUMENT_FORMATS = frozenset({"doc", "docx", "xls", "xlsx", "ppt", "pptx", "csv", "tsv", "rtf"})

# 注册顺序即嗅探优先级：二进制格式在前，文本类（无魔数、按可解码性判定）必须放最后，
# 不能抢先命中二进制文件（例：OLE 头在 GB18030 下也合法）。
FORMAT_RULES: Tuple[FormatRule, ...] = (
    FormatRule("pdf", (".pdf",), "application/pdf", True, _sniff_pdf),
    FormatRule("png", (".png",), "image/png", True, _sniff_png),
    FormatRule("jpeg", (".jpg", ".jpeg"), "image/jpeg", True, _sniff_jpeg),
    FormatRule("tiff", (".tiff", ".tif"), "image/tiff", True, _sniff_tiff),
    FormatRule("bmp", (".bmp",), "image/bmp", True, _sniff_bmp),
    FormatRule("webp", (".webp",), "image/webp", True, _sniff_webp),
    FormatRule("docx", (".docx",), "application/vnd.openxmlformats-officedocument.wordprocessingml.document", False, _sniff_docx),
    FormatRule("xlsx", (".xlsx",), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", False, _sniff_xlsx),
    FormatRule("pptx", (".pptx",), "application/vnd.openxmlformats-officedocument.presentationml.presentation", False, _sniff_pptx),
    FormatRule("doc", (".doc",), "application/msword", False, _sniff_doc),
    FormatRule("xls", (".xls",), "application/vnd.ms-excel", False, _sniff_xls),
    FormatRule("ppt", (".ppt",), "application/vnd.ms-powerpoint", False, _sniff_ppt),
    FormatRule("rtf", (".rtf",), "application/rtf", False, _sniff_rtf),
    # 只看内容分不出 csv/tsv，纯文本是中性归类：txt 排在文本类第一，没有扩展名的文本按 txt 直读。
    FormatRule("txt", (".txt",), "text/plain", False, _sniff_text, family=TEXT_FAMILY),
    FormatRule("csv", (".csv",), "text/csv", False, _sniff_text, family=TEXT_FAMILY),
    FormatRule("tsv", (".tsv", ".tab"), "text/tab-separated-values", False, _sniff_text, family=TEXT_FAMILY),
)

_EXTENSION_INDEX: Dict[str, FormatRule] = {
    ext: rule for rule in FORMAT_RULES for ext in rule.extensions
}

# 文本类按家族放行：provider 回报的后缀属于整个文本类即算通过（见 mineru_task_adapter）。
TEXT_FORMAT_EXTENSIONS: Tuple[str, ...] = tuple(
    ext for rule in FORMAT_RULES if rule.family == TEXT_FAMILY for ext in rule.extensions
)


def allowed_extensions() -> List[str]:
    return sorted(_EXTENSION_INDEX)


def describe_allowed_extensions() -> str:
    return ", ".join(allowed_extensions())


def sniff_physical_format(data: bytes) -> FormatRule | None:
    """按 registry 顺序对文件内容做 magic-byte 嗅探，返回命中的规则。"""
    for rule in FORMAT_RULES:
        if rule.sniff(data):
            return rule
    return None


def resolve_physical_format(filename: str, data: bytes) -> FormatRule | None:
    """内容嗅探定格式；文本类内容分不出 csv/tsv/txt，在文本类内以文件扩展名为准。"""
    sniffed = sniff_physical_format(data)
    if sniffed is not None and sniffed.family == TEXT_FAMILY:
        declared = _EXTENSION_INDEX.get(os.path.splitext(filename)[1].lower())
        if declared is not None and declared.family == TEXT_FAMILY:
            return declared
    return sniffed


def _image_to_pdf_bytes(data: bytes) -> bytes:
    with Image.open(io.BytesIO(data)) as image:
        oriented = ImageOps.exif_transpose(image)
        rgb = oriented if oriented.mode == "RGB" else oriented.convert("RGB")
        buffer = io.BytesIO()
        rgb.save(buffer, format="PDF", resolution=150.0)
        return buffer.getvalue()


def _assemble_pdf(items: Sequence[Tuple[str, bytes, FormatRule]]) -> bytes:
    """按提交顺序把 PDF 与图片拼成一份 PDF（调用方已保证全部可合并）。"""
    writer = PdfWriter()
    for _name, data, rule in items:
        if rule.format == "pdf":
            writer.append(PdfReader(io.BytesIO(data)))
        else:
            writer.append(PdfReader(io.BytesIO(_image_to_pdf_bytes(data))))
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def _joined_original_name(names: Sequence[str]) -> str:
    joined = " + ".join(names)
    if len(joined) > 120:
        joined = joined[:117] + "..."
    return joined


async def ingest_document_files(
    files: Sequence[UploadFile],
    *,
    user_id: str,
    tenant_id: str,
) -> Dict[str, Any]:
    """校验、按需拼装并持久化一次提交的全部文件，返回新建 Document 的描述。

    任何文件校验失败即整批拒绝（点名坏文件）；数据库失败时回滚已落盘文件。
    """
    if not files:
        raise ValidationError("至少需要一个文件")

    validated: List[Tuple[str, bytes, FormatRule]] = []
    for file in files:
        validated.append(await _validate_one(file))

    unmergeable = [name for name, _data, rule in validated if not rule.mergeable]
    if unmergeable and len(validated) > 1:
        raise UnmergeableFileError(unmergeable)

    total = sum(len(data) for _name, data, _rule in validated)
    if total > settings.MAX_MERGED_FILE_SIZE:
        raise FileSizeError(
            settings.MAX_MERGED_FILE_SIZE / 1024 / 1024, scope="合并后文件总量"
        )

    assembled = len(validated) > 1
    if assembled:
        payload = await asyncio.to_thread(_assemble_pdf, validated)
        if len(payload) > settings.MAX_MERGED_FILE_SIZE:
            raise FileSizeError(
                settings.MAX_MERGED_FILE_SIZE / 1024 / 1024, scope="合并后文件总量"
            )
        stored_ext = ".pdf"
        mime_type = "application/pdf"
        original_name = _joined_original_name([name for name, _d, _r in validated])
    else:
        name, payload, rule = validated[0]
        stored_ext = rule.extensions[0]
        mime_type = rule.mime_type
        original_name = name

    stored = await _persist_document(
        payload, stored_ext, mime_type, original_name, user_id=user_id, tenant_id=tenant_id
    )
    return {**stored, "assembled": assembled, "source_file_count": len(validated)}


async def ingest_documents_separately(
    files: Sequence[UploadFile],
    *,
    user_id: str,
    tenant_id: str,
) -> List[Dict[str, Any]]:
    """每个文件各成一份 Document（不拼装），按提交顺序返回描述。

    先校验全部文件，任一不合格即整批拒绝且不落盘；落盘中途失败时删除本批已建的 Document。
    """
    if not files:
        raise ValidationError("至少需要一个文件")

    validated = [await _validate_one(file) for file in files]
    stored: List[Dict[str, Any]] = []
    try:
        for name, payload, rule in validated:
            stored.append(
                await _persist_document(
                    payload, rule.extensions[0], rule.mime_type, name,
                    user_id=user_id, tenant_id=tenant_id,
                )
            )
    except Exception:
        for item in stored:
            await _discard_document(item)
        raise
    return [{**item, "assembled": False, "source_file_count": 1} for item in stored]


async def _discard_document(item: Dict[str, Any]) -> None:
    try:
        await supabase_service.delete_document(item["document_id"])
    except Exception as exc:
        logger.opt(exception=exc).bind(document_id=item["document_id"]).error("回滚文档失败")
    if os.path.exists(item["file_path"]):
        os.remove(item["file_path"])


async def _persist_document(
    payload: bytes,
    stored_ext: str,
    mime_type: str,
    original_name: str,
    *,
    user_id: str,
    tenant_id: str,
) -> Dict[str, Any]:
    document_id = str(uuid.uuid4())
    stored_filename = f"{document_id}{stored_ext}"
    file_path = os.path.join(settings.UPLOAD_FOLDER, stored_filename)
    os.makedirs(settings.UPLOAD_FOLDER, exist_ok=True)
    content_hash = hashlib.sha256(payload).hexdigest()

    try:
        async with aiofiles.open(file_path, "wb") as out:
            await out.write(payload)
        await supabase_service.create_document(
            {
                "id": document_id,
                "user_id": user_id,
                "file_name": stored_filename,
                "original_file_name": original_name,
                "file_path": file_path,
                "file_size": len(payload),
                "file_type": mime_type,
                "file_extension": stored_ext,
                "mime_type": mime_type,
                "status": "uploaded",
                "tenant_id": tenant_id,
                "content_hash": content_hash,
            }
        )
    except Exception as exc:
        if os.path.exists(file_path):
            os.remove(file_path)
        logger.opt(exception=exc).bind(document_id=document_id).error("文档入库失败")
        raise ProcessingError(f"文档保存失败，请重试: {exc}") from exc

    return {
        "document_id": document_id,
        "file_path": file_path,
        "file_size": len(payload),
        "original_file_name": original_name,
        "file_extension": stored_ext,
        "content_hash": content_hash,
        "created_at": datetime.now().isoformat(),
    }


async def _validate_one(file: UploadFile) -> Tuple[str, bytes, FormatRule]:
    filename = (file.filename or "").strip()
    ext = os.path.splitext(filename)[1].lower()
    declared_rule = _EXTENSION_INDEX.get(ext)
    if not filename or declared_rule is None:
        raise FileTypeError(describe_allowed_extensions())

    data = await file.read()
    if not data:
        raise EmptyFileError(filename)
    if len(data) > settings.MAX_FILE_SIZE:
        raise FileSizeError(settings.MAX_FILE_SIZE / 1024 / 1024, scope=f"文件 {filename}")

    sniffed = sniff_physical_format(data)
    if sniffed is None:
        raise FileContentMismatchError(filename, ext, "未知格式")
    if sniffed is not declared_rule and not (
        declared_rule.family == TEXT_FAMILY and sniffed.family == TEXT_FAMILY
    ):
        # 文本类（csv/tsv/txt）没有魔数、内容互不区分：声明与嗅探同属文本类即通过，
        # 以声明的扩展名为准；二进制格式仍严格要求同一规则。
        raise FileContentMismatchError(filename, ext, f".{sniffed.extensions[0]} ({sniffed.format})")
    return filename, data, declared_rule
