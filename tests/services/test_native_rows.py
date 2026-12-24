"""Text-layer restoration of uninterpreted blocks: page_runs, restore_rows and the normalizer hook.

All PDFs are synthetic single-page files read through the real pdfium binding;
only the middle.json artifacts are synthetic.
"""

import json

import pytest

from services.extract_service import render_document_source_with_blocks
from services.mineru_task_adapter import TaskRoute, merge_segment_results
from services.mineru_task_normalizer import normalize_task_middle
from services.native_rows import BlockShape, KeepBlock, NewBlock, Run, page_runs, restore_rows
from services.parse_result import ParseResult
from services.pdfium_pdf import page_glyphs, pdfium_document

FONT = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"


def _pdf_bytes(streams, *, rotate=None):
    """A one-page PDF (612 x 792) whose content streams are the given text operators."""
    page = b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792]"
    if rotate is not None:
        page += f" /Rotate {rotate}".encode()
    page += b" /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        page,
        b"stream",
        FONT,
    ]
    stream = b"\n".join(stream.encode() for stream in streams)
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
    out += (f"trailer << /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n").encode()
    return bytes(out)


def _read_runs(path, width=816.0, height=1056.0):
    with pdfium_document(str(path)) as document:
        return page_runs(page_glyphs(document, 1), width, height)


def _flat_rows():
    """Display pieces: item names on the left, three number columns on the right, two rows."""
    return [
        ("Item one", 72, 720), ("68", 272, 720), ("15", 372, 720), ("42", 472, 720),
        ("Item two", 72, 700), ("3.5", 272, 700), ("99", 372, 700), ("7", 472, 700),
    ]


def _flat_pdf_bytes(pieces):
    streams = [f"BT /F1 12 Tf {x} {y} Td ({text}) Tj ET" for text, x, y in pieces]
    return _pdf_bytes(streams)


def test_page_runs_splits_names_and_three_number_columns(tmp_path):
    path = tmp_path / "rows.pdf"
    path.write_bytes(_flat_pdf_bytes(_flat_rows()))
    runs = _read_runs(path)
    assert [run.text for run in runs] == ["Item one", "68", "15", "42", "Item two", "3.5", "99", "7"]
    item = runs[0]
    # 72pt at 96 px/in -> x0 = 96; the loose box spans roughly 14pt, so the
    # boxes are approximate, but the columns must land on the right x positions.
    assert item.bbox[0] == pytest.approx(72 * 96 / 72, abs=2)
    assert runs[1].bbox[0] == pytest.approx(272 * 96 / 72, abs=2)
    assert runs[2].bbox[0] == pytest.approx(372 * 96 / 72, abs=2)
    assert runs[3].bbox[0] == pytest.approx(472 * 96 / 72, abs=2)
    assert runs[0].bbox[3] > runs[0].bbox[1]  # top above bottom
    assert "Item" in item.text and "one" in item.text  # one space inside the run, not a split


def test_a_rotated_page_gives_no_runs(tmp_path):
    path = tmp_path / "rotated.pdf"
    path.write_bytes(_pdf_bytes(["BT /F1 12 Tf 0 1 -1 0 70 72 Tm (Item one) Tj ET"], rotate=90))
    assert _read_runs(path, width=1056.0, height=816.0) == []


