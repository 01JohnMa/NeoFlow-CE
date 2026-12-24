"""Native page text and modality of the uploaded source file.

Reads the PDF's own text layer (page count, per-page text) so callers can tell
text pages from scanned ones before any Parse. No Document-level cache; every
call reads the file again.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import re
from dataclasses import dataclass
from typing import List, Optional, Sequence

from config.settings import settings


class SourcePageIndexError(Exception):
    def __init__(self, reason: str, message: str = ""):
        super().__init__(f"{reason}: {message}" if message else reason)
        self.reason = reason
        self.message = message


def compact_page_ranges(pages: Sequence[int]) -> str:
    ordered = sorted(set(int(page) for page in pages))
    if not ordered:
        return ""
    parts: List[str] = []
    start = previous = ordered[0]
    for page in ordered[1:]:
        if page == previous + 1:
            previous = page
            continue
        parts.append(str(start) if start == previous else f"{start}-{previous}")
        start = previous = page
    parts.append(str(start) if start == previous else f"{start}-{previous}")
    return ",".join(parts)


@dataclass(frozen=True)
class SourcePage:
    page_no: int
    modality: str
    text: str = ""


def _page_count(path: str) -> int:
    pdfinfo = shutil.which("pdfinfo")
    if pdfinfo:
        try:
            output = subprocess.check_output(
                [pdfinfo, path], text=True, stderr=subprocess.STDOUT, timeout=20
            )
            for line in output.splitlines():
                if line.startswith("Pages:"):
                    return int(line.split(":", 1)[1].strip())
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    from services.pdfium_pdf import pdfium_document

    with pdfium_document(path) as document:
        return len(document)


def _clean_page_text(output: str) -> str:
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in output.splitlines()]
    return "\n".join(line for line in lines if line)


_WHOLE_DOC_TEXT_TIMEOUT_SECONDS = 120


def _native_pages_text(path: str, expected_count: int) -> Optional[List[str]]:
    """One whole-document pdftotext call split on form feeds; None on mismatch.

    pdftotext ends every page (including the last) with a form feed, so the
    split cardinality must match pdfinfo exactly; any disagreement returns
    None and the caller falls back to per-page reads instead of guessing the
    page mapping.
    """
    output = None
    if shutil.which("pdftotext"):
        try:
            output = subprocess.check_output(
                ["pdftotext", "-layout", path, "-"],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=_WHOLE_DOC_TEXT_TIMEOUT_SECONDS,
            )
        except (OSError, subprocess.SubprocessError):
            output = None
    if output is None:
        from services.pdfium_pdf import page_text, pdfium_document

        with pdfium_document(path) as document:
            try:
                parts = [page_text(document, number) for number in range(1, len(document) + 1)]
            except SourcePageIndexError:
                raise
            except Exception as exc:  # pragma: no cover - backend-specific parser errors
                raise SourcePageIndexError("source_text_read_failed", str(exc)) from exc
    else:
        parts = output.split("\f")
        if parts and not parts[-1].strip():
            parts.pop()
    if len(parts) != expected_count:
        return None
    return [_clean_page_text(part) for part in parts]


def _native_text(path: str, page_no: int) -> str:
    pdftotext = shutil.which("pdftotext")
    if pdftotext:
        try:
            output = subprocess.check_output(
                [pdftotext, "-f", str(page_no), "-l", str(page_no), "-layout", path, "-"],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=30,
            )
            return _clean_page_text(output)
        except (OSError, subprocess.SubprocessError):
            pass
    from services.pdfium_pdf import page_text, pdfium_document

    with pdfium_document(path) as document:
        return _clean_page_text(page_text(document, page_no))


async def read_source_pages(file_path: str) -> List[SourcePage]:
    """Native page text and modality of the uploaded file — no embedding, no Parse."""
    if not file_path or not os.path.isfile(file_path):
        raise SourcePageIndexError("source_file_unavailable", file_path)
    count = await asyncio.to_thread(_page_count, file_path)
    texts = await asyncio.to_thread(_native_pages_text, file_path, count)
    if texts is None:
        texts = [
            await asyncio.to_thread(_native_text, file_path, page_no)
            for page_no in range(1, count + 1)
        ]
    return [
        SourcePage(
            page_no,
            "text" if len(text) >= settings.SOURCE_PAGE_MIN_TEXT_CHARS else "image",
            text,
        )
        for page_no, text in enumerate(texts, start=1)
    ]


