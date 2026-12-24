"""GET /api/jobs/{job_id}/extract-grounding：读时把字段来源映射到页面坐标。"""

from unittest.mock import AsyncMock

from tests.conftest import DOCUMENT_ID, TENANT_ID, USER_ID

JOB = {
    "job_id": "job-1",
    "tenant_id": TENANT_ID,
    "created_by": USER_ID,
    "document_ids": [DOCUMENT_ID],
    "status": "completed",
    "parse_result_id": "res-parse",
}
EXTRACT_ROW = {
    "id": "res-extract",
    "job_id": "job-1",
    "tenant_id": TENANT_ID,
    "data": {"phase": "III期"},
    "engine": {
        "evidence_by_path_format": "json_pointer_task_v1",
        "evidence_by_path": {
            "/phase": {"state": "supported", "reason": None,
                       "supports": [{"page_no": 1, "block_id": "p1-b1", "start": 5, "end": 9}]},
        },
    },
}
PARSE_ROW = {
    "id": "res-parse",
    "job_id": "job-1",
    "tenant_id": TENANT_ID,
    "sample_key": "parse",
    "data": {"pages": [{
        "page_no": 1, "width": 800.0, "height": 1000.0, "coordinate_space": "pixel",
        "blocks": [{"id": "p1-b1", "type": "text", "bbox": [80, 200, 400, 250],
                    "text": "研究分期：III期，多中心", "reading_order": 1}],
    }]},
}


def _patch(monkeypatch, *, job=JOB, rows=(EXTRACT_ROW,), parse_row=PARSE_ROW):
    from api.routes import extract as extract_mod

    monkeypatch.setattr(extract_mod, "get_job", AsyncMock(return_value=job))
    monkeypatch.setattr(
        extract_mod.supabase_service, "get_document",
        AsyncMock(return_value={"id": DOCUMENT_ID, "tenant_id": TENANT_ID, "user_id": USER_ID}),
    )
    monkeypatch.setattr(extract_mod.result_service, "list_results", AsyncMock(return_value=list(rows)))
    get_result = AsyncMock(return_value=parse_row)
    monkeypatch.setattr(extract_mod.result_service, "get_result", get_result)
    return get_result


def test_grounding_joins_evidence_with_parse_geometry(client, monkeypatch):
    get_result = _patch(monkeypatch)
    resp = client.get("/api/jobs/job-1/extract-grounding")
    assert resp.status_code == 200
    body = resp.json()
    assert body["parse_result_id"] == "res-parse"
    grounding = body["grounding"]
    assert grounding["status"] == "available"
    (ref,) = grounding["fields"]["/phase"]["supports"]
    assert ref == {
        "page_no": 1, "block_id": "p1-b1", "block_type": "text",
        "bbox": [0.1, 0.2, 0.5, 0.25], "box_precision": "block", "granularity": "span",
        "start": 5, "end": 9, "text": "III期", "text_truncated": False,
    }
    get_result.assert_awaited_once_with("res-parse")


def test_unknown_job_404(client, monkeypatch):
    _patch(monkeypatch, job=None)
    assert client.get("/api/jobs/job-x/extract-grounding").status_code == 404


def test_other_tenant_job_404(client, monkeypatch):
    _patch(monkeypatch, job={**JOB, "tenant_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", "created_by": "someone"})
    assert client.get("/api/jobs/job-1/extract-grounding").status_code == 404


def test_no_result_404(client, monkeypatch):
    _patch(monkeypatch, rows=())
    assert client.get("/api/jobs/job-1/extract-grounding").status_code == 404


def test_no_evidence_unavailable(client, monkeypatch):
    _patch(monkeypatch, rows=({**EXTRACT_ROW, "engine": {"evidence_dropped": True}},))
    body = client.get("/api/jobs/job-1/extract-grounding").json()
    assert body["grounding"] == {"status": "unavailable", "reason": "evidence_dropped"}


