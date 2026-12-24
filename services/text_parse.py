"""txt 直读解析 —— txt 不经 MinerU，直接转成与 ParseResult 同构的结果。

解码 UTF-8（可带 BOM）优先，失败回退 GB18030；按行切分，非空行各成一个
type="text" 块；每 100 个非空行一页（page_no 从 1 起），块 id 为 p{页}-b{序号}，
reading_order 页内递增，来源统一 native-text（原生文本层，confidence 1.0）。

来源信息与覆盖率由 parse_service.annotate_parse_provenance 补齐（与 MinerU
路径一致）；这里预置 engine.coverage 的页清单，供下游直接使用。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Dict, Optional

from services.document_ingestion import TEXT_FAMILY, sniff_physical_format
from services.parse_result import Block, Page, ParseResult
from services.parser_adapter import ParserAdapter

BACKEND = "text-parse"
NORMALIZER_VERSION = "text-parse-v1"
LINES_PER_PAGE = 100
COVERAGE_VERSION = 1


def decode_text(data: bytes) -> str:
    """UTF-8（去掉 BOM）优先，失败回退 GB18030（GBK 是其子集）。"""
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("gb18030")


def parse_text_bytes(data: bytes) -> ParseResult:
    text = decode_text(data)
    lines = text.splitlines()
    # 按非空行分页：空行不占页内名额，也就不会出现没有块的空页。
    content = [line for line in lines if line.strip()]
    pages = []
    for start in range(0, len(content), LINES_PER_PAGE):
        page_lines = content[start:start + LINES_PER_PAGE]
        page_no = start // LINES_PER_PAGE + 1
        blocks = []
        for line in page_lines:
            order = len(blocks) + 1
            blocks.append(Block(
                id=f"p{page_no}-b{order}",
                type="text",
                bbox=[],
                reading_order=order,
                text=line,
                source="native-text",
            ))
        pages.append(Page(page_no=page_no, width=0, height=0,
                           coordinate_space="unavailable", blocks=blocks))
    page_numbers = [page.page_no for page in pages]
    coverage = {
        "version": COVERAGE_VERSION,
        "provider": NORMALIZER_VERSION,
        "status": "complete" if pages else "incomplete",
        "reason": "all_source_pages_represented" if pages else "no_readable_lines",
        "page_inventory_complete": bool(pages),
        "uninterpreted_image_pages": [],
        "expected_page_count": len(pages),
        "reported_pages": page_numbers,
        "observed_page_numbers": page_numbers,
        "page_states": {str(number): "parsed" for number in page_numbers},
    }
    return ParseResult(
        pages=pages,
        markdown="\n".join(lines),
        engine={
            "name": "text-parse",
            "backend": BACKEND,
            "normalizer": NORMALIZER_VERSION,
            "page_reference_kind": "logical",
            "coverage": coverage,
        },
        warnings=[],
    )


def is_text_file(file_path: str) -> bool:
    """入库后的 .txt 物理文件（文本族 + .txt 扩展名）走直读。"""
    if not str(file_path).lower().endswith(".txt"):
        return False
    try:
        physical = sniff_physical_format(Path(file_path).read_bytes())
    except OSError:
        return False
    return physical is not None and physical.family == TEXT_FAMILY


class TextParseAdapter(ParserAdapter):
    """txt 直读适配器：不调用任何远端解析服务。"""

    name = BACKEND

    async def parse(
        self,
        file_path: str,
        params: Optional[Dict[str, Any]] = None,
    ) -> ParseResult:
        data = await asyncio.to_thread(Path(file_path).read_bytes)
        return parse_text_bytes(data)