def test_page_runs_writes_small_raised_digits_as_superscripts(tmp_path):
    path = tmp_path / "superscripts.pdf"
    path.write_bytes(_pdf_bytes([
        "BT /F1 12 Tf 72 720 Td (10) Tj ET",
        "BT /F1 6 Tf 85.5 724 Td (9) Tj ET",
        "BT /F1 12 Tf 72 700 Td (rate) Tj ET",
        "BT /F1 6 Tf 93 704 Td (0.425) Tj ET",
        "BT /F1 12 Tf 72 660 Td (m) Tj ET",
        "BT /F1 6 Tf 82.2 664 Td (2) Tj ET",
        "BT /F1 12 Tf 72 640 Td (see) Tj ET",
        "BT /F1 6 Tf 89 644 Td ((a)) Tj ET",
        "BT /F1 12 Tf 72 620 Td (109) Tj ET",
    ]))
    texts = [run.text for run in _read_runs(path)]
    # A small raised 9 after 10 is an exponent, never the digits 109 (medical
    # reports write 10 to the 9th per litre); decimals keep their meaning via
    # ^{...}, letters such as footnote markers are left alone.
    assert "10⁹" in texts
    assert any("^{0.425}" in text for text in texts)
    assert "m²" in texts
    assert "see(a)" in texts
    assert "109" in texts


def test_page_runs_keeps_one_copy_of_a_fake_bold_glyph(tmp_path):
    path = tmp_path / "bold.pdf"
    path.write_bytes(_pdf_bytes(["BT /F1 12 Tf 72 720 Td (68) Tj 0 0 Td (68) Tj ET"]))
    texts = [run.text for run in _read_runs(path)]
    assert texts == ["68"]


def _shape(bbox, *, lost=False, visual=False, fixed=False):
    return BlockShape(bbox=tuple(bbox), lost=lost, visual=visual, fixed=fixed)


def _run(text, bbox):
    return Run(tuple(bbox), text)


def test_restore_rows_puts_a_formula_row_back_between_its_neighbours():
    blocks = [
        _shape((10, 10, 100, 40)),
        _shape((10, 50, 300, 80), lost=True),
        _shape((10, 90, 100, 120)),
    ]
    runs = [
        _run("Before", (10, 10, 60, 30)),
        _run("100", (60, 50, 90, 70)),
        _run("200", (120, 50, 150, 70)),
        _run("After", (10, 90, 50, 110)),
    ]
    order = restore_rows(blocks, runs)
    assert order == [
        KeepBlock(0),
        NewBlock(run=1, owner=1),
        NewBlock(run=2, owner=1),
        KeepBlock(2),
    ]


def test_restore_rows_lines_up_names_and_numbers_of_a_split_image():
    blocks = [
        _shape((10, 10, 100, 130)),
        _shape((110, 10, 200, 70), visual=True),
        _shape((110, 90, 200, 110), lost=True),
    ]
    runs = [
        _run("Name A", (10, 10, 60, 30)),
        _run("Name B", (10, 50, 60, 70)),
        _run("100", (110, 10, 140, 30)),
        _run("200", (110, 50, 140, 70)),
        _run("300", (110, 90, 140, 110)),
    ]
    order = restore_rows(blocks, runs)
    # Each row's name and numbers are adjacent in the order, and the image
    # block is kept placeholder-only right after its last restored row.
    assert order == [
        NewBlock(run=0, owner=0),
        NewBlock(run=2, owner=1),
        NewBlock(run=1, owner=0),
        NewBlock(run=3, owner=1),
        KeepBlock(1),
        NewBlock(run=4, owner=2),
    ]


def test_restore_rows_leaves_an_image_without_text_neighbours_whole():
    blocks = [
        _shape((10, 10, 100, 30)),
        _shape((10, 50, 200, 70), visual=True),
        _shape((10, 90, 200, 110), lost=True),
    ]
    runs = [
        _run("Name", (10, 10, 60, 30)),
        _run("100", (10, 50, 60, 70)),
        _run("200", (10, 90, 60, 110)),
    ]
    order = restore_rows(blocks, runs)
    assert order == [KeepBlock(0), KeepBlock(1), NewBlock(run=2, owner=2)]


def test_restore_rows_returns_none_without_an_uninterpreted_equation():
    blocks = [
        _shape((10, 10, 100, 130)),
        _shape((110, 10, 200, 70), visual=True),
    ]
    runs = [
        _run("Name A", (10, 10, 60, 30)),
        _run("Name B", (10, 50, 60, 70)),
        _run("100", (110, 10, 140, 30)),
        _run("200", (110, 50, 140, 70)),
    ]
    assert restore_rows(blocks, runs) is None


