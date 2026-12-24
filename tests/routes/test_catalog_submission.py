"""ADR-0043 目录提交：catalog 表单字段的校验与上限、幂等指纹、档位把关、路由透传。"""

import hashlib
import io
import json
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from starlette.datastructures import UploadFile

from api.application import extract_admission as admission
from api.application.extract_admission import (
    ExtractSubmission,
    parse_catalog,
    request_fingerprint,
)
from api.dependencies.auth import CurrentUser
from services.extract_service import CATALOG_MAX_BYTES, catalog_error

PDF = b"%PDF-1.4 sniffable"
CATALOG = [{"inst_no": "A01", "name": "浙江大学医学院附属第一医院", "region": "浙江"}]


def _user():
    return CurrentUser(user_id="u", token="t", tenant_id="tenant", role="tenant_admin")


def _upload(name: str = "a.pdf"):
    return UploadFile(file=io.BytesIO(PDF), filename=name)


def _submit(**overrides):
    values = {"user": _user(), "uploads": [_upload()], "template_code": "T1"}
    values.update(overrides)
    return ExtractSubmission(**values)


def _agentic_template(monkeypatch, *, strategy="source_page_routed", target="per_doc",
                      revision_id="rev-1"):
    """已发布的 Agentic 模版 T1；目录提交要能过档位把关并冻结进执行快照。"""
    monkeypatch.setattr(admission.configuration_service, "get_published_extract_configuration_by_code", AsyncMock(
        return_value={"id": "cfg-1", "code": "T1", "status": "published", "current_revision_id": revision_id,
                      "accepts_caller_field_set": True}))
    definition = {
        "target": target, "root_instruction": "整体抽取说明",
        "data_schema": {"type": "object", "properties": {
            "inst_no": {"type": "string", "x-neoflow-catalog-key": "inst_no"}}},
    }
    if strategy is not None:
        definition["extraction_strategy"] = strategy
    monkeypatch.setattr(admission.configuration_service, "get_revision", AsyncMock(return_value={
        "id": revision_id, "definition": definition}))
    monkeypatch.setattr(admission.supabase_service, "list_document_ids_by_content_hash", AsyncMock(return_value=[]))
    monkeypatch.setattr(admission.supabase_service, "has_in_flight_job_for_documents", AsyncMock(return_value=False))
    monkeypatch.setattr(admission, "save_uploaded_document", AsyncMock(
        return_value={"document_id": "doc-1", "file_path": None, "assembled": False}))
    rpc = AsyncMock(return_value={"status": "ok", "job_id": "job-1", "document_id": "doc-1", "reason": None})
    monkeypatch.setattr(admission.supabase_service, "admit_extract_request", rpc)
    return rpc


def _claim(monkeypatch, **response):
    claim = AsyncMock(return_value={"status": "new", "resource_id": None, "different": False, **response})
    release = AsyncMock()
    monkeypatch.setattr(admission.idempotency_service, "claim", claim)
    monkeypatch.setattr(admission.idempotency_service, "release", release)
    return claim, release


# ------------------------------------------------------------- 参数校验与上限


def test_parse_catalog_accepts_valid_records_and_returns_none_when_absent():
    assert parse_catalog(json.dumps(CATALOG)) == CATALOG
    assert parse_catalog(json.dumps(CATALOG, ensure_ascii=False)) == CATALOG
    assert parse_catalog(None) is None
    assert parse_catalog("") is None
    assert parse_catalog("   ") is None


@pytest.mark.parametrize("raw,message", [
    ("not json", "catalog 必须是合法 JSON 数组"),
    ("{}", "catalog 必须是 1–20000 项的 JSON 数组"),
    ("[]", "catalog 必须是 1–20000 项的 JSON 数组"),
    ("[1]", "catalog[0] 必须是对象"),
    ('[{"a": 1}]', "catalog[0].a 的值必须是字符串或 null"),
    ("null", "catalog 必须是 1–20000 项的 JSON 数组"),
])
def test_parse_catalog_rejects_bad_shapes(raw, message):
    with pytest.raises(HTTPException) as exc:
        parse_catalog(raw)
    assert exc.value.status_code == 422
    assert message in exc.value.detail


def test_parse_catalog_rejects_too_many_records():
    raw = json.dumps([{"a": "b"}] * 20001)
    with pytest.raises(HTTPException) as exc:
        parse_catalog(raw)
    assert exc.value.status_code == 422
    assert "最多 20000 项" in exc.value.detail


