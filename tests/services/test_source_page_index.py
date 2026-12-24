import pytest

from services import source_page_index as module


@pytest.mark.asyncio
async def test_read_source_pages_classifies_native_text_and_image_pages(monkeypatch, tmp_path):
    pdf = tmp_path / "mixed.pdf"
    pdf.write_bytes(b"pdf")
    monkeypatch.setattr(module, "_page_count", lambda path: 3)
    monkeypatch.setattr(
        module,
        "_native_pages_text",
        lambda path, count: ["native text " * 10, "", "native text " * 10],
    )
    monkeypatch.setattr(module.settings, "SOURCE_PAGE_MIN_TEXT_CHARS", 20)

    pages = await module.read_source_pages(str(pdf))
    assert [page.modality for page in pages] == ["text", "image", "text"]
    assert [page.page_no for page in pages] == [1, 2, 3]


@pytest.mark.asyncio
async def test_read_source_pages_falls_back_to_per_page_text_on_split_mismatch(monkeypatch, tmp_path):
    pdf = tmp_path / "mismatch.pdf"
    pdf.write_bytes(b"pdf")
    monkeypatch.setattr(module, "_page_count", lambda path: 2)
    monkeypatch.setattr(module, "_native_pages_text", lambda path, count: None)
    requested_pages = []

    def per_page_text(path, page):
        requested_pages.append(page)
        return f"native text page {page} " * 10

    monkeypatch.setattr(module, "_native_text", per_page_text)
    monkeypatch.setattr(module.settings, "SOURCE_PAGE_MIN_TEXT_CHARS", 20)

    pages = await module.read_source_pages(str(pdf))
    assert requested_pages == [1, 2]
    assert [page.modality for page in pages] == ["text", "text"]
    assert pages[1].text.startswith("native text page 2")


def test_compact_page_ranges_restores_physical_page_numbers():
    assert module.compact_page_ranges([7, 1, 2, 4, 5, 6, 6]) == "1-2,4-7"