def _native_middle():
    """A flash/txt page whose row 1 numbers are an image and row 2 numbers an empty equation."""
    return {
        "schema": "docvortex.middle",
        "schema_version": "2.0",
        "metadata": {"file_suffix": "pdf", "producer": {"version": "4.1.3"}},
        "extensions": {
            "mineru": {"tier": "flash", "parse_mode": "txt"},
            "docvortex_layout": {"version": 1, "pages": [
                {"page_idx": 0, "width_pt": 612, "height_pt": 792},
            ]},
        },
        "pages": [{"page_idx": 0, "blocks": [
            {"index": 0, "type": "text", "bbox": [0.098, 0.07, 0.4902, 0.13],
             "content": [{"type": "text", "content": "Item A\nItem B"}]},
            {"index": 1, "type": "image", "bbox": [0.4902, 0.07, 0.8170, 0.10],
             "content": [{"type": "image_body", "image_path": "images/chart.png", "content": ""}]},
            {"index": 2, "type": "equation", "bbox": [0.4902, 0.10, 0.8170, 0.13],
             "content": "", "image_path": "images/formula.png"},
        ]}],
    }


def _source_pdf(tmp_path):
    path = tmp_path / "source.pdf"
    path.write_bytes(_pdf_bytes([
        "BT /F1 12 Tf 72 720 Td (Item A) Tj 240 0 Td (100) Tj 120 0 Td (200) Tj ET",
        "BT /F1 12 Tf 72 700 Td (Item B) Tj 240 0 Td (300) Tj 120 0 Td (400) Tj ET",
    ]))
    return path


def test_normalizer_restores_the_formula_row_and_keeps_the_image_uninterpreted(tmp_path):
    result = normalize_task_middle(_native_middle(), native_text_confirmed=True,
                                   source_pdf=str(_source_pdf(tmp_path)))
    blocks = result.pages[0].blocks
    assert [block.id for block in blocks] == [f"p1-b{order}" for order in range(1, 8)]
    assert [block.text for block in blocks] == [
        "Item A", "100", "200",
        "[Image placeholder: visual content has not been interpreted]",
        "Item B", "300", "400",
    ]
    assert blocks[3].type == "image" and blocks[3].image_path == "images/chart.png"
    assert all(block.type == "text" for block in blocks if block is not blocks[3])
    assert [block.source for block in blocks if block is not blocks[3]] == ["native-text"] * 6
    assert blocks[3].source == "unknown"  # the image is still not interpreted
    assert result.engine["native_rows"] == {"version": "native-rows-v1", "pages": [1], "blocks": 6}
    assert result.engine["image_placeholders"] == ["p1-b4"]  # the restored equation is gone
    assert result.engine["provider_block_types"] == {"text": 1, "image": 1, "equation": 1}
    assert result.engine["artifact_image_refs"] == {"p1-b4": ["images/chart.png"]}
    rendered = render_document_source_with_blocks([result.pages[0].to_dict()])[0]
    lines = rendered.splitlines()
    assert any("Item A" in line and "100" in line for line in lines)
    assert any("Item B" in line and "300" in line for line in lines)


def test_restored_rows_follow_the_provider_index_not_the_list_order(tmp_path):
    source, data = str(_source_pdf(tmp_path)), _native_middle()
    for index, (text, left) in enumerate([("Right column", 0.55), ("Left column", 0.1)], 3):
        data["pages"][0]["blocks"].append({
            "index": index, "type": "text", "bbox": [left, 0.5, left + 0.3, 0.52],
            "content": [{"type": "text", "content": text}],
        })
    expected = normalize_task_middle(data, native_text_confirmed=True, source_pdf=source)
    data["pages"][0]["blocks"].reverse()
    result = normalize_task_middle(data, native_text_confirmed=True, source_pdf=source)
    assert [block.text for block in result.pages[0].blocks] == [block.text for block in expected.pages[0].blocks]
    assert [block.text for block in result.pages[0].blocks][-2:] == ["Right column", "Left column"]