def test_parse_catalog_rejects_serialized_forms_over_four_mib():
    raw = json.dumps([{"k": "x" * CATALOG_MAX_BYTES}])
    assert len(raw.encode("utf-8")) > CATALOG_MAX_BYTES
    with pytest.raises(HTTPException) as exc:
        parse_catalog(raw)
    assert exc.value.status_code == 422
    assert "4 MiB" in exc.value.detail


def test_catalog_error_also_flags_non_string_keys():
    assert catalog_error([{1: "x"}]) == "catalog[0] 的键必须是字符串"
    assert catalog_error(CATALOG) is None


# --------------------------------------------------------------- 幂等指纹


def test_request_fingerprint_includes_the_raw_catalog():
    base = request_fingerprint("digest", template_code="T1", fields=None, data_schema=None,
                               cite_sources=True)
    raw = json.dumps(CATALOG)
    with_catalog = request_fingerprint("digest", template_code="T1", fields=None, data_schema=None,
                                       cite_sources=True, catalog=raw)
    assert with_catalog != base
    assert with_catalog == hashlib.sha256(f"digest|T1|||catalog={raw}".encode()).hexdigest()
    # 空目录与未提供同指纹：都是「没有目录」。
    assert request_fingerprint("digest", template_code="T1", fields=None, data_schema=None,
                               cite_sources=True, catalog="  ") == base


@pytest.mark.asyncio
async def test_same_key_with_a_different_catalog_is_idempotency_key_reused(monkeypatch):
    _agentic_template(monkeypatch)
    claim, release = _claim(monkeypatch, status="reused", different=True)

    with pytest.raises(HTTPException) as raised:
        await admission.submit_extract(_submit(idempotency_key="k-1", catalog=json.dumps(CATALOG)))

    assert raised.value.status_code == 422
    assert raised.value.code == "IDEMPOTENCY_KEY_REUSED"
    release.assert_not_awaited()


# ------------------------------------------------------------- 档位把关与冻结


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy,target", [
    (None, "per_doc"),                      # 没有档位就是 Normal
    ("full_document", "per_doc"),
    ("source_page_routed", "per_page"),
])
async def test_catalog_on_a_non_agentic_per_doc_configuration_is_rejected(monkeypatch, strategy, target):
    rpc = _agentic_template(monkeypatch, strategy=strategy, target=target)

    with pytest.raises(HTTPException) as raised:
        await admission.submit_extract(_submit(catalog=json.dumps(CATALOG)))

    assert raised.value.status_code == 422
    assert "Agentic" in raised.value.detail
    rpc.assert_not_awaited()


@pytest.mark.asyncio
async def test_catalog_with_a_caller_declaration_is_rejected(monkeypatch):
    # 按次声明执行 Normal 档，目录不能随它生效：即便模板是 Agentic 也拒绝。
    rpc = _agentic_template(monkeypatch)
    declaration = json.dumps({"fields": [{"key": "inst_no", "type": "string"}]})

    with pytest.raises(HTTPException) as raised:
        await admission.submit_extract(_submit(data_schema=declaration, catalog=json.dumps(CATALOG)))

    assert raised.value.status_code == 422
    assert "Agentic" in raised.value.detail
    rpc.assert_not_awaited()


@pytest.mark.asyncio
async def test_catalog_without_a_template_is_rejected_before_registration(monkeypatch):
    monkeypatch.setattr(admission.configuration_service, "get_published_extract_configuration_by_code",
                        AsyncMock(return_value=None))
    register = AsyncMock(side_effect=AssertionError("目录不该登记配置"))
    monkeypatch.setattr(admission, "register_caller_configuration", register)
    monkeypatch.setattr(admission, "save_uploaded_document",
                        AsyncMock(side_effect=AssertionError("目录被拒时不上传")))
    declaration = json.dumps({"fields": [{"key": "inst_no", "type": "string"}]})

    with pytest.raises(HTTPException) as raised:
        await admission.submit_extract(_submit(
            template_code="AUTO_x", data_schema=declaration, catalog=json.dumps(CATALOG)))

    assert raised.value.status_code == 422
    assert "Agentic" in raised.value.detail
    register.assert_not_awaited()


