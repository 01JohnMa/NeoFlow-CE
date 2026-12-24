"""Synthetic inline formula shapes observed in MinerU 4.1.3 Standard output."""

import copy
import json

import pytest

from services.mineru_task_normalizer import (
    MinerUTaskOutputError,
    normalize_task_middle,
    normalize_task_output,
)


def test_new_task_default_uses_standard_tier():
    from config.settings import Settings

    assert Settings.model_fields["MINERU_TASK_TIER"].default == "standard"


def document(content):
    return {
        "schema": "docvortex.middle",
        "schema_version": "2.0",
        "metadata": {"file_suffix": "pdf", "producer": {"version": "4.1.3"}},
        "extensions": {"mineru": {"tier": "standard", "parse_mode": "ocr"}},
        "pages": [{
            "page_idx": 0,
            "blocks": [{"index": 0, "type": "text", "bbox": [0, 0, 1, 1], "content": content}],
        }],
    }


def test_top_level_inline_formula_preserves_text_units_order_and_spaces():
    result = normalize_task_middle(document([
        {"type": "text", "content": "Dose  "},
        {"type": "equation_inline", "content": "75mg/m^{2}"},
        {"type": "text", "content": "  every cycle"},
    ]))
    block = result.pages[0].blocks[0]
    assert block.text == "Dose  $75mg/m^{2}$  every cycle"
    assert block.latex is None
    assert block.source == "ocr"
    assert result.engine["normalizer"] == "docvortex-middle-2.0-v12"
    assert result.engine["provider_file_suffix"] == "pdf"

    from services.extract_service import render_page_source

    assert render_page_source(result.pages[0].to_dict()) == "[p1-b1] Dose  75mg/m^2  every cycle"


def test_nested_inline_formula_preserves_provider_order_and_paragraph_boundary():
    result = normalize_task_middle(document([
        {"type": "text", "content": [
            {"type": "text", "content": "Limit "},
            {"type": "equation_inline", "content": r"\leq 2.5"},
            {"type": "text", "content": [
                {"type": "text", "content": " units; ratio "},
                {"type": "equation_inline", "content": r"\frac{a}{b}"},
            ]},
        ]},
        {"type": "text", "content": "Next paragraph"},
    ]))
    assert result.pages[0].blocks[0].text == (
        "Limit $\\leq 2.5$ units; ratio $\\frac{a}{b}$\nNext paragraph"
    )


def test_ordinary_text_nodes_keep_existing_paragraph_separators():
    result = normalize_task_middle(document([
        {"type": "text", "content": "First paragraph"},
        {"type": "text", "content": "Second paragraph"},
    ]))
    assert result.pages[0].blocks[0].text == "First paragraph\nSecond paragraph"


@pytest.mark.parametrize("suffix", ["docx", "doc", None])
def test_provider_file_suffix_preserves_raw_metadata(suffix):
    data = document([{"type": "text", "content": "Source text"}])
    if suffix is None:
        data["metadata"].pop("file_suffix")
    else:
        data["metadata"]["file_suffix"] = suffix
    assert normalize_task_middle(data).engine["provider_file_suffix"] == suffix


@pytest.mark.parametrize("value", [None, {}, 75])
def test_non_text_inline_equation_is_rejected(value):
    with pytest.raises(MinerUTaskOutputError):
        normalize_task_middle(document([{"type": "equation_inline", "content": value}]))


@pytest.mark.parametrize("value", ["", "   ", []])
def test_blank_inline_equation_is_not_valid_math_and_flags_the_page(value):
    result = normalize_task_middle(document([{"type": "equation_inline", "content": value}]))
    assert "$" not in (result.pages[0].blocks[0].text or "")
    assert result.engine["coverage"]["page_states"] == {"1": "unknown"}


def test_inline_formula_image_does_not_invent_latex():
    result = normalize_task_middle(document([
        {"type": "equation_inline", "content": "", "image_path": "images/formula.png"},
    ]))
    block = result.pages[0].blocks[0]
    assert block.latex is None and "$" not in (block.text or "")
    assert result.engine["artifact_image_refs"] == {"p1-b1": ["images/formula.png"]}
    assert result.engine["coverage"]["page_states"] == {"1": "unknown"}


@pytest.mark.parametrize("nested", [False, True])
def test_unknown_inline_node_keeps_text_and_flags_the_page(nested):
    node = {"type": "unknown_formula", "content": "x"}
    content = [{"type": "text", "content": [node]}] if nested else [node]
    result = normalize_task_middle(document(content))
    assert result.pages[0].blocks[0].text == "x"
    assert any("content kind 'unknown_formula'" in warning for warning in result.warnings)
    assert result.engine["coverage"]["page_states"] == {"1": "unknown"}


