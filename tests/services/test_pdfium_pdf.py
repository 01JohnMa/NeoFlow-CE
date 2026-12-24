"""pypdfium2 替代 PyMuPDF 后的打开、取文本和视觉页判断。"""

from __future__ import annotations

import asyncio
import io
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image
from pypdf import PdfReader, PdfWriter, Transformation

from services import source_page_index
from services.mineru_task_adapter import NATIVE_PDF_VISUAL_PAGE_COVERAGE, _pdf_visual_pages
from services.pdfium_pdf import open_document, page_text


def _image_page(size):
    image = Image.new("RGB", size, (128, 128, 128))
    buffer = io.BytesIO()
    image.save(buffer, format="PDF", resolution=72.0)
    buffer.seek(0)
    return PdfReader(buffer).pages[0]


def _write_visual_pdf(path: Path) -> None:
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    scan = writer.add_blank_page(width=612, height=792)
    logo = writer.add_blank_page(width=612, height=792)
    scan.merge_page(_image_page((600, 780)))
    logo.merge_transformed_page(_image_page((80, 80)), Transformation().translate(20, 20))
    with path.open("wb") as handle:
        writer.write(handle)


def _write_text_pdf(path: Path) -> None:
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"BT /F1 12 Tf 72 720 Td (Protocol code SYNTH-001) Tj ET",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    stream = objects[3]
    objects[3] = b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream)
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for index, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{index} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for offset in offsets[1:]:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (
        f"trailer << /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n"
    ).encode()
    path.write_bytes(out)


def test_pdfium_reads_text(tmp_path: Path) -> None:
    path = tmp_path / "text.pdf"
    _write_text_pdf(path)
    document = open_document(str(path))
    try:
        assert "SYNTH-001" in page_text(document, 1)
    finally:
        document.close()


def test_visual_pages_keep_full_page_images_and_ignore_logos(tmp_path: Path) -> None:
    path = tmp_path / "pages.pdf"
    _write_visual_pdf(path)
    assert _pdf_visual_pages(str(path), [1, 2, 3]) == [2]
    assert NATIVE_PDF_VISUAL_PAGE_COVERAGE == 0.5


def _trace_pdfium_opens(monkeypatch, hold_seconds: float) -> threading.Event:
    """追踪每个 PdfDocument 的 open→close 生命周期，并发重叠时 set overlap。

    hold_seconds 在进入 PdfDocument 后、真正 open 前停住，把竞争窗口拉宽。
    锁生效时这段等待落在 _PDFIUM_LOCK 内，其他线程只排队不进入。
    """
    import pypdfium2 as pdfium

    overlap = threading.Event()
    guard = threading.Lock()
    state = {"active": 0}

    class _TracedDocument:
        def __init__(self, document):
            self._document = document

        def __len__(self):
            return len(self._document)

        def __getitem__(self, index):
            return self._document[index]

        def close(self):
            try:
                return self._document.close()
            finally:
                with guard:
                    state["active"] -= 1

    real_pdf_document = pdfium.PdfDocument

    def traced_pdf_document(path, *args, **kwargs):
        with guard:
            state["active"] += 1
            if state["active"] > 1:
                overlap.set()
        time.sleep(hold_seconds)
        try:
            return _TracedDocument(real_pdf_document(path, *args, **kwargs))
        except BaseException:
            with guard:
                state["active"] -= 1
            raise

    monkeypatch.setattr(pdfium, "PdfDocument", traced_pdf_document)
    return overlap


def test_concurrent_visual_probes_never_overlap_inside_pdfium(monkeypatch, tmp_path: Path) -> None:
    overlap = _trace_pdfium_opens(monkeypatch, hold_seconds=0.25)
    path = tmp_path / "pages.pdf"
    _write_visual_pdf(path)

    lanes = 4  # 与 worker 的 4 lane 并发对齐
    barrier = threading.Barrier(lanes)

    def probe():
        barrier.wait(timeout=10)
        _pdf_visual_pages(str(path), [1, 2, 3])

    threads = [threading.Thread(target=probe) for _ in range(lanes)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert all(not thread.is_alive() for thread in threads)
    assert not overlap.is_set(), "并发 visual probe 在 pdfium 内重叠，锁未生效"


@pytest.mark.asyncio
async def test_read_source_pages_pdfium_fallback_never_overlaps_visual_probe(monkeypatch, tmp_path):
    overlap = _trace_pdfium_opens(monkeypatch, hold_seconds=0.5)
    path = tmp_path / "text.pdf"
    _write_text_pdf(path)
    # 掐掉 poppler，把 read_source_pages 全部逼到进程内 pdfium 回退。
    monkeypatch.setattr(source_page_index, "shutil", SimpleNamespace(which=lambda _name: None))

    task = asyncio.create_task(source_page_index.read_source_pages(str(path)))
    await asyncio.sleep(0)  # 让 read_source_pages 先进入第一次 to_thread 再起 probe
    probe = threading.Thread(target=_pdf_visual_pages, args=(str(path), [1]))
    probe.start()
    probe.join(timeout=30)
    pages = await asyncio.wait_for(task, timeout=30)

    assert not probe.is_alive()
    assert [page.page_no for page in pages] == [1]
    assert not overlap.is_set(), "read_source_pages 的 pdfium 回退与 visual probe 重叠，锁未生效"


def test_pypdfium_usage_confined_to_pdfium_pdf_module() -> None:
    root = Path(__file__).resolve().parents[2]
    skip_dirs = {
        ".git",
        ".venv",
        ".venv-validation",
        "__pycache__",
        "node_modules",
        "tests",
        "web",
        "uploads",
        "logs",
        "out",
        ".scratch",
        ".mimosa",
    }
    offenders = []
    for candidate in sorted(root.rglob("*.py")):
        relative = candidate.relative_to(root)
        if set(relative.parts[:-1]) & skip_dirs:
            continue
        if relative.as_posix() == "services/pdfium_pdf.py":
            continue
        text = candidate.read_text(encoding="utf-8", errors="replace")
        if "pypdfium2" in text or "open_document(" in text:
            offenders.append(relative.as_posix())
    assert not offenders, f"pypdfium2 用法越出 services/pdfium_pdf.py: {offenders}"