@pytest.mark.asyncio
async def test_catalog_on_an_agentic_template_without_catalog_fields_is_rejected(monkeypatch):
    # 没有目录字段的模版收了目录，只会多出用不上的 lookup 工具和目录规则。
    rpc = _agentic_template(monkeypatch)
    monkeypatch.setattr(admission.configuration_service, "get_revision", AsyncMock(return_value={
        "id": "rev-1", "definition": {
            "target": "per_doc", "root_instruction": "整体抽取说明", "extraction_strategy": "source_page_routed",
            "data_schema": {"type": "object", "properties": {"owner": {"type": "string"}}}}}))

    with pytest.raises(HTTPException) as raised:
        await admission.submit_extract(_submit(catalog=json.dumps(CATALOG)))

    assert raised.value.status_code == 422
    assert "目录字段" in raised.value.detail
    rpc.assert_not_awaited()


@pytest.mark.asyncio
async def test_catalog_on_a_template_with_only_derived_fields_is_accepted(monkeypatch):
    rpc = _agentic_template(monkeypatch)
    monkeypatch.setattr(admission.configuration_service, "get_revision", AsyncMock(return_value={
        "id": "rev-1", "definition": {
            "target": "per_doc", "root_instruction": "整体抽取说明", "extraction_strategy": "source_page_routed",
            "data_schema": {"type": "object", "properties": {
                "match_status": {"type": "string", "x-neoflow-catalog-derived": True}}}}}))

    await admission.submit_extract(_submit(catalog=json.dumps(CATALOG)))

    assert rpc.await_args.args[0]["p_execution_spec"]["catalog"] == CATALOG


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", ["source_page_routed", "agentic_source_page_routed"])
async def test_agentic_template_freezes_the_catalog_into_the_execution_spec(monkeypatch, strategy):
    rpc = _agentic_template(monkeypatch, strategy=strategy)

    admitted = await admission.submit_extract(_submit(catalog=json.dumps(CATALOG)))

    params = rpc.await_args.args[0]
    spec = params["p_execution_spec"]
    assert spec["kind"] == "revision_parse_profile"
    assert spec["catalog"] == CATALOG
    assert (admitted.job_id, admitted.document_id) == ("job-1", "doc-1")
    assert admitted.replayed is False


# ------------------------------------------------------------------ 路由透传


async def _route_user(authorization=None):
    return CurrentUser(user_id="u", token="t", tenant_id="tenant", role="tenant_admin")


@pytest.fixture
def v1_client(monkeypatch):
    from fastapi.testclient import TestClient
    from api.main import app
    from api.routes import public_v1
    from api.dependencies import auth
    from api.application.extract_admission import UploadDigest
    from services.result_service import result_service

    monkeypatch.setattr(auth, "get_current_user", _route_user)
    monkeypatch.setattr(public_v1, "_uploads",
                        AsyncMock(return_value=([_upload()], UploadDigest(combined="digest"))))
    monkeypatch.setattr(result_service, "list_results", AsyncMock(return_value=[]))
    try:
        with TestClient(app) as client:
            yield client, public_v1
    finally:
        app.dependency_overrides.clear()


def test_extract_job_passes_catalog_to_the_admission(v1_client, monkeypatch):
    client, module = v1_client
    admit = AsyncMock(return_value=admission.ExtractAdmission(job_id="job-1"))
    monkeypatch.setattr(module, "submit_extract", admit)
    monkeypatch.setattr(module, "_poll", AsyncMock(return_value={
        "job_id": "job-1", "status": "queued", "stage": "queued", "progress": 0,
        "created_at": None, "updated_at": None, "started_at": None, "finished_at": None,
        "tenant_id": "tenant", "document_ids": ["doc-1"], "error": None,
    }))
    raw = json.dumps(CATALOG)
    response = client.post(
        "/api/v1/extract-jobs",
        files=[
            ("file_urls", (None, "https://example.test/a.pdf")),
            ("template_code", (None, "T1")),
            ("catalog", (None, raw)),
        ],
    )

    assert response.status_code == 202
    submission = admit.await_args.args[0]
    assert submission.catalog == raw
    assert submission.template_code == "T1"


def test_extract_job_rejects_a_malformed_catalog_as_invalid_input(v1_client, monkeypatch):
    client, module = v1_client
    monkeypatch.setattr(module, "_poll", AsyncMock(return_value=None))
    response = client.post(
        "/api/v1/extract-jobs",
        files=[
            ("file_urls", (None, "https://example.test/a.pdf")),
            ("template_code", (None, "T1")),
            ("catalog", (None, "not json")),
        ],
    )

    assert response.status_code == 422
    assert response.headers["content-type"].startswith("application/problem+json")
    assert response.json()["code"] == "INVALID_INPUT"