@pytest.mark.parametrize("with_image", [False, True])
def test_equation_block_direct_latex_retains_exact_content_and_asset(with_image):
    data = document([])
    block = data["pages"][0]["blocks"][0]
    latex = r"\mathrm{R} = \frac{(140 - a) \times w}{72 \times c}"
    block.update(type="equation", content=latex)
    if with_image:
        block["image_path"] = "images/equation.jpg"
    result = normalize_task_middle(data)
    normalized = result.pages[0].blocks[0]
    assert normalized.type == "equation"
    assert normalized.latex == latex
    assert normalized.text is None
    assert normalized.image_path == ("images/equation.jpg" if with_image else None)
    assert result.engine["image_placeholders"] == []
    if with_image:
        assert result.engine["artifact_image_refs"] == {"p1-b1": ["images/equation.jpg"]}


@pytest.mark.parametrize("empty_content", ["", "  "])
def test_empty_equation_with_image_remains_uninterpreted(empty_content):
    data = document([])
    data["pages"][0]["blocks"][0].update(
        type="equation", content=empty_content, image_path="images/equation.jpg",
    )
    result = normalize_task_middle(data)
    block = result.pages[0].blocks[0]
    assert block.latex is None
    assert block.source == "unknown"
    assert block.confidence is None
    assert "mathematical content has not been interpreted" in block.text


@pytest.mark.parametrize("content", ["", "  ", 42, None, {}])
def test_empty_or_invalid_equation_without_image_is_rejected(content):
    data = document([])
    data["pages"][0]["blocks"][0].update(type="equation", content=content)
    with pytest.raises(MinerUTaskOutputError):
        normalize_task_middle(data)


@pytest.mark.parametrize("kind", ["text", "formula", "unobserved_equation"])
def test_direct_latex_string_is_restricted_to_observed_equation_block(kind):
    data = document([])
    data["pages"][0]["blocks"][0].update(type=kind, content=r"x^{2}")
    with pytest.raises(MinerUTaskOutputError):
        normalize_task_middle(data)


def test_reference_text_preserves_content_order_and_provider_type():
    data = document([
        {"type": "text", "content": "1. Synthetic reference. Journal 2026;1:1."},
        {"type": "text", "content": "Additional reference detail."},
    ])
    data["pages"][0]["blocks"][0]["type"] = "ref_text"
    result = normalize_task_middle(data)
    block = result.pages[0].blocks[0]
    assert block.type == "ref_text"
    assert block.text == "1. Synthetic reference. Journal 2026;1:1.\nAdditional reference detail."
    assert block.id == "p1-b1" and block.reading_order == 1
    assert result.engine["provider_block_types"] == {"ref_text": 1}


FORMULA_BLOCKS = [
    pytest.param(
        {"type": "text", "content": [{"type": "equation_inline", "content": "x^{2}"}]},
        id="inline",
    ),
    pytest.param(
        {"type": "text", "content": [{"type": "text", "content": [
            {"type": "equation_inline", "content": "x^{2}"},
        ]}]},
        id="nested-inline",
    ),
    pytest.param({"type": "equation", "content": "x^{2}"}, id="display"),
    pytest.param(
        {"type": "equation", "content": [{"type": "latex", "content": "x^{2}"}]},
        id="display-latex-node",
    ),
]


@pytest.mark.parametrize("formula_block", FORMULA_BLOCKS)
@pytest.mark.parametrize("tier", ["basic", "standard", "advanced"])
def test_model_tier_formulas_in_txt_document_keep_unknown_block_source(formula_block, tier):
    data = document([])
    data["extensions"]["mineru"].update(tier=tier, parse_mode="txt")
    data["pages"][0]["blocks"][0].update(formula_block)
    result = normalize_task_middle(data)
    block = result.pages[0].blocks[0]
    assert block.source == "unknown"
    assert block.confidence is None
    assert "x^{2}" in (block.text or block.latex)
    assert result.engine["observed_parse_mode"] == "txt"
    assert result.engine["image_placeholders"] == []


@pytest.mark.parametrize("tier,source,confidence", [
    ("flash", "native-text", 1.0), ("basic", "unknown", None),
    ("standard", "unknown", None), ("advanced", "unknown", None),
])
def test_plain_text_confirmation_is_limited_to_flash(tier, source, confidence):
    data = document([{"type": "text", "content": "Price $5; literal x^{2}"}])
    data["extensions"]["mineru"].update(tier=tier, parse_mode="txt")
    block = normalize_task_middle(data, native_text_confirmed=True).pages[0].blocks[0]
    assert (block.source, block.confidence) == (source, confidence)


