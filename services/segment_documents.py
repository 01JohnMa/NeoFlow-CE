"""把拆分结果里的段按页切成新的 PDF 文档。

页面原样搬过去（不栅格化），新文档走与上传相同的入库路径（services.document_ingestion），
归属跟原文档一致。一次请求里任何一份建不成，已建的全部删掉。
"""

from __future__ import annotations

import asyncio
import io
import os
import re
from typing import Any, Dict, List, Sequence, Tuple

from fastapi import UploadFile
from loguru import logger
from pypdf import PdfReader, PdfWriter

from services.document_ingestion import ingest_document_files
from services.supabase_service import supabase_service


class SegmentCutError(Exception):
    """原件切不了；str(exc) 是给调用方看的中文原因。"""


def segment_file_name(original_name: str, segment: Dict[str, Any]) -> str:
    # documents.original_file_name 是 VARCHAR(500)，类别名最长 200，原名只留前 200 字。
    stem = os.path.splitext(original_name)[0][:200]
    start, end = segment["start_page"], segment["end_page"]
    pages = f"{start}页" if start == end else f"{start}-{end}页"
    name = f"{stem}-{segment.get('category') or '未归类'}-{pages}.pdf"
    return re.sub(r"[/\\]", "_", name)


def _cut_pdf(path: str, ranges: Sequence[Tuple[int, int]]) -> List[bytes]:
    try:
        reader = PdfReader(path)
        total = len(reader.pages)
        parts = []
        for start, end in ranges:
            if not 1 <= start <= end <= total:
                raise SegmentCutError("拆分结果的页号超出了原件页数")
            writer = PdfWriter()
            # 不用 add_page：它会顺着跳转链接把别的段的页面内容带进来，还会丢掉表单里填的值
            writer.append(reader, pages=(start - 1, end), import_outline=False)
            buffer = io.BytesIO()
            writer.write(buffer)
            parts.append(buffer.getvalue())
        return parts
    except SegmentCutError:
        raise
    except Exception as exc:
        logger.opt(exception=exc).warning("按页切分 PDF 失败: {}", path)
        raise SegmentCutError("这份 PDF 读不了（可能已加密或损坏），无法按页切分") from exc


async def create_segment_documents(
    document: Dict[str, Any], segments: Sequence[Tuple[int, Dict[str, Any]]],
) -> List[Dict[str, Any]]:
    """segments 是（段序号，段）的列表；按给定顺序建文档并返回描述。"""
    original_name = str(document.get("original_file_name") or document.get("file_name") or "document.pdf")
    parts = await asyncio.to_thread(
        _cut_pdf, document["file_path"], [(item["start_page"], item["end_page"]) for _index, item in segments],
    )
    created: List[Dict[str, Any]] = []
    try:
        for (index, segment), data in zip(segments, parts):
            name = segment_file_name(original_name, segment)
            stored = await ingest_document_files(
                [UploadFile(file=io.BytesIO(data), filename=name)],
                user_id=document["user_id"], tenant_id=document["tenant_id"],
            )
            created.append({**stored, "segment": index, "display_name": name})
    except Exception:
        for item in created:
            await _discard(item)
        raise
    return [{key: item[key] for key in ("document_id", "display_name", "segment")} for item in created]


async def _discard(item: Dict[str, Any]) -> None:
    try:
        await supabase_service.delete_document(item["document_id"])
    except Exception as exc:
        logger.opt(exception=exc).bind(document_id=item["document_id"]).error("回滚文档失败")
    if os.path.exists(item["file_path"]):
        os.remove(item["file_path"])