def test_parse_binding_from_another_job_rejected(client, monkeypatch):
    _patch(monkeypatch, parse_row={**PARSE_ROW, "job_id": "job-2"})
    body = client.get("/api/jobs/job-1/extract-grounding").json()
    assert body["grounding"] == {"status": "unavailable", "reason": "parse_binding_invalid"}


def test_parse_binding_from_another_tenant_rejected(client, monkeypatch):
    _patch(monkeypatch, parse_row={**PARSE_ROW, "tenant_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"})
    body = client.get("/api/jobs/job-1/extract-grounding").json()
    assert body["grounding"]["reason"] == "parse_binding_invalid"


def test_missing_binding_unavailable(client, monkeypatch):
    _patch(monkeypatch, job={**JOB, "parse_result_id": None})
    body = client.get("/api/jobs/job-1/extract-grounding").json()
    assert body["grounding"] == {"status": "unavailable", "reason": "parse_binding_missing"}


def _blank_pdf(path, pages=2):
    import pypdfium2 as pdfium

    document = pdfium.PdfDocument.new()
    for _ in range(pages):
        document.new_page(600, 750)
    document.save(str(path))
    document.close()


def _pixel(png_bytes, fx, fy):
    import io

    from PIL import Image

    image = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    return image.getpixel((int(fx * image.width), int(fy * image.height)))


def test_page_render_draws_cited_box(client, monkeypatch, tmp_path):
    from api.routes import extract as extract_mod

    pdf = tmp_path / "doc.pdf"
    _blank_pdf(pdf)
    _patch(monkeypatch)
    monkeypatch.setattr(
        extract_mod.supabase_service, "get_document",
        AsyncMock(return_value={"id": DOCUMENT_ID, "tenant_id": TENANT_ID, "user_id": USER_ID,
                                "file_path": str(pdf)}),
    )
    resp = client.get("/api/jobs/job-1/extract-grounding/pages/1", params={"path": "/phase"})
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/png"
    inside = _pixel(resp.content, 0.3, 0.225)          # centre of bbox [0.1,0.2,0.5,0.25]
    outside = _pixel(resp.content, 0.8, 0.8)
    assert outside == (255, 255, 255)
    assert inside != (255, 255, 255) and inside[2] > inside[0]   # blue-tinted highlight


def test_page_render_other_page_has_no_box(client, monkeypatch, tmp_path):
    from api.routes import extract as extract_mod

    pdf = tmp_path / "doc.pdf"
    _blank_pdf(pdf)
    _patch(monkeypatch)
    monkeypatch.setattr(
        extract_mod.supabase_service, "get_document",
        AsyncMock(return_value={"id": DOCUMENT_ID, "tenant_id": TENANT_ID, "user_id": USER_ID,
                                "file_path": str(pdf)}),
    )
    resp = client.get("/api/jobs/job-1/extract-grounding/pages/2")
    assert resp.status_code == 200
    assert _pixel(resp.content, 0.3, 0.225) == (255, 255, 255)
    assert client.get("/api/jobs/job-1/extract-grounding/pages/9").status_code == 404


def test_page_render_unavailable_grounding_409(client, monkeypatch):
    _patch(monkeypatch, job={**JOB, "parse_result_id": None})
    assert client.get("/api/jobs/job-1/extract-grounding/pages/1").status_code == 409


def test_page_render_docx_has_no_geometry(client, monkeypatch, tmp_path):
    from api.routes import extract as extract_mod

    docx = tmp_path / "doc.docx"
    docx.write_bytes(b"PK")
    _patch(monkeypatch)
    monkeypatch.setattr(
        extract_mod.supabase_service, "get_document",
        AsyncMock(return_value={"id": DOCUMENT_ID, "tenant_id": TENANT_ID, "user_id": USER_ID,
                                "file_path": str(docx)}),
    )
    assert client.get("/api/jobs/job-1/extract-grounding/pages/1").status_code == 409