@pytest.mark.parametrize("formula_block", FORMULA_BLOCKS)
@pytest.mark.parametrize("tier,mode,source,confidence", [
    ("flash", "txt", "native-text", 1.0),
    ("standard", "ocr", "ocr", None),
    ("standard", "vlm", "vlm", None),
])
def test_other_formula_provenance_keeps_existing_behavior(formula_block, tier, mode, source, confidence):
    data = document([])
    data["extensions"]["mineru"].update(tier=tier, parse_mode=mode)
    data["pages"][0]["blocks"][0].update(formula_block)
    block = normalize_task_middle(data, native_text_confirmed=True).pages[0].blocks[0]
    assert (block.source, block.confidence) == (source, confidence)


def complete_document(content, *, mode="txt", tier="standard"):
    data = document(content)
    data["is_full_document"] = True
    data["metadata"]["document"] = {"page_count": 1, "page_count_kind": "physical"}
    data["extensions"]["mineru"].update(tier=tier, parse_mode=mode)
    return data


@pytest.mark.parametrize("tier", ["flash", "basic", "standard", "advanced"])
def test_txt_mode_alone_never_confirms_native_source(tier):
    data = complete_document([{"type": "text", "content": "Readable source text"}], tier=tier)
    result = normalize_task_middle(data)
    assert all((block.source, block.confidence) == ("unknown", None) for block in result.pages[0].blocks)
    assert result.engine["coverage"]["status"] == "complete"
    assert result.engine["coverage"]["page_states"] == {"1": "parsed"}


@pytest.mark.parametrize("confirmed", [False, None, "true", 1])
def test_native_confirmation_requires_explicit_true(confirmed):
    data = complete_document([{"type": "text", "content": "Source text"}], tier="flash")
    block = normalize_task_middle(data, native_text_confirmed=confirmed).pages[0].blocks[0]
    assert (block.source, block.confidence) == ("unknown", None)


def test_native_confirmation_is_limited_to_pdf(tmp_path):
    data = complete_document([{"type": "text", "content": "Native source text"}], tier="flash")
    (tmp_path / "middle_json.json").write_text(json.dumps(data))
    (tmp_path / "markdown.md").write_text("Native source text")
    block = normalize_task_output(str(tmp_path), native_text_confirmed=True).pages[0].blocks[0]
    assert (block.source, block.confidence) == ("native-text", 1.0)
    data["metadata"]["file_suffix"] = "docx"
    block = normalize_task_middle(data, native_text_confirmed=True).pages[0].blocks[0]
    assert (block.source, block.confidence) == ("unknown", None)


def test_mixed_document_global_txt_does_not_certify_scanned_page_source():
    data = complete_document([{"type": "text", "content": "Native text page"}])
    scanned_page = copy.deepcopy(data["pages"][0])
    scanned_page["page_idx"] = 1
    scanned_page["blocks"][0]["content"][0]["content"] = "Recognized scanned page text"
    data["pages"].append(scanned_page)
    data["metadata"]["document"]["page_count"] = 2
    result = normalize_task_middle(data, native_text_confirmed=True)
    assert all((block.source, block.confidence) == ("unknown", None)
               for page in result.pages for block in page.blocks)
    assert result.engine["observed_parse_mode"] == "txt"
    assert result.engine["coverage"]["page_states"] == {"1": "parsed", "2": "parsed"}


@pytest.mark.parametrize("mode", [None, "unsupported", "txt", "ocr", "vlm"])
def test_content_coverage_uses_known_mode_and_body_content(mode):
    data = complete_document([{"type": "text", "content": "Readable content"}], mode=mode)
    result = normalize_task_middle(data)
    expected = "parsed" if mode in {"txt", "ocr", "vlm"} else "unknown"
    assert result.engine["coverage"]["page_states"] == {"1": expected}


@pytest.mark.parametrize("kind,text", [("text", ""), ("text", "  \n "), ("header", "Header only"), ("footer", "Footer only")])
def test_missing_body_text_does_not_claim_content_coverage(kind, text):
    data = complete_document([{"type": "text", "content": text}])
    data["pages"][0]["blocks"][0]["type"] = kind
    assert normalize_task_middle(data).engine["coverage"]["page_states"] == {"1": "unknown"}
