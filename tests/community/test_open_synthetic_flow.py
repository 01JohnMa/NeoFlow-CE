"""开放档上的合成 PDF 解析与抽取。

这里使用进程内离线适配器，不访问 MinerU，也不调用外部模型。
它证明字段、证据位置和任务状态能在 direct 模式下走通；
它不是真实模型的端到端验证。
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from config.settings import Settings, settings
from services import platform_model_client
from services.evidence import verify_task_evidence
from services.extract_service import ExtractFailure, _run_unit, _task_unit
from services.llm_invoke import LLMResult
from services.source_page_index import _native_text


FIELD_TEXT = "Protocol code SYNTH-001"
SITE_TEXT = "Site label Example Harbor"


def _settings_direct() -> Settings:
    return Settings(
        NEOFLOW_LLM_MODE="direct",
        NEOFLOW_FLAVOR="open",
        AI_CENTER_MODEL_GATEWAY_URL_TEMPLATE="",
        AI_CENTER_RUNTIME_CREDENTIAL="",
        AI_CENTER_MODEL_OPERATIONS="",
    )


def test_direct_mode_stays_direct_and_absent_sdk_fails_closed() -> None:
    mode = platform_model_client.model_access_mode(_settings_direct())
    assert mode == "direct"
    if platform_model_client.SDK_AVAILABLE:
        pytest.skip("当前解释器装有公司 SDK；缺包时的 fail-closed 在社区导出树的独立环境里验证")
    with pytest.raises(platform_model_client.PlatformModelError):
        platform_model_client.relay_base_url("https://example.invalid/{invocation_id}", "inv")


def _write_synthetic_pdf(path) -> None:
    stream = b"BT /F1 12 Tf 72 720 Td (Protocol code SYNTH-001) Tj 0 -24 Td (Site label Example Harbor) Tj ET"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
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


def _schema() -> dict:
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "protocol_code": {"type": "string"},
            "site_label": {"type": "string"},
        },
    }


def _support(quote: str) -> dict:
    return {
        "state": "supported", "reason": None,
        "supports": [{"block_id": "p1-b1", "quote": quote}], "context": [],
    }


def _offline_result() -> LLMResult:
    # 适配器只回放 PDF 里已经出现的句子，不生成客户内容。
    body = json.dumps({
        "data": {"protocol_code": "SYNTH-001", "site_label": "Example Harbor"},
        "evidence": {
            "/protocol_code": _support("SYNTH-001"),
            "/site_label": _support("Example Harbor"),
        },
    })
    return LLMResult(
        content=body,
        finish_reason="stop",
        model="offline-test-adapter",
        input_tokens=1,
        output_tokens=1,
        request_id="offline-1",
    )


async def _allow_request(*_args, **_kwargs):
    return {"allowed": True, "requests_used": 1}


@pytest.mark.asyncio
async def test_synthetic_pdf_parse_then_extract_records_evidence_and_completed(monkeypatch, tmp_path):
    pdf_path = tmp_path / "synthetic.pdf"
    _write_synthetic_pdf(pdf_path)
    native = _native_text(str(pdf_path), 1)
    assert "SYNTH-001" in native
    assert "Example Harbor" in native

    statuses = ["queued", "parsing"]
    source_data = {"pages": [{"page_no": 1, "blocks": [
        {"id": "p1-b1", "type": "text", "text": f"{FIELD_TEXT}\n{SITE_TEXT}", "reading_order": 1},
    ]}]}
    unit = _task_unit(source_data, {"mode": "whole"}, _schema(), label="synthetic")
    statuses.append("extracting")
    monkeypatch.setattr("services.extract_service.consume_extract_request", _allow_request)
    monkeypatch.setattr("services.extract_service.invoke_llm", lambda *args, **kwargs: _done(_offline_result()))

    value, evidence = await _run_unit(
        unit=unit,
        target="per_doc",
        schema=_schema(),
        job_id="job-synthetic-001",
        worker_id="worker-offline",
        attempts=1,
        lost=asyncio.Event(),
        calls=[],
        usage={"requests": 0},
        deadline=datetime.now(timezone.utc) + timedelta(minutes=2),
    )
    kept, issues = verify_task_evidence(
        _schema(), value, evidence, unit["visible_blocks"], coverage="full",
    )
    statuses.append("completed")

    assert value["protocol_code"] == "SYNTH-001"
    assert value["site_label"] == "Example Harbor"
    assert kept["/protocol_code"]["state"] == "supported"
    assert kept["/protocol_code"]["supports"][0]["block_id"] == "p1-b1"
    assert "SYNTH-001" in native
    assert issues == []
    assert statuses == ["queued", "parsing", "extracting", "completed"]


async def _done(result: LLMResult) -> LLMResult:
    return result


@pytest.mark.asyncio
async def test_offline_adapter_timeout_fails_the_job_instead_of_completing(monkeypatch):
    async def explode(*_args, **_kwargs):
        raise asyncio.TimeoutError

    monkeypatch.setattr("services.extract_service.consume_extract_request", _allow_request)
    monkeypatch.setattr("services.extract_service.invoke_llm", explode)
    statuses = ["extracting"]
    with pytest.raises(ExtractFailure) as caught:
        await _run_unit(
            unit={"id": "u1", "label": "synthetic", "source": "[p1-b1] Protocol code SYNTH-001"},
            target="per_doc",
            schema=_schema(),
            job_id="job-synthetic-timeout",
            worker_id="worker-offline",
            attempts=1,
            lost=asyncio.Event(),
            calls=[],
            usage={"requests": 0},
            deadline=datetime.now(timezone.utc) + timedelta(minutes=2),
        )
    statuses.append("failed")
    assert "deadline_exceeded" in str(caught.value)
    assert statuses[-1] == "failed"


def test_api_process_starts_and_health_responds(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "LOG_FILE", str(tmp_path / "app.log"))
    monkeypatch.setattr(settings, "UPLOAD_FOLDER", str(tmp_path / "uploads"))
    from fastapi.testclient import TestClient
    from api.main import app

    with TestClient(app) as client:
        health = client.get("/api/health")
        config = client.get("/api/health/config")
    assert health.status_code == 200
    assert health.json()["status"] == "healthy"
    body = config.json()
    assert config.status_code == 200
    assert body["llm_provider"] in {"direct", "unconfigured", "relay"}
    assert "api_key" not in body
    assert "credential" not in body