def test_normalizer_without_source_pdf_keeps_the_placeholders(tmp_path):
    result = normalize_task_middle(_native_middle(), native_text_confirmed=True)
    blocks = result.pages[0].blocks
    assert [block.id for block in blocks] == ["p1-b1", "p1-b2", "p1-b3"]
    assert "mathematical content has not been interpreted" in blocks[2].text
    assert blocks[1].image_path == "images/chart.png"
    assert result.engine["native_rows"] == {"version": "native-rows-v1", "pages": [], "blocks": 0}
    assert result.engine["image_placeholders"] == ["p1-b2", "p1-b3"]


def test_normalizer_never_opens_the_source_without_an_uninterpreted_equation(tmp_path):
    data = _native_middle()
    data["pages"][0]["blocks"] = [{
        "index": 0, "type": "text", "bbox": [0.1, 0.1, 0.9, 0.2],
        "content": [{"type": "text", "content": "Plain source text"}],
    }]
    missing = tmp_path / "does-not-exist.pdf"
    result = normalize_task_middle(data, native_text_confirmed=True, source_pdf=str(missing))
    assert result.pages[0].blocks[0].text == "Plain source text"
    assert not any("restoration failed" in warning for warning in result.warnings)
    assert result.engine["native_rows"]["pages"] == []


def test_normalizer_unreadable_source_keeps_the_provider_blocks_and_warns(tmp_path):
    data = _native_middle()
    result = normalize_task_middle(data, native_text_confirmed=True,
                                   source_pdf=str(tmp_path / "missing.pdf"))
    blocks = result.pages[0].blocks
    assert [block.id for block in blocks] == ["p1-b1", "p1-b2", "p1-b3"]
    assert "mathematical content has not been interpreted" in blocks[2].text
    assert any("Page 1" in warning and "restoration failed" in warning for warning in result.warnings)


def _segment_engine(native_rows):
    """A minimal engine with the fields merge_segment_results reads."""
    return {
        "version": "4.1.3", "tier": "flash", "observed_parse_mode": "txt",
        "submitted_tier": "flash", "submitted_method": "auto", "effective_tier": "flash",
        "provider_task_id": "task_1", "provider_file_id": "file_1", "provider_parser_version": "4.1.3",
        "provider_block_types": {"text": 1}, "artifact_image_refs": {},
        "provider_heading_levels": {}, "missing_geometry_blocks": [], "image_placeholders": [],
        "http_requests": {"create": 1, "upload": 0, "poll": 1, "download": 1},
        "upload_requests": 0, "source_upload_required": False, "source_upload_acknowledged": False,
        "provider_duration_ms": 100, "task_wall_seconds": 1.0,
        "native_rows": native_rows,
        "coverage": {
            "reported_pages": [], "page_states": {}, "expected_page_count": None,
            "uninterpreted_image_pages": [], "observed_page_numbers": [],
        },
    }


def test_merge_segment_results_sums_native_rows():
    parts = [
        ParseResult(pages=[], markdown="", engine=_segment_engine(
            {"version": "native-rows-v1", "pages": [2], "blocks": 3})),
        ParseResult(pages=[], markdown="", engine=_segment_engine(
            {"version": "native-rows-v1", "pages": [1, 3], "blocks": 5})),
    ]
    routes = [TaskRoute("native", "flash", "auto", [1, 2]), TaskRoute("visual", "standard", "ocr", [3])]
    merged = merge_segment_results(parts, routes, 0.0)
    assert merged.engine["native_rows"] == {"version": "native-rows-v1", "pages": [1, 2, 3], "blocks": 8}
    assert json.dumps(merged.engine)  # stays JSON-serialisable
