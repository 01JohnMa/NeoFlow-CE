"""Native document geometry shapes observed in MinerU 4.1.3 output."""

import pytest

from services.mineru_task_normalizer import MinerUTaskOutputError, normalize_task_middle


def native_document(suffix="docx"):
    return {
        "schema": "docvortex.middle",
        "schema_version": "2.0",
        "is_full_document": True,
        "metadata": {"file_suffix": suffix, "document": {}},
        "extensions": {"mineru": {"tier": "flash", "parse_mode": "txt"}},
        "pages": [{
            "page_idx": 0,
            "blocks": [
                {"index": 0, "type": "text", "content": [{"type": "text", "content": "Order DEMO-1"}]},
                {"index": 1, "type": "text", "content": [{"type": "text", "content": "Quantity 12"}]},
            ],
        }],
    }


@pytest.mark.parametrize("suffix", sorted(
    {"doc", "docx", "xls", "xlsx", "ppt", "pptx", "csv", "tsv", "rtf"}
))
def test_native_document_without_geometry_keeps_logical_text_references(suffix):
    result = normalize_task_middle(native_document(suffix))
    page = result.pages[0]
    assert (page.width, page.height, page.coordinate_space) == (0, 0, "unavailable")
    assert page.page_no == 1
    assert [block.id for block in page.blocks] == ["p1-b1", "p1-b2"]
    assert [block.text for block in page.blocks] == ["Order DEMO-1", "Quantity 12"]
    assert all(block.bbox == [] for block in page.blocks)
    assert all((block.source, block.confidence) == ("unknown", None) for block in page.blocks)
    assert result.engine["page_reference_kind"] == "logical"
    assert result.engine["missing_geometry_blocks"] == ["p1-b1", "p1-b2"]
    assert result.engine["coverage"]["page_inventory_complete"] is False
    assert result.engine["coverage"]["expected_page_count"] is None
    assert any("logical" in warning and "geometry" in warning for warning in result.warnings)


@pytest.mark.parametrize("suffix", ["pdf", "png", "jpg", "jpeg", None])
def test_missing_bbox_outside_supported_native_formats_is_rejected(suffix):
    with pytest.raises(MinerUTaskOutputError, match="bbox"):
        normalize_task_middle(native_document(suffix))


@pytest.mark.parametrize("box", [
    None, [], [0, 0, 1], "0,0,1,1", [-1, 0, 1, 1],
    [0, 0, 2, 1], [0, 0, float("nan"), 1], [False, 0, 1, 1], [0.8, 0, 0.2, 1],
])
def test_explicit_invalid_native_bbox_is_rejected(box):
    data = native_document()
    data["pages"][0]["blocks"][0]["bbox"] = box
    with pytest.raises(MinerUTaskOutputError, match="bbox"):
        normalize_task_middle(data)


@pytest.mark.parametrize("layout,dimensions,expected_box", [
    (None, (1000, 1000, "normalized-1000"), [100, 200, 500, 600]),
    ({"page_idx": 0, "width_pt": 600, "height_pt": 900}, (800, 1200, "pixel"), [80, 240, 400, 720]),
])
def test_native_mixed_geometry_preserves_provided_coordinates(layout, dimensions, expected_box):
    data = native_document()
    data["pages"][0]["blocks"][0]["bbox"] = [0.1, 0.2, 0.5, 0.6]
    if layout:
        data["extensions"]["docvortex_layout"] = {"pages": [layout]}
    result = normalize_task_middle(data)
    page = result.pages[0]
    assert (page.width, page.height, page.coordinate_space) == dimensions
    assert page.blocks[0].bbox == expected_box
    assert page.blocks[1].bbox == []
    assert result.engine["missing_geometry_blocks"] == ["p1-b2"]
    assert result.engine["page_reference_kind"] == "logical"


def test_native_page_dimensions_survive_when_block_geometry_is_missing():
    data = native_document()
    data["extensions"]["docvortex_layout"] = {
        "pages": [{"page_idx": 0, "width_pt": 600, "height_pt": 900}],
    }
    page = normalize_task_middle(data).pages[0]
    assert (page.width, page.height, page.coordinate_space) == (800, 1200, "pixel")
    assert all(block.bbox == [] for block in page.blocks)


def test_pdf_without_layout_keeps_fractional_coordinate_contract():
    data = native_document("pdf")
    data["metadata"]["document"] = {"page_count": 1, "page_count_kind": "physical"}
    for block in data["pages"][0]["blocks"]:
        block["bbox"] = [0, 0, 1, 1]
    result = normalize_task_middle(data)
    page = result.pages[0]
    assert (page.width, page.height, page.coordinate_space) == (1000, 1000, "normalized-1000")
    assert all(block.bbox == [0, 0, 1000, 1000] for block in page.blocks)
    assert result.engine["missing_geometry_blocks"] == []
    assert result.engine["page_reference_kind"] == "physical"
