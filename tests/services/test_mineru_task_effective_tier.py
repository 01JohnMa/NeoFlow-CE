"""Content-based effective-tier checks against the task API's native contract."""

import copy
import hashlib
import io
import json
from pathlib import Path
import zipfile

import httpx
import pytest

from services.mineru_task_adapter import MinerUTaskApiAdapter, MinerUTaskApiError


FIXTURE = Path(__file__).parents[1] / "fixtures/mineru_task/txt-middle.json"


def docx_bytes():
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr(
            "[Content_Types].xml",
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Override PartName="/word/document.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            '</Types>',
        )
        archive.writestr(
            "word/document.xml",
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            '<w:body><w:p><w:r><w:t>Synthetic document</w:t></w:r></w:p></w:body></w:document>',
        )
    return stream.getvalue()


class NativeScenario:
    def __init__(self, *, suffix="docx", artifact_tier="flash", task_tier="flash", mode="txt", page_numbers=(1,)):
        data = json.loads(FIXTURE.read_text())
        data["metadata"]["file_suffix"] = suffix
        data["extensions"]["mineru"] = {"tier": artifact_tier, "parse_mode": mode}
        template = data["pages"][0]
        data["pages"] = [{**copy.deepcopy(template), "page_idx": number - 1} for number in page_numbers]
        data["metadata"]["document"]["page_count"] = max(page_numbers)
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            archive.writestr("middle_json.json", json.dumps(data))
            archive.writestr("markdown.md", "Synthetic document")
        self.output = stream.getvalue()
        self.task_tier = task_tier
        self.request_body = None
        self.calls = []

    def handle(self, request):
        self.calls.append((request.method, request.url.path))
        if request.method == "POST":
            self.request_body = json.loads(request.content)
            return httpx.Response(202, json={
                "task_id": "job_native", "status": "pending",
                "files": [{"file_id": "file_native", "status": "pending"}],
            })
        if request.url.path.endswith("/content"):
            return httpx.Response(200, content=self.output)
        return httpx.Response(200, json={
            "task_id": "job_native", "status": "completed",
            "files": [{
                "file_id": "file_native", "status": "completed",
                "parse": {"tier": self.task_tier, "parser_version": "4.1.3"},
                "result_url": "http://task.test/v1/files/result_native/content",
            }],
        })


async def parse_content(tmp_path, scenario, content, *, filename="source.docx", method="auto", tier="standard"):
    path = tmp_path / filename
    path.write_bytes(content)
    params = {"tier": tier, "method": method, "poll_interval_seconds": 0}
    original_params = copy.deepcopy(params)
    adapter = MinerUTaskApiAdapter(
        api_key="synthetic-test-secret", base_url="http://task.test",
        transport=httpx.MockTransport(scenario.handle),
    )
    result = await adapter.parse(str(path), params)
    assert params == original_params
    return result


@pytest.mark.asyncio
@pytest.mark.parametrize("filename", ["source.docx", "opaque.upload"])
async def test_native_docx_records_requested_and_effective_tiers(tmp_path, filename):
    content = docx_bytes()
    scenario = NativeScenario()
    result = await parse_content(tmp_path, scenario, content, filename=filename)
    assert scenario.request_body["tier"] == "standard"
    assert result.engine["requested_tier"] == "standard"
    assert result.engine["effective_tier"] == result.engine["tier"] == "flash"
    assert result.engine["source_document_hash"] == hashlib.sha256(content).hexdigest()
    assert scenario.request_body["files"][0]["sha256sum"] == result.engine["source_document_hash"]
    assert result.engine["provider_file_suffix"] == "docx"


@pytest.mark.asyncio
async def test_existing_doc_magic_uses_native_tier_contract(tmp_path):
    from test_document_formats import _doc_bytes
    content = _doc_bytes()
    result = await parse_content(tmp_path, NativeScenario(suffix="doc"), content, filename="source.doc")
    assert result.engine["requested_tier"] == "standard"
    assert result.engine["effective_tier"] == "flash"


@pytest.mark.asyncio
async def test_existing_flash_profile_keeps_missing_format_metadata_compatibility(tmp_path):
    result = await parse_content(tmp_path, NativeScenario(suffix=None), docx_bytes(), tier="flash")
    assert result.engine["requested_tier"] == result.engine["effective_tier"] == "flash"


@pytest.mark.asyncio
@pytest.mark.parametrize("content,suffix", [
    (b"%PDF-1.7 synthetic", "pdf"),
    (b"\x89PNG\r\n\x1a\nsynthetic", "png"),
])
async def test_filename_cannot_enable_native_downgrade(tmp_path, content, suffix):
    with pytest.raises(MinerUTaskApiError, match="tier differs"):
        await parse_content(tmp_path, NativeScenario(suffix=suffix), content, filename="pretend.docx")


@pytest.mark.asyncio
@pytest.mark.parametrize("tier", ["flash", "standard"])
async def test_pdf_rejects_native_suffix_even_when_tier_matches(tmp_path, tier):
    scenario = NativeScenario(artifact_tier=tier, task_tier=tier)
    with pytest.raises(MinerUTaskApiError, match="format"):
        await parse_content(tmp_path, scenario, b"%PDF-1.7 synthetic", tier=tier)


@pytest.mark.asyncio
async def test_docx_flash_rejects_pdf_suffix(tmp_path):
    with pytest.raises(MinerUTaskApiError, match="format"):
        await parse_content(tmp_path, NativeScenario(suffix="pdf"), docx_bytes(), tier="flash")


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["jpg", "jpeg"])
async def test_jpeg_content_accepts_registered_suffix_aliases(tmp_path, suffix):
    scenario = NativeScenario(suffix=suffix, artifact_tier="standard", task_tier="standard", mode="ocr")
    result = await parse_content(tmp_path, scenario, b"\xff\xd8\xffsynthetic", filename="source.jpeg")
    assert result.engine["provider_file_suffix"] == suffix
    assert result.engine["requested_tier"] == result.engine["effective_tier"] == "standard"


@pytest.mark.asyncio
@pytest.mark.parametrize("content,source_format", [
    (b"\x89PNG\r\n\x1a\nsynthetic", "png"),
    (b"\xff\xd8\xffsynthetic", "jpeg"),
])
async def test_image_input_accepts_provider_pdf_representation(tmp_path, content, source_format):
    scenario = NativeScenario(suffix="pdf", artifact_tier="standard", task_tier="standard", mode="ocr")
    result = await parse_content(tmp_path, scenario, content, filename="opaque.upload", method="ocr")
    assert result.engine["source_physical_format"] == source_format
    assert result.engine["provider_file_suffix"] == "pdf"
    assert result.engine["provider_format_conversion"] == "image_to_pdf"
    assert result.engine["source_document_hash"] == hashlib.sha256(content).hexdigest()
    assert all(block.source == "ocr" and block.confidence is None
               for page in result.pages for block in page.blocks)


@pytest.mark.asyncio
async def test_image_pdf_representation_cannot_claim_native_text(tmp_path):
    scenario = NativeScenario(suffix="pdf", artifact_tier="flash", task_tier="flash", mode="txt")
    result = await parse_content(tmp_path, scenario, b"\x89PNG\r\n\x1a\nsynthetic", tier="flash", method="txt")
    assert all(block.source == "unknown" and block.confidence is None
               for page in result.pages for block in page.blocks)


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["docx", "jpeg"])
async def test_image_rejects_unrelated_provider_format(tmp_path, suffix):
    scenario = NativeScenario(suffix=suffix, artifact_tier="standard", task_tier="standard", mode="ocr")
    with pytest.raises(MinerUTaskApiError, match="format"):
        await parse_content(tmp_path, scenario, b"\x89PNG\r\n\x1a\nsynthetic", method="ocr")


@pytest.mark.asyncio
async def test_native_source_rejects_contradictory_provider_format(tmp_path):
    with pytest.raises(MinerUTaskApiError, match="format"):
        await parse_content(tmp_path, NativeScenario(suffix="pdf"), docx_bytes())


@pytest.mark.asyncio
@pytest.mark.parametrize("artifact_tier,task_tier", [("standard", "flash"), ("flash", "standard")])
async def test_native_artifact_and_task_metadata_must_agree(tmp_path, artifact_tier, task_tier):
    scenario = NativeScenario(artifact_tier=artifact_tier, task_tier=task_tier)
    with pytest.raises(MinerUTaskApiError, match="tier differs"):
        await parse_content(tmp_path, scenario, docx_bytes())


@pytest.mark.asyncio
async def test_native_effective_tier_requires_provider_evidence(tmp_path):
    scenario = NativeScenario(artifact_tier=None, task_tier=None)
    with pytest.raises(MinerUTaskApiError, match="did not report native effective tier"):
        await parse_content(tmp_path, scenario, docx_bytes())


@pytest.mark.asyncio
async def test_pdf_requested_tier_and_explicit_mode_stay_strict(tmp_path):
    scenario = NativeScenario(suffix="pdf", artifact_tier="standard", task_tier="standard", mode="ocr")
    result = await parse_content(tmp_path, scenario, b"%PDF-1.7 synthetic", filename="source.pdf", method="ocr")
    assert result.engine["requested_tier"] == result.engine["effective_tier"] == "standard"
    assert result.engine["method"] == "ocr"
    with pytest.raises(MinerUTaskApiError, match="explicit OCR mode"):
        await parse_content(tmp_path, scenario, b"%PDF-1.7 synthetic", filename="source.pdf", method="txt")


@pytest.mark.asyncio
async def test_native_explicit_mode_is_not_silently_reinterpreted(tmp_path):
    with pytest.raises(MinerUTaskApiError, match="explicit OCR mode"):
        await parse_content(tmp_path, NativeScenario(), docx_bytes(), method="ocr")
