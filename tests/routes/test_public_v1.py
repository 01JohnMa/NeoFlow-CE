import hashlib
import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest


async def _user(authorization=None):
    from api.dependencies.auth import CurrentUser

    return CurrentUser(user_id="u", token="t", tenant_id="tenant", role="tenant_admin")


def _job(status="queued"):
    return {
        "job_id": "job-1",
        "status": status,
        "stage": "queued" if status == "queued" else status,
        "progress": 0 if status == "queued" else 100,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "started_at": None,
        "finished_at": None,
        "tenant_id": "tenant",
        "document_ids": ["doc-1"],
        "error": None,
    }


def _upload(name: str = "a.pdf"):
    import io
    from starlette.datastructures import UploadFile

    return UploadFile(file=io.BytesIO(b"%PDF-1.4"), filename=name)


def _digest():
    """_uploads 的返回：一批上传和它一次读出的摘要。"""
    from api.application.extract_admission import UploadDigest

    return UploadDigest(combined="digest", single_content_hash="sha-of-the-file")


def _admission(job_id="job-1", **overrides):
    from api.application.extract_admission import ExtractAdmission

    return ExtractAdmission(job_id=job_id, **overrides)


@pytest.fixture
def v1_client(monkeypatch):
    from fastapi.testclient import TestClient
    from api.main import app
    from api.routes import public_v1
    from api.dependencies import auth
    from services.result_service import result_service

    monkeypatch.setattr(auth, "get_current_user", _user)
    monkeypatch.setattr(public_v1, "_uploads", AsyncMock(return_value=([_upload()], _digest())))
    monkeypatch.setattr(result_service, "list_results", AsyncMock(return_value=[]))
    try:
        with TestClient(app) as client:
            yield client, public_v1
    finally:
        app.dependency_overrides.clear()


def test_create_parse_job_returns_202_location_retry_after(v1_client, monkeypatch):
    client, module = v1_client
    monkeypatch.setattr(module, "_admit_parse", AsyncMock(return_value={"result": {"job_ids": ["job-1"]}, "documents": [{"document_id": "doc-1"}]}))
    monkeypatch.setattr(module, "_poll", AsyncMock(return_value=_job()))
    response = client.post(
        "/api/v1/parse-jobs",
        files=[("file_urls", (None, "https://example.test/a.pdf"))],
    )
    assert response.status_code == 202
    assert response.headers["location"].endswith("/api/v1/parse-jobs/job-1")
    assert response.headers["retry-after"] == "2"


@pytest.mark.parametrize("path", [
    "/api/v1/parse-jobs",
    "/api/v1/parse-batches",
    "/api/v1/extract-jobs",
])
def test_submission_rejects_non_multipart_content_type(v1_client, path):
    client, _ = v1_client
    response = client.post(path, json={})

    assert response.status_code == 415
    assert response.headers["content-type"].startswith("application/problem+json")
    assert response.json()["code"] == "UNSUPPORTED_MEDIA_TYPE"


@pytest.mark.parametrize("path", [
    "/api/v1/parse-jobs",
    "/api/v1/parse-batches",
    "/api/v1/extract-jobs",
])
def test_submission_rejects_malformed_multipart_as_invalid_input(v1_client, path):
    client, _ = v1_client
    response = client.post(
        path,
        content=b"not-a-multipart-body",
        headers={"content-type": "multipart/form-data; boundary=missing"},
    )

    assert response.status_code == 400
    assert response.headers["content-type"].startswith("application/problem+json")
    assert response.json()["code"] == "INVALID_INPUT"


def test_query_wait_returns_completed(v1_client, monkeypatch):
    client, module = v1_client
    monkeypatch.setattr(module, "_poll", AsyncMock(return_value=_job("completed")))
    response = client.get("/api/v1/parse-jobs/job-1", headers={"Prefer": "wait=3"})
    assert response.status_code == 200
    assert response.json()["status"] == "succeeded"
    assert response.json()["usage"] == {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "model_requests": 0}
    assert response.headers["preference-applied"] == "wait=3"


def test_not_succeeded_result_is_problem(v1_client, monkeypatch):
    client, module = v1_client
    monkeypatch.setattr(module, "_poll", AsyncMock(return_value=_job()))
    response = client.get("/api/v1/parse-jobs/job-1/result")
    assert response.status_code == 409
    assert response.headers["content-type"].startswith("application/problem+json")
    assert response.json()["code"] == "JOB_NOT_SUCCEEDED"


def test_platform_identity_without_scope_uses_signed_headers(v1_client, monkeypatch):
    client, module = v1_client
    from api.dependencies import auth
    from config.settings import settings

    identity_headers = {
        "x-ai-center-tenant-id": "raw-tenant",
        "x-ai-center-application-id": "app",
        "x-ai-center-application-version-id": "v1",
        "x-ai-center-invocation-id": "inv",
        "x-ai-center-caller-id": "caller",
    }
    secret = "v1-gateway-secret"
    monkeypatch.setattr(settings, "AI_CENTER_GATEWAY_SHARED_SECRET", secret)
    monkeypatch.setattr(auth, "_canonical_platform_tenant_id", AsyncMock(return_value="tenant"))
    monkeypatch.setattr(module, "_poll", AsyncMock(return_value=_job("completed")))
    monkeypatch.setattr(module, "_parse_result", AsyncMock(return_value={"pages": []}))
    signature = auth.gateway_header_signature(secret, identity_headers)
    response = client.get("/api/v1/parse-jobs/job-1", headers={
        **identity_headers,
        "x-ai-center-gateway-signature": signature,
    })
    assert response.status_code == 200


def test_submission_prefer_wait_returns_200(v1_client, monkeypatch):
    client, module = v1_client
    monkeypatch.setattr(module, "_admit_parse", AsyncMock(return_value={"result": {"job_ids": ["job-1"]}, "documents": [{"document_id": "doc-1"}]}))
    monkeypatch.setattr(module, "_poll", AsyncMock(return_value=_job("completed")))
    monkeypatch.setattr(module, "_parse_result", AsyncMock(return_value={"pages": []}))
    response = client.post(
        "/api/v1/parse-jobs",
        files=[("file_urls", (None, "https://example.test/a.pdf"))],
        headers={"Prefer": "respond-async, wait=3"},
    )
    assert response.status_code == 200
    assert response.headers["preference-applied"] == "respond-async, wait=3"


def test_pagination_default_is_ten(v1_client, monkeypatch):
    client, module = v1_client
    pages = [{"page_no": i, "blocks": []} for i in range(1, 13)]
    monkeypatch.setattr(module, "_poll", AsyncMock(return_value=_job("completed")))
    monkeypatch.setattr(module, "_parse_result", AsyncMock(return_value={"pages": pages}))
    response = client.get("/api/v1/parse-jobs/job-1/result")
    assert response.status_code == 200
    assert len(response.json()["pages"]) == 10
    assert response.json()["next_page_token"]


def test_large_realistic_page_sample_is_below_gateway_limit():
    from api.routes.public_v1 import _fit_page
    sample = [{"page": index, "markdown": "x" * 60_000} for index in range(50)]
    selected = _fit_page(sample, 0, 50, lambda items: {"page_count": 50, "pages": items})
    import json
    assert len(json.dumps({"page_count": 50, "pages": selected}).encode()) < 1_900_000


@pytest.mark.parametrize(
    ("internal", "external"),
    [
        ("queued", "queued"),
        ("pending", "queued"),
        ("processing", "running"),
        ("completed", "succeeded"),
        ("failed", "failed"),
        ("canceled", "canceled"),
    ],
)
def test_status_mapping_is_complete(internal, external):
    from api.contract.v1 import job_status

    assert job_status(internal) == external


def test_failed_job_uses_capability_code_and_generic_detail():
    from api.contract.v1 import job_resource

    job = {**_job("failed"), "error": "internal database traceback", "execution_spec": {"capability": "extract"}}
    error = job_resource(job)["error"]
    assert error == {
        "type": "urn:ai-center:problem:extract_failed",
        "title": "任务失败",
        "status": 500,
        "detail": "抽取失败",
        "code": "EXTRACT_FAILED",
    }


def test_terminal_job_usage_is_integer_valued_and_nonterminal_omits_usage():
    from api.contract.v1 import job_resource

    terminal = _job("failed")
    terminal["usage"] = {"input_tokens": 7, "output_tokens": 3, "model_requests": 2}
    assert job_resource(terminal)["usage"] == {
        "input_tokens": 7, "output_tokens": 3, "total_tokens": 10, "model_requests": 2,
    }
    assert "usage" not in job_resource(_job("queued"))


@pytest.mark.asyncio
async def test_terminal_parse_batch_usage_is_zero(v1_client, monkeypatch):
    _, module = v1_client
    items = [
        _batch_item("33333333-3333-3333-3333-333333333333", "2026-11-20T01:02:00+00:00", "2026-11-20T01:02:00+00:00"),
        _batch_item("44444444-4444-4444-4444-444444444444", "2026-11-20T01:05:00+00:00", "2026-11-20T01:05:00+00:00"),
    ]
    body = await module._batch_resource(_BATCH_ID, items, await _user(), None)
    assert body["usage"] == {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "model_requests": 0}


def test_legacy_engine_usage_prefers_recorded_totals_and_falls_back_to_calls():
    from services.public_v1_read_model import usage_from_engine

    calls = [{"unit": "doc", "input_tokens": 10, "output_tokens": 5},
             {"unit": "task-reread", "input_tokens": 3, "output_tokens": 1}]
    # 0.2.3 及以前：requests 与 calls 条数不一致时总数被置为 null
    assert usage_from_engine({"usage": {"requests": 3, "input_tokens": None, "output_tokens": None, "calls": calls}}) == {
        "input_tokens": 13, "output_tokens": 6, "total_tokens": 19, "model_requests": 2,
    }
    # 总数是整数时以总数为准（calls 明细可能被截断）
    assert usage_from_engine({"usage": {"input_tokens": 100, "output_tokens": 20, "model_requests": 7, "calls": calls}}) == {
        "input_tokens": 100, "output_tokens": 20, "total_tokens": 120, "model_requests": 7,
    }
    assert usage_from_engine(None) == {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "model_requests": 0}


@pytest.mark.parametrize("path", [
    "/api/v1/parse-jobs/does-not-exist",
    "/api/v1/parse-jobs/does-not-exist/result",
    "/api/v1/parse-jobs/does-not-exist/text",
    "/api/v1/extract-jobs/does-not-exist",
    "/api/v1/parse-batches/does-not-exist",
])
def test_unknown_id_format_is_not_found_without_db_lookup(v1_client, monkeypatch, path):
    from api.application import job_queries

    client, module = v1_client
    monkeypatch.setattr(job_queries, "get_job", AsyncMock(side_effect=AssertionError("must not query")))
    monkeypatch.setattr(module.parse_request_service, "get_request", AsyncMock(side_effect=AssertionError("must not query")))
    response = client.get(path)
    assert response.status_code == 404
    assert response.json()["code"] == "JOB_NOT_FOUND"


@pytest.mark.asyncio
async def test_admit_parse_wraps_single_assembled_document(monkeypatch):
    from api.dependencies.auth import CurrentUser
    from api.routes import public_v1 as module

    monkeypatch.setattr(module, "ingest_document_files", AsyncMock(return_value={"document_id": "11111111-1111-1111-1111-111111111111", "file_path": None}))
    admit = AsyncMock(return_value={"status": "accepted", "job_ids": ["22222222-2222-2222-2222-222222222222"]})
    monkeypatch.setattr(module.parse_request_service, "admit", admit)
    user = CurrentUser(user_id="u", token="t", tenant_id="tenant", role="tenant_admin")
    admitted = await module._admit_parse([], "digest", user, key=None, parse_mode=None, language=None, enable_formula=None, enable_table=None, remove_watermark=None, watermark_keywords=None, target_pages=None)
    assert admitted["documents"] == [{"document_id": "11111111-1111-1111-1111-111111111111", "file_path": None}]
    assert admit.await_args.kwargs["document_ids"] == ["11111111-1111-1111-1111-111111111111"]


@pytest.mark.asyncio
async def test_rejected_file_url_is_invalid_input(monkeypatch):
    from fastapi import HTTPException
    from api.dependencies.auth import CurrentUser
    from api.exceptions import ProblemError
    from api.routes import public_v1 as module

    monkeypatch.setattr(module, "fetch_remote_upload", AsyncMock(side_effect=HTTPException(status_code=422, detail="file_url 主机不在允许列表")))
    user = CurrentUser(user_id="u", token="t", tenant_id="tenant", role="tenant_admin")
    with pytest.raises(ProblemError) as raised:
        await module._uploads(None, ["https://not-allowed.example/a.pdf"], user)
    problem = raised.value.problem
    assert raised.value.status_code == 422
    assert problem["code"] == "INVALID_INPUT"
    assert problem["errors"] == {"file_urls": ["file_url 主机不在允许列表"]}


@pytest.mark.asyncio
async def test_uploaded_replay_fingerprint_ignores_new_document_ids(monkeypatch):
    from services.parse_request_service import parse_request_service

    captured = []

    class _Rpc:
        def __init__(self, payload):
            captured.append(payload["p_request_fingerprint"])

        def execute(self):
            return type("R", (), {"data": [{"status": "accepted", "request_id": "r", "job_ids": ["j"]}]})()

    class _Client:
        def rpc(self, name, payload):
            return _Rpc(payload)

    monkeypatch.setattr(parse_request_service, "_get_client", lambda: _Client())
    for document_id in ("11111111-1111-1111-1111-111111111111", "33333333-3333-3333-3333-333333333333"):
        await parse_request_service.admit(
            tenant_id="t", requester_id="u", is_admin=False, document_ids=[document_id], parse_mode=None,
            target_pages=None, idempotency_key="k", request_fingerprint_extra={"file_sha256": "same"},
            fingerprint_document_ids=[],
        )
    assert captured[0] == captured[1]


def test_extract_validation_error_uses_invalid_input(v1_client):
    client, _ = v1_client
    response = client.post(
        "/api/v1/extract-jobs",
        files=[
            ("file_urls", (None, "https://example.test/a.pdf")),
            ("fields", (None, '[{"key": "title", "type": "string"}]')),
            ("data_schema", (None, '{"type": "object", "properties": {}}')),
        ],
    )

    assert response.status_code == 422
    assert response.headers["content-type"].startswith("application/problem+json")
    problem = response.json()
    assert problem["code"] == "INVALID_INPUT"
    assert problem["type"] == "urn:ai-center:problem:invalid_input"


@pytest.mark.asyncio
async def test_coded_http_exception_code_applies_to_v1_only():
    import json
    from starlette.requests import Request
    from api.exceptions import CodedHTTPException
    from api.main import http_exception_handler

    exc = CodedHTTPException(409, "同一文件存在进行中的抽取任务，请等待完成后再提交", code="JOB_IN_PROGRESS", title="任务进行中")

    def request(path):
        return Request({"type": "http", "method": "POST", "path": path, "headers": [], "query_string": b""})

    v1 = json.loads((await http_exception_handler(request("/api/v1/extract-jobs"), exc)).body)
    assert (v1["status"], v1["code"], v1["type"], v1["title"]) == (409, "JOB_IN_PROGRESS", "urn:ai-center:problem:job_in_progress", "任务进行中")
    legacy = json.loads((await http_exception_handler(request("/api/extract"), exc)).body)
    assert legacy["code"] == "HTTP_ERROR"


@pytest.mark.asyncio
async def test_in_flight_duplicate_extract_is_job_in_progress(monkeypatch):
    from fastapi import HTTPException
    from api.application import extract_admission as admission
    from api.dependencies.auth import CurrentUser

    by_hash = AsyncMock(return_value=["doc-1"])
    monkeypatch.setattr(admission.supabase_service, "list_document_ids_by_content_hash", by_hash)
    monkeypatch.setattr(admission.supabase_service, "has_in_flight_job_for_documents", AsyncMock(return_value=True))
    user = CurrentUser(user_id="u", token="t", tenant_id="tenant", role="tenant_admin")
    with pytest.raises(HTTPException) as raised:
        await admission._reject_in_flight_duplicate(user, _digest())
    assert raised.value.status_code == 409
    assert getattr(raised.value, "code", None) == "JOB_IN_PROGRESS"
    # 预检按摘要里的内容哈希查，不再自己读文件
    assert by_hash.await_args.args == ("tenant", "sha-of-the-file")


@pytest.mark.asyncio
async def test_template_code_taken_by_unpublished_config_is_template_conflict(monkeypatch):
    from fastapi import HTTPException
    from api.application import extract_admission as admission
    from api.dependencies.auth import CurrentUser

    monkeypatch.setattr(admission, "register_named_configuration", AsyncMock(return_value=({"status": "draft", "type": "extract"}, None)))
    user = CurrentUser(user_id="u", token="t", tenant_id="tenant", role="tenant_admin")
    with pytest.raises(HTTPException) as raised:
        await admission._register_named_template("CODE_X", '{"fields": [{"key": "title", "type": "string"}]}', user)
    assert raised.value.status_code == 409
    assert getattr(raised.value, "code", None) == "TEMPLATE_CONFLICT"


def test_create_extract_job_reports_registered_template_code(v1_client, monkeypatch):
    client, module = v1_client

    monkeypatch.setattr(module, "submit_extract", AsyncMock(return_value=_admission()))
    monkeypatch.setattr(module, "_poll", AsyncMock(return_value={**_job(), "configuration_id": "cfg-1"}))
    from services.configuration_service import configuration_service
    monkeypatch.setattr(configuration_service, "get_configuration", AsyncMock(return_value={"code": "AUTO_X"}))
    response = client.post(
        "/api/v1/extract-jobs",
        files=[("file_urls", (None, "https://example.test/a.pdf")), ("fields", (None, '[{"key": "title", "type": "string"}]'))],
    )

    assert response.status_code == 202
    assert response.json()["template_code"] == "AUTO_X"


def test_extract_job_passes_cite_sources_to_the_admission(v1_client, monkeypatch):
    client, module = v1_client

    admit = AsyncMock(return_value=_admission())
    monkeypatch.setattr(module, "submit_extract", admit)
    monkeypatch.setattr(module, "_poll", AsyncMock(return_value=_job()))
    response = client.post(
        "/api/v1/extract-jobs",
        files=[
            ("file_urls", (None, "https://example.test/a.pdf")),
            ("fields", (None, '[{"key": "title", "type": "string"}]')),
            ("cite_sources", (None, "false")),
        ],
    )

    assert response.status_code == 202
    submission = admit.await_args.args[0]
    assert submission.cite_sources is False
    # 上传与它一次读出的摘要一起交给受理；幂等键与内部字段守卫也从这里进
    assert submission.digest is module._uploads.return_value[1]
    assert submission.idempotency_key is None
    assert admit.await_args.kwargs["request_guard"] is not None


@pytest.mark.parametrize("cite_sources", [None, "false"])
def test_extract_idempotency_fingerprint_changes_only_when_citation_is_off(
    v1_client, monkeypatch, cite_sources
):
    from api.application import extract_admission as admission

    client, module = v1_client
    monkeypatch.setattr(module, "_poll", AsyncMock(return_value=_job()))
    claim = AsyncMock(return_value={"status": "new", "resource_id": None, "different": False})
    complete = AsyncMock(side_effect=AssertionError("the admission transaction binds the key"))
    release = AsyncMock()
    monkeypatch.setattr(admission.idempotency_service, "claim", claim)
    monkeypatch.setattr(admission.idempotency_service, "complete", complete)
    monkeypatch.setattr(admission.idempotency_service, "release", release)
    # 受理之后的步骤不在本测试范围：自动登记那条路换成固定答案
    monkeypatch.setattr(
        admission, "_admit_automatic_extract",
        AsyncMock(return_value=_admission("job-auto", template_code="AUTO_x")),
    )

    fields = '[{"key": "title", "type": "string"}]'
    files = [("file_urls", (None, "https://example.test/a.pdf")), ("fields", (None, fields))]
    if cite_sources is not None:
        files.append(("cite_sources", (None, cite_sources)))
    response = client.post(
        "/api/v1/extract-jobs", files=files, headers={"Idempotency-Key": "k-1"},
    )

    assert response.status_code == 202
    expected = "digest||" + fields + "|"
    if cite_sources is not None:
        expected += "|cite_sources=false"
    assert claim.await_args.kwargs["fingerprint"] == hashlib.sha256(expected.encode()).hexdigest()
    assert (claim.await_args.kwargs["owner"], claim.await_args.kwargs["key"]) == ("tenant:u", "k-1")
    # 预留由受理事务绑定：之后既不 complete，也不 release
    complete.assert_not_awaited()
    release.assert_not_awaited()


def test_extract_job_with_a_bound_key_replays_the_original_job(v1_client, monkeypatch):
    client, module = v1_client
    from api.application import extract_admission as admission

    poll = AsyncMock(return_value={**_job(), "job_id": "job-9"})
    monkeypatch.setattr(module, "_poll", poll)
    monkeypatch.setattr(admission.idempotency_service, "claim", AsyncMock(
        return_value={"status": "reused", "resource_id": "job-9", "different": False}))
    save = AsyncMock(side_effect=AssertionError("重放不再上传"))
    monkeypatch.setattr(admission, "save_uploaded_document", save)

    response = client.post(
        "/api/v1/extract-jobs",
        files=[("file_urls", (None, "https://example.test/a.pdf")), ("fields", (None, '[{"key":"title"}]'))],
        headers={"Idempotency-Key": "k-1"},
    )

    assert response.status_code == 202
    assert response.headers["location"].endswith("/api/v1/extract-jobs/job-9")
    assert poll.await_args.args[0] == "job-9"
    save.assert_not_awaited()


@pytest.mark.parametrize("claim_response,status,code,title,detail", [
    ({"status": "reused", "resource_id": None, "different": True}, 422, "IDEMPOTENCY_KEY_REUSED",
     "幂等键已使用", "同一幂等键对应了不同请求内容"),
    ({"status": "in_use", "resource_id": None, "different": False}, 409, "IDEMPOTENCY_KEY_IN_USE",
     "资源状态冲突", "同一幂等键的请求正在处理"),
])
def test_extract_job_key_problems_keep_their_v1_shape(v1_client, monkeypatch, claim_response, status, code, title, detail):
    client, _ = v1_client
    from api.application import extract_admission as admission

    monkeypatch.setattr(admission.idempotency_service, "claim", AsyncMock(return_value=claim_response))
    save = AsyncMock(side_effect=AssertionError("幂等键被拒时不上传"))
    monkeypatch.setattr(admission, "save_uploaded_document", save)

    response = client.post(
        "/api/v1/extract-jobs",
        files=[("file_urls", (None, "https://example.test/a.pdf")), ("fields", (None, '[{"key":"title"}]'))],
        headers={"Idempotency-Key": "k-1"},
    )

    assert response.status_code == status
    assert response.headers["content-type"].startswith("application/problem+json")
    assert response.json() == {
        "type": f"urn:ai-center:problem:{code.lower()}", "title": title, "status": status, "detail": detail, "code": code,
    }
    save.assert_not_awaited()


@pytest.mark.parametrize("with_key", [False, True])
def test_extract_job_rejects_internal_selectors_and_releases_a_reserved_key(v1_client, monkeypatch, with_key):
    """内部选择器在预留幂等键之后被拒：错误优先级不变（键的问题在前），被拒时本次预留一并撤销。"""
    client, _ = v1_client
    from api.application import extract_admission as admission

    claim = AsyncMock(return_value={"status": "new", "resource_id": None, "different": False})
    release = AsyncMock()
    monkeypatch.setattr(admission.idempotency_service, "claim", claim)
    monkeypatch.setattr(admission.idempotency_service, "release", release)
    save = AsyncMock(side_effect=AssertionError("入参被拒时不上传"))
    monkeypatch.setattr(admission, "save_uploaded_document", save)
    headers = {"Idempotency-Key": "k-9"} if with_key else {}

    response = client.post(
        "/api/v1/extract-jobs",
        files=[("file_urls", (None, "https://example.test/a.pdf")), ("configuration_id", (None, "cfg-internal"))],
        headers=headers,
    )

    assert response.status_code == 422
    assert response.json()["code"] == "INVALID_INPUT"
    assert response.json()["detail"] == "公共能力不接受内部字段: configuration_id"
    assert claim.await_count == int(with_key)
    assert release.await_count == int(with_key)
    save.assert_not_awaited()


def test_extract_job_without_a_job_id_is_an_internal_error(v1_client, monkeypatch):
    client, module = v1_client

    monkeypatch.setattr(module, "submit_extract", AsyncMock(return_value=_admission(job_id="")))
    response = client.post(
        "/api/v1/extract-jobs",
        files=[("file_urls", (None, "https://example.test/a.pdf")), ("fields", (None, '[{"key":"title"}]'))],
    )

    assert response.status_code == 500
    assert response.json()["code"] == "INTERNAL_ERROR"


_DOC_ID = "11111111-1111-1111-1111-111111111111"
_BATCH_ID = "22222222-2222-2222-2222-222222222222"


def _uploaded_document(monkeypatch, module):
    ingest = AsyncMock(return_value={"document_id": _DOC_ID, "file_path": None})
    delete = AsyncMock()
    monkeypatch.setattr(module, "ingest_document_files", ingest)
    monkeypatch.setattr(module.supabase_service, "delete_document", delete)
    return ingest, delete


def test_parse_job_rejects_unknown_parse_mode_before_storing_files(v1_client, monkeypatch):
    client, module = v1_client
    ingest, _ = _uploaded_document(monkeypatch, module)

    response = client.post("/api/v1/parse-jobs", files=[("file_urls", (None, "https://example.test/a.pdf")), ("parse_mode", (None, "fast"))])

    assert response.status_code == 422
    assert response.json()["code"] == "INVALID_INPUT"
    ingest.assert_not_awaited()


def test_parse_job_rejected_admission_removes_stored_files(v1_client, monkeypatch):
    client, module = v1_client
    _, delete = _uploaded_document(monkeypatch, module)
    monkeypatch.setattr(module.parse_request_service, "admit", AsyncMock(return_value={"status": "limit_exceeded", "request_id": None, "job_ids": None, "reason": "活动任务超过上限"}))

    response = client.post("/api/v1/parse-jobs", files=[("file_urls", (None, "https://example.test/a.pdf"))])

    assert response.status_code == 422
    assert response.json()["code"] == "INVALID_INPUT"
    delete.assert_awaited_once_with(_DOC_ID)


@pytest.mark.parametrize("admitted,status,code", [
    ({"status": "not_found", "reason": "document_not_found"}, 404, "JOB_NOT_FOUND"),
    ({"status": "forbidden", "reason": "document_forbidden"}, 404, "JOB_NOT_FOUND"),
    ({"status": "conflict", "reason": "input_overlaps_active_request"}, 409, "JOB_IN_PROGRESS"),
    ({"status": "invalid", "reason": "unsupported_document"}, 422, "INVALID_INPUT"),
])
def test_parse_batch_document_ids_admission_errors_are_problems(v1_client, monkeypatch, admitted, status, code):
    client, module = v1_client
    monkeypatch.setattr(module.parse_request_service, "admit", AsyncMock(return_value={"request_id": None, "job_ids": None, **admitted}))

    response = client.post("/api/v1/parse-batches", files=[("document_ids", (None, _DOC_ID))])

    assert response.status_code == status
    assert response.headers["content-type"].startswith("application/problem+json")
    assert response.json()["code"] == code


def _batch_row(**overrides):
    return {"request_id": _BATCH_ID, "tenant_id": "tenant", "requester_id": "u", "capability": "parse", "reused_from_request_id": None, "created_at": "2026-11-20T01:00:00+00:00", **overrides}


def _batch_item(job_id, updated_at, finished_at):
    return {"file_name": f"{job_id}.pdf", "document_id": _DOC_ID, "job_id": job_id, "status": "completed", "progress": 100, "error": None, "created_at": "2026-11-20T01:00:00+00:00", "updated_at": updated_at, "finished_at": finished_at}


@pytest.mark.parametrize("row,role", [
    (_batch_row(tenant_id="other-tenant"), "tenant_admin"),
    (_batch_row(requester_id="someone-else"), "user"),
])
def test_get_parse_batch_hides_batches_the_caller_cannot_view(v1_client, monkeypatch, row, role):
    from api.dependencies import auth
    from api.dependencies.auth import CurrentUser

    client, module = v1_client

    async def _member(authorization=None):
        return CurrentUser(user_id="u", token="t", tenant_id="tenant", role=role)

    monkeypatch.setattr(auth, "get_current_user", _member)
    monkeypatch.setattr(module.parse_request_service, "get_request", AsyncMock(return_value=row))
    monkeypatch.setattr(module.parse_request_service, "list_request_items", AsyncMock(return_value=[_batch_item("33333333-3333-3333-3333-333333333333", "2026-11-20T01:02:00+00:00", "2026-11-20T01:02:00+00:00")]))

    response = client.get(f"/api/v1/parse-batches/{_BATCH_ID}")

    assert response.status_code == 404
    assert response.json()["code"] == "JOB_NOT_FOUND"


def test_parse_batch_times_come_from_request_and_jobs(v1_client, monkeypatch):
    client, module = v1_client
    monkeypatch.setattr(module.parse_request_service, "get_request", AsyncMock(return_value=_batch_row()))
    monkeypatch.setattr(module.parse_request_service, "list_request_items", AsyncMock(return_value=[
        _batch_item("33333333-3333-3333-3333-333333333333", "2026-11-20T01:02:00+00:00", "2026-11-20T01:02:00+00:00"),
        _batch_item("44444444-4444-4444-4444-444444444444", "2026-11-20T01:05:00+00:00", "2026-11-20T01:05:00+00:00"),
    ]))

    body = client.get(f"/api/v1/parse-batches/{_BATCH_ID}").json()

    assert body["created_at"] == "2026-11-20T01:00:00Z"
    assert body["updated_at"] == "2026-11-20T01:05:00Z"
    assert body["expires_at"] == "2026-11-27T01:02:00Z"


_STORED_PAGES = [
    {"page_no": 1, "blocks": [{"id": "p1-b1", "type": "text", "text": "项目名称：示例研究", "reading_order": 1}]},
    {"page_no": 2, "blocks": [{"id": "p2-b3", "type": "text", "text": "入选标准：年龄≥18岁。", "reading_order": 1}]},
    {"page_no": 3, "blocks": [{"id": "p3-b1", "type": "text", "text": "整块引用的原文", "reading_order": 1}]},
]
_STORED_EVIDENCE = {
    "/项目名称": {"state": "supported", "reason": None, "supports": [{"page_no": 1, "block_id": "p1-b1", "start": 0, "end": 4}]},
    "/中心": {"state": "no_support", "reason": None},
    "/要求/0": {"state": "supported", "reason": None, "supports": [
        {"page_no": 2, "block_id": "p2-b3", "start": 5, "end": 11},
        {"page_no": 3, "block_id": "p3-b1", "start": 0, "end": 8, "granularity": "block"}]},
    "/适应症": {"state": "unresolved", "reason": "not_read"},
    "/要求": {"state": "unresolved", "reason": "insufficient", "removed_members": 2},
}
_EXPECTED_EVIDENCE = {
    "/项目名称": {"state": "supported", "reason": None, "pages": [1], "quotes": [
        {"page_no": 1, "block_id": "p1-b1", "text": "项目名称", "bbox": None}]},
    "/中心": {"state": "no_support", "reason": None, "pages": [], "quotes": []},
    "/要求/0": {"state": "supported", "reason": None, "pages": [2, 3], "quotes": [
        {"page_no": 2, "block_id": "p2-b3", "text": "年龄≥18岁", "bbox": None},
        {"page_no": 3, "block_id": "p3-b1", "text": "整块引用的原文", "bbox": None}]},
    "/适应症": {"state": "unresolved", "reason": "not_read", "pages": [], "quotes": []},
    "/要求": {"state": "unresolved", "reason": "insufficient", "pages": [], "quotes": [], "removed_members": 2},
}
_STORED_RESULT = {"项目名称": "示例研究", "要求": ["年龄≥18岁"]}


def _stored_extract_results(monkeypatch, module, *, result=_STORED_RESULT, engine=None, pages=_STORED_PAGES,
                            parse_read_fails=False):
    async def list_results(**kwargs):
        if kwargs["sample_key"] == "parse":
            if parse_read_fails:
                raise RuntimeError("database is unreachable")
            return [{"data": {"pages": pages}}]
        return [{"data": result, "engine": engine if engine is not None else {
            "usage": {"input_tokens": 10, "output_tokens": 5, "model_requests": 1}, "evidence_by_path": _STORED_EVIDENCE}}]

    from services.result_service import result_service
    monkeypatch.setattr(module, "_poll", AsyncMock(return_value=_job("completed")))
    monkeypatch.setattr(result_service, "list_results", list_results)


def _body_bytes(body):
    return len(json.dumps(body, ensure_ascii=False).encode("utf-8"))


def _cleared_evidence_body(body):
    cleared = json.loads(json.dumps(body, ensure_ascii=False))
    for entry in (cleared.get("evidence") or {}).values():
        entry["quotes"] = []
    return cleared


def test_get_extract_job_returns_field_evidence_next_to_an_unchanged_result(v1_client, monkeypatch):
    client, module = v1_client
    _stored_extract_results(monkeypatch, module)

    response = client.get("/api/v1/extract-jobs/job-1")

    assert response.status_code == 200
    assert response.json()["result"] == _STORED_RESULT
    assert response.json()["evidence"] == _EXPECTED_EVIDENCE


def test_per_page_extract_job_returns_one_result_per_page_with_page_indexed_evidence(v1_client, monkeypatch):
    client, module = v1_client
    result = [{"项目名称": "示例研究"}, {"要求": ["年龄≥18岁"]}]
    _stored_extract_results(monkeypatch, module, result=result, engine={"evidence_by_path": {
        "/0/项目名称": _STORED_EVIDENCE["/项目名称"], "/1/要求/0": _STORED_EVIDENCE["/要求/0"]}})

    response = client.get("/api/v1/extract-jobs/job-1")

    assert response.status_code == 200
    assert response.json()["result"] == result
    assert set(response.json()["evidence"]) == {"/0/项目名称", "/1/要求/0"}
    assert response.json()["evidence"]["/0/项目名称"] == _EXPECTED_EVIDENCE["/项目名称"]


@pytest.mark.parametrize("engine", [{"evidence_dropped": True}, {"evidence_by_path": {}}, {}])
def test_extract_job_without_stored_evidence_reports_null(v1_client, monkeypatch, engine):
    client, module = v1_client
    _stored_extract_results(monkeypatch, module, engine=engine)

    body = client.get("/api/v1/extract-jobs/job-1").json()

    assert body["result"] == _STORED_RESULT
    assert body["evidence"] is None


def test_extract_job_that_has_not_succeeded_carries_no_evidence(v1_client, monkeypatch):
    client, module = v1_client
    monkeypatch.setattr(module, "_poll", AsyncMock(return_value=_job()))

    assert "evidence" not in client.get("/api/v1/extract-jobs/job-1").json()


def test_evidence_quotes_carry_the_cited_block_box_as_page_fractions(v1_client, monkeypatch):
    client, module = v1_client
    pages = [
        {"page_no": 1, "width": 800, "height": 1000, "coordinate_space": "pixel",
         "blocks": [{"id": "p1-b1", "type": "text", "text": "项目名称：示例研究", "bbox": [80, 100, 400, 150], "reading_order": 1}]},
        {"page_no": 2, "width": 1000, "height": 1000, "coordinate_space": "normalized-1000",
         "blocks": [{"id": "p2-b3", "type": "text", "text": "入选标准：年龄≥18岁。", "bbox": [100, 250, 900, 300], "reading_order": 1}]},
        {"page_no": 3, "width": 0, "height": 0, "coordinate_space": "unavailable",
         "blocks": [{"id": "p3-b1", "type": "text", "text": "整块引用的原文", "bbox": [], "reading_order": 1}]},
    ]
    _stored_extract_results(monkeypatch, module, pages=pages)

    evidence = client.get("/api/v1/extract-jobs/job-1").json()["evidence"]

    assert evidence["/项目名称"]["quotes"] == [{"page_no": 1, "block_id": "p1-b1", "text": "项目名称", "bbox": [0.1, 0.1, 0.5, 0.15]}]
    assert [quote["bbox"] for quote in evidence["/要求/0"]["quotes"]] == [[0.1, 0.25, 0.9, 0.3], None]


@pytest.mark.parametrize(("pages", "parse_read_fails"), [([], False), (None, True)])
def test_evidence_keeps_states_and_pages_when_quotes_cannot_be_cut(v1_client, monkeypatch, pages, parse_read_fails):
    client, module = v1_client
    _stored_extract_results(monkeypatch, module, pages=pages, parse_read_fails=parse_read_fails)

    evidence = client.get("/api/v1/extract-jobs/job-1").json()["evidence"]

    assert evidence["/项目名称"] == {"state": "supported", "reason": None, "pages": [1], "quotes": []}
    assert evidence["/要求/0"]["pages"] == [2, 3] and evidence["/要求/0"]["quotes"] == []
    assert evidence["/要求"]["removed_members"] == 2


def test_create_extract_job_that_finished_within_the_wait_returns_evidence_too(v1_client, monkeypatch):
    client, module = v1_client

    monkeypatch.setattr(module, "submit_extract", AsyncMock(return_value=_admission()))
    _stored_extract_results(monkeypatch, module)

    response = client.post(
        "/api/v1/extract-jobs",
        files=[("file_urls", (None, "https://example.test/a.pdf")), ("fields", (None, '[{"key":"title","type":"string"}]'))],
        headers={"Prefer": "wait=3"},
    )

    assert response.status_code == 200
    assert response.json()["result"] == _STORED_RESULT
    assert response.json()["evidence"] == _EXPECTED_EVIDENCE


def test_get_extract_job_clears_quotes_then_drops_evidence_above_the_gateway_limit(v1_client, monkeypatch):
    client, module = v1_client
    _stored_extract_results(monkeypatch, module)
    monkeypatch.setattr(module, "_MAX_PUBLIC_RESPONSE_BYTES", 10**9)
    original = client.get("/api/v1/extract-jobs/job-1").json()
    assert original["evidence"] == _EXPECTED_EVIDENCE
    cleared = _cleared_evidence_body(original)
    limit = _body_bytes(cleared)
    assert _body_bytes(original) > limit

    monkeypatch.setattr(module, "_MAX_PUBLIC_RESPONSE_BYTES", limit)
    squeezed = client.get("/api/v1/extract-jobs/job-1").json()
    assert squeezed == cleared
    assert squeezed["result"] == _STORED_RESULT
    assert squeezed["evidence"]["/项目名称"]["state"] == "supported"
    assert squeezed["evidence"]["/项目名称"]["pages"] == [1]
    assert squeezed["evidence"]["/要求"]["removed_members"] == 2

    monkeypatch.setattr(module, "_MAX_PUBLIC_RESPONSE_BYTES", limit - 1)
    dropped = client.get("/api/v1/extract-jobs/job-1").json()
    assert dropped["evidence"] is None
    assert dropped["result"] == _STORED_RESULT


def test_create_extract_job_with_wait_applies_the_same_evidence_fit(v1_client, monkeypatch):
    client, module = v1_client

    monkeypatch.setattr(module, "submit_extract", AsyncMock(return_value=_admission()))
    _stored_extract_results(monkeypatch, module)

    def submit():
        return client.post(
            "/api/v1/extract-jobs",
            files=[("file_urls", (None, "https://example.test/a.pdf")),
                   ("fields", (None, '[{"key":"title","type":"string"}]'))],
            headers={"Prefer": "wait=3"},
        )

    monkeypatch.setattr(module, "_MAX_PUBLIC_RESPONSE_BYTES", 10**9)
    original = submit().json()
    assert original["evidence"] == _EXPECTED_EVIDENCE
    cleared = _cleared_evidence_body(original)
    limit = _body_bytes(cleared)
    assert _body_bytes(original) > limit

    monkeypatch.setattr(module, "_MAX_PUBLIC_RESPONSE_BYTES", limit)
    squeezed = submit().json()
    assert squeezed["evidence"] == cleared["evidence"]
    assert squeezed["result"] == _STORED_RESULT
    assert all(entry["quotes"] == [] for entry in squeezed["evidence"].values())

    monkeypatch.setattr(module, "_MAX_PUBLIC_RESPONSE_BYTES", limit - 1)
    dropped = submit().json()
    assert dropped["evidence"] is None
    assert dropped["result"] == _STORED_RESULT


def test_parse_text_is_one_block_per_line_with_block_ids(v1_client, monkeypatch):
    client, module = v1_client
    pages = [
        {"page_no": 1, "blocks": [{"id": "p1-b2", "type": "text", "text": "第二块", "reading_order": 2},
                                  {"id": "p1-b1", "type": "text", "text": "第一块", "reading_order": 1},
                                  {"id": "p1-b3", "type": "header", "text": "页眉", "reading_order": 3}]},
        {"page_no": 2, "blocks": [{"id": "p2-b1", "type": "table", "text": "表",
                                   "table_html": "<table><tr><td>a</td></tr></table>", "reading_order": 1}]},
    ]
    monkeypatch.setattr(module, "_poll", AsyncMock(return_value=_job("completed")))
    monkeypatch.setattr(module, "_parse_result", AsyncMock(return_value={"pages": pages}))

    body = client.get("/api/v1/parse-jobs/job-1/text").json()

    assert body == {"page_count": 2, "pages": [
        {"page": 1, "text": "[p1-b1] 第一块\n[p1-b2] 第二块"},
        {"page": 2, "text": "[p2-b1|table] 表\na"},
    ]}
    assert client.get("/api/v1/parse-jobs/job-1/text?pages=2").json()["pages"] == [{"page": 2, "text": "[p2-b1|table] 表\na"}]


def _dotted(node):
    """把 a.b.c 形式的属性链还原成字符串。"""
    import ast

    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else None
    return None


def _reaches(path):
    """文件里够到别的模块的写法，逐条给出 (来源模块, 名字)。import 语句（含函数内的延迟 import）记绑定名；
    经模块别名取私有名字（`import a.b as jobs` 之后的 `jobs._x`）按别名还原成来源模块。"""
    import ast
    from pathlib import Path

    tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                aliases[alias.asname or alias.name.split(".")[0]] = alias.name
                yield alias.name, alias.asname or alias.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                aliases[alias.asname or alias.name] = node.module or ""
                yield node.module or "", alias.asname or alias.name
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr.startswith("_") and _dotted(node.value):
            root, _, rest = _dotted(node.value).partition(".")
            yield aliases.get(root, root) + (f".{rest}" if rest else ""), node.attr


def _from_route(source):
    return source == "api.routes" or source.startswith("api.routes.")


def _from_engine(source):
    return source == "services.extract_service" or source.startswith("services.extract_service.")


def _source_file(module_name):
    import importlib

    return importlib.import_module(module_name).__file__


def test_public_route_imports_nothing_private_from_other_routes_or_the_engine():
    """公共路由只经合同层与读模型取用实现：不 import 其他路由的私有名字，也不碰抽取引擎的任何名字。"""
    assert [
        reached for reached in _reaches(_source_file("api.routes.public_v1"))
        if (_from_route(reached[0]) and reached[1].startswith("_")) or _from_engine(reached[0])
    ] == []


def test_public_route_submits_extraction_through_the_application_service():
    """抽取受理经应用服务进入：公共路由不再转调抽取路由，应用层也不反向依赖路由。"""
    reached = list(_reaches(_source_file("api.routes.public_v1")))
    assert [item for item in reached if item[0] == "api.routes.extract" or item[0].startswith("api.routes.extract.")] == []
    for module_name in ("api.application.extract_admission", "api.application.job_queries"):
        assert [item for item in _reaches(_source_file(module_name)) if _from_route(item[0])] == []


def test_public_route_no_longer_writes_idempotency_records():
    """幂等键的预留、绑定与撤销都在受理里：受理事务绑定之后，路由不再 complete / release。"""
    from pathlib import Path
    from api.routes import public_v1

    assert not hasattr(public_v1, "idempotency_service")
    source = Path(_source_file("api.routes.public_v1")).read_text(encoding="utf-8")
    assert "idempotency_service" not in source and ".complete(" not in source and ".release(" not in source


def test_contract_and_read_model_stay_out_of_the_transport_layer():
    """合同层不依赖 FastAPI 与路由；读模型不依赖 api 层，抽取引擎那边只许用公开名字。"""
    contract = list(_reaches(_source_file("api.contract.v1")))
    read_model = list(_reaches(_source_file("services.public_v1_read_model")))

    assert [reached for reached in contract
            if reached[0].split(".")[0] in {"fastapi", "starlette"} or _from_route(reached[0])] == []
    assert [reached for reached in read_model if reached[0] == "api" or reached[0].startswith("api.")] == []
    assert [reached for reached in read_model if _from_engine(reached[0]) and reached[1].startswith("_")] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("role", "job", "document", "visible"), [
    ("super_admin", {"tenant_id": "other"}, None, True),
    ("tenant_admin", {"tenant_id": "other"}, None, False),
    ("tenant_admin", {"tenant_id": "tenant", "document_ids": ["doc-1"]}, {"tenant_id": "tenant", "user_id": "someone-else"}, True),
    ("user", {"created_by": "u"}, None, True),
    ("user", {"created_by": "someone-else"}, None, False),
    ("user", {"document_ids": ["doc-1"]}, None, False),
    ("user", {"document_ids": ["doc-1"]}, {"tenant_id": "tenant", "user_id": "someone-else"}, False),
    ("user", {"document_ids": ["doc-1"]}, {"tenant_id": "tenant", "user_id": "u"}, True),
])
async def test_public_job_access_rule(monkeypatch, role, job, document, visible):
    from api.dependencies.auth import CurrentUser
    from services import public_v1_read_model
    from services.public_v1_read_model import can_access_job

    async def get_document(document_id):
        return document

    monkeypatch.setattr(public_v1_read_model.supabase_service, "get_document", get_document)
    user = CurrentUser(user_id="u", token="t", tenant_id="tenant", role=role)
    job = {"job_id": "job-1", "tenant_id": "tenant", "created_by": "someone-else", "document_ids": None, **job}

    assert await can_access_job(job, user) is visible


@pytest.mark.asyncio
async def test_platform_caller_reads_jobs_by_tenant_scope_without_document_lookups(monkeypatch):
    from api.dependencies.auth import CurrentUser, PlatformContext
    from services import public_v1_read_model
    from services.public_v1_read_model import can_access_job, can_view_job

    looked_up = []

    async def get_document(document_id):
        looked_up.append(document_id)
        return {"tenant_id": "tenant", "user_id": "someone-else"}

    monkeypatch.setattr(public_v1_read_model.supabase_service, "get_document", get_document)
    job = {"job_id": "job-1", "tenant_id": "tenant", "created_by": "someone-else", "document_ids": ["doc-1"]}
    platform = PlatformContext(tenant_id="tenant", application_id="app", application_version_id="v1", invocation_id="inv", caller_id="caller")
    caller = CurrentUser(user_id="u", token="t", tenant_id="tenant", role="user", platform_context=platform)
    outsider = CurrentUser(user_id="u", token="t", tenant_id="other-tenant", role="user", platform_context=platform)

    # 同一个调用方：不带平台上下文要逐份查文档归属；带平台上下文按租户范围直接放行。
    assert await can_access_job(job, caller) is False
    assert looked_up == ["doc-1"]
    looked_up.clear()
    assert await can_view_job(job, caller) is True
    assert looked_up == []
    # 平台上下文不跨租户：租户不符时退回任务归属规则，在查文档之前就拒绝。
    assert await can_view_job(job, outsider) is False
    assert looked_up == []


def test_extract_results_are_read_with_the_key_the_engine_writes():
    from api.routes import extract
    from services import extract_service
    from services.public_v1_read_model import EXTRACT_SAMPLE_KEY

    assert {EXTRACT_SAMPLE_KEY, extract.EXTRACT_SAMPLE_KEY, extract_service.EXTRACT_SAMPLE_KEY} == {"extract"}


# ---- 分类与拆分（ADR-0047） ----

_CATEGORIES = json.dumps([{"name": "发票"}, {"name": "合同", "description": "双方签字"}], ensure_ascii=False)
_DOC_UUID = "0b7e4d21-5c3a-4f8e-a9d6-1e2f3a4b5c6d"
_SORTED = {
    "classify": {"category": "发票", "confidence": "high", "reason": "标题", "source_pages": [1],
                 "pages_read": 1, "page_count": 1},
    "split": {"page_count": 1, "omitted_pages": [],
              "segments": [{"category": None, "start_page": 1, "end_page": 1, "confidence": "low"}]},
}


def _sorting_job(kind, status="queued"):
    return {**_job(status), "execution_spec": {"capability": kind, "template": None}}


def _sorting_stubs(monkeypatch, module, kind, *, status="queued", admitted=None):
    """受理、入库、轮询和结果读取都打桩；resolve_rules 按签名返回固定规则。"""
    from services.result_service import result_service

    stubs = {
        "resolve_rules": AsyncMock(return_value=({"categories": []}, None)),
        "admit": AsyncMock(return_value=admitted or {"status": "ok", "job_id": "job-1", "request_id": "r", "reason": None}),
        "ingest": AsyncMock(return_value={"document_id": "doc-new", "file_path": "/nonexistent"}),
        "discard": AsyncMock(),
    }
    monkeypatch.setattr(module.sorting_request_service, "resolve_rules", stubs["resolve_rules"])
    monkeypatch.setattr(module.sorting_request_service, "admit", stubs["admit"])
    monkeypatch.setattr(module, "ingest_document_files", stubs["ingest"])
    monkeypatch.setattr(module, "_discard_documents", stubs["discard"])
    monkeypatch.setattr(module, "_poll", AsyncMock(return_value=_sorting_job(kind, status)))
    rows = [{"data": _SORTED[kind], "engine": {"usage": {"input_tokens": 3, "output_tokens": 1, "model_requests": 1}}}]
    monkeypatch.setattr(result_service, "list_results", AsyncMock(return_value=rows if status == "completed" else []))
    return stubs


def _sorting_form(**fields):
    return [(name, (None, value)) for name, value in fields.items()]


@pytest.mark.parametrize("kind", ["classify", "split"])
def test_sorting_submission_stores_upload_and_returns_202(v1_client, monkeypatch, kind):
    client, module = v1_client
    stubs = _sorting_stubs(monkeypatch, module, kind)

    response = client.post(
        f"/api/v1/{kind}-jobs",
        files=_sorting_form(file_urls="https://example.test/a.pdf", categories=_CATEGORIES),
        headers={"Idempotency-Key": "k1"},
    )

    assert response.status_code == 202, response.text
    assert response.headers["location"] == f"/api/v1/{kind}-jobs/job-1"
    assert response.headers["retry-after"] == "2"
    assert response.json()["document_id"] == "doc-1"
    assert response.json()["template_code"] == ""
    assert "result" not in response.json()
    assert stubs["resolve_rules"].await_args.kwargs["categories"] == json.loads(_CATEGORIES)
    admitted = stubs["admit"].await_args
    assert admitted.args == (kind,)
    assert admitted.kwargs["document_id"] == "doc-new"
    assert admitted.kwargs["idempotency_key"] == "k1"
    assert admitted.kwargs["request_fingerprint_extra"] == {"file_sha256": "digest"}
    stubs["discard"].assert_not_awaited()


@pytest.mark.parametrize(("kind", "option", "value", "expected"), [
    ("classify", "max_pages", "3", 3),
    ("split", "allow_uncategorized", "omit", "omit"),
])
def test_sorting_wait_returns_result_for_an_existing_document(v1_client, monkeypatch, kind, option, value, expected):
    client, module = v1_client
    stubs = _sorting_stubs(monkeypatch, module, kind, status="completed")

    response = client.post(
        f"/api/v1/{kind}-jobs",
        files=_sorting_form(document_id=_DOC_UUID, categories=_CATEGORIES, **{option: value}),
        headers={"Prefer": "wait=3"},
    )

    assert response.status_code == 200, response.text
    assert response.json()["result"] == _SORTED[kind]
    assert response.json()["usage"]["total_tokens"] == 4
    assert stubs["resolve_rules"].await_args.kwargs[option] == expected
    assert stubs["admit"].await_args.kwargs["request_fingerprint_extra"] is None
    stubs["ingest"].assert_not_awaited()


@pytest.mark.parametrize("kind", ["classify", "split"])
def test_sorting_get_returns_the_same_resource(v1_client, monkeypatch, kind):
    client, module = v1_client
    _sorting_stubs(monkeypatch, module, kind, status="completed")
    response = client.get(f"/api/v1/{kind}-jobs/job-1")
    assert response.status_code == 200
    assert response.json()["result"] == _SORTED[kind]


@pytest.mark.parametrize(("kind", "stored"), [("classify", "split"), ("split", "extract"), ("classify", "parse")])
def test_sorting_get_hides_jobs_of_other_capabilities(v1_client, monkeypatch, kind, stored):
    client, module = v1_client
    monkeypatch.setattr(module, "_poll", AsyncMock(return_value=_sorting_job(stored)))
    response = client.get(f"/api/v1/{kind}-jobs/job-1")
    assert response.status_code == 404
    assert response.json()["code"] == "JOB_NOT_FOUND"


@pytest.mark.parametrize(("kind", "code", "detail"), [("classify", "CLASSIFY_FAILED", "分类失败"), ("split", "SPLIT_FAILED", "拆分失败")])
def test_failed_sorting_job_has_its_own_code(v1_client, monkeypatch, kind, code, detail):
    client, module = v1_client
    job = {**_sorting_job(kind, "failed"), "error": "内部细节"}
    monkeypatch.setattr(module, "_poll", AsyncMock(return_value=job))
    error = client.get(f"/api/v1/{kind}-jobs/job-1").json()["error"]
    assert (error["code"], error["detail"]) == (code, detail)


@pytest.mark.parametrize("fields", [
    {"categories": _CATEGORIES},
    {"categories": _CATEGORIES, "document_id": _DOC_UUID, "file_urls": "https://example.test/a.pdf"},
    {"document_id": _DOC_UUID},
    {"document_id": _DOC_UUID, "categories": _CATEGORIES, "template_code": "T"},
    {"document_id": _DOC_UUID, "template_code": "T", "instructions": "x"},
    {"document_id": _DOC_UUID, "categories": "not json"},
    {"document_id": _DOC_UUID, "categories": "[]"},
    {"document_id": _DOC_UUID, "categories": _CATEGORIES, "parse_mode": "turbo"},
    {"document_id": _DOC_UUID, "categories": _CATEGORIES, "tenant_id": "t"},
])
@pytest.mark.parametrize("kind", ["classify", "split"])
def test_sorting_input_rules_are_422(v1_client, monkeypatch, kind, fields):
    client, module = v1_client
    admit = AsyncMock()
    monkeypatch.setattr(module.sorting_request_service, "admit", admit)

    response = client.post(f"/api/v1/{kind}-jobs", files=_sorting_form(**fields))

    assert response.status_code == 422, response.text
    assert response.json()["code"] == "INVALID_INPUT"
    admit.assert_not_awaited()


@pytest.mark.parametrize(("kind", "option", "value"), [
    ("classify", "max_pages", "0"), ("classify", "max_pages", "abc"),
    ("split", "allow_uncategorized", "maybe"),
])
def test_sorting_option_values_are_checked(v1_client, monkeypatch, kind, option, value):
    client, module = v1_client
    admit = AsyncMock()
    monkeypatch.setattr(module.sorting_request_service, "admit", admit)
    response = client.post(f"/api/v1/{kind}-jobs", files=_sorting_form(document_id=_DOC_UUID, categories=_CATEGORIES, **{option: value}))
    assert response.status_code == 422
    admit.assert_not_awaited()


def test_sorting_invalid_rules_leave_no_file_behind(v1_client, monkeypatch):
    client, module = v1_client
    ingest = AsyncMock()
    monkeypatch.setattr(module, "ingest_document_files", ingest)
    response = client.post("/api/v1/split-jobs", files=_sorting_form(file_urls="https://example.test/a.pdf", categories="[]"))
    assert response.status_code == 422
    ingest.assert_not_awaited()


@pytest.mark.parametrize("kind", ["classify", "split"])
def test_sorting_replay_returns_original_job_and_discards_the_new_upload(v1_client, monkeypatch, kind):
    client, module = v1_client
    stubs = _sorting_stubs(monkeypatch, module, kind, admitted={"status": "reused", "job_id": "job-1"})
    response = client.post(f"/api/v1/{kind}-jobs", files=_sorting_form(file_urls="https://example.test/a.pdf", categories=_CATEGORIES))
    assert response.status_code == 202
    assert response.json()["document_id"] == "doc-1"
    stubs["discard"].assert_awaited_once()


@pytest.mark.parametrize(("admitted", "status", "code"), [
    ({"status": "conflict", "reason": "idempotency_key_reused"}, 422, "IDEMPOTENCY_KEY_REUSED"),
    ({"status": "limit_exceeded", "reason": "进行中的任务太多"}, 422, "INVALID_INPUT"),
    ({"status": "not_found", "reason": None}, 404, "JOB_NOT_FOUND"),
])
def test_sorting_refused_admission_discards_the_upload(v1_client, monkeypatch, admitted, status, code):
    client, module = v1_client
    stubs = _sorting_stubs(monkeypatch, module, "split", admitted=admitted)
    response = client.post("/api/v1/split-jobs", files=_sorting_form(file_urls="https://example.test/a.pdf", categories=_CATEGORIES))
    assert (response.status_code, response.json()["code"]) == (status, code)
    stubs["discard"].assert_awaited_once()


@pytest.mark.parametrize("kind", ["classify", "split", "review", "compare"])
def test_results_over_the_gateway_limit_say_so_only_behind_the_platform(v1_client, monkeypatch, kind):
    from services.result_service import result_service

    client, module = v1_client
    monkeypatch.setattr(module, "_poll", AsyncMock(return_value={**_sorting_job(kind, "completed"), "document_ids": ["doc-1"]}))
    monkeypatch.setattr(result_service, "list_results", AsyncMock(return_value=[{"data": {"text": "字" * 700_000}, "engine": {}}]))
    path = f"/api/v1/{kind}-jobs/job-1"
    assert client.get(path).status_code == 200
    monkeypatch.setattr("services.platform_model_client.model_access_mode", lambda: "relay")
    response = client.get(path)
    assert (response.status_code, response.json()["code"]) == (413, "FILE_TOO_LARGE")


def test_sorting_unknown_template_and_document_id_format_are_404(v1_client, monkeypatch):
    client, module = v1_client
    stubs = _sorting_stubs(monkeypatch, module, "classify")
    response = client.post("/api/v1/classify-jobs", files=_sorting_form(document_id="nope", categories=_CATEGORIES))
    assert (response.status_code, response.json()["code"]) == (404, "JOB_NOT_FOUND")
    stubs["admit"].assert_not_awaited()
    stubs["resolve_rules"].side_effect = module.sorting_request_service.SortingRequestError("TEMPLATE_NOT_FOUND", "模板不存在")
    response = client.post("/api/v1/classify-jobs", files=_sorting_form(document_id=_DOC_UUID, template_code="NOPE"))
    assert (response.status_code, response.json()["code"]) == (404, "TEMPLATE_NOT_FOUND")


@pytest.mark.parametrize("path", ["/api/v1/classify-jobs", "/api/v1/split-jobs"])
def test_sorting_submission_requires_multipart(v1_client, path):
    client, _ = v1_client
    response = client.post(path, json={})
    assert (response.status_code, response.json()["code"]) == (415, "UNSUPPORTED_MEDIA_TYPE")
    response = client.post(path, content=b"x", headers={"content-type": "multipart/form-data; boundary=missing"})
    assert (response.status_code, response.json()["code"]) == (400, "INVALID_INPUT")


# ---- 审核 ----

_CHECKS = json.dumps(["金额一致"], ensure_ascii=False)
_DOC_UUID_2 = "1c8f5e32-6d4b-4a9f-b0e7-2f3a4b5c6d7e"
_REVIEWED = {"documents": [], "summary": {}, "checks": []}


def _review_job(status="queued"):
    return {**_job(status), "document_ids": ["doc-1", "doc-2"],
            "execution_spec": {"capability": "review", "template": {"code": "three-way"}}}


def _review_stubs(monkeypatch, module, *, status="queued", admitted=None):
    from services.result_service import result_service

    stubs = {
        "resolve": AsyncMock(return_value=({"checks": []}, None)),
        "admit": AsyncMock(return_value=admitted or {"status": "ok", "job_id": "job-1", "request_id": "r", "reason": None}),
        "ingest": AsyncMock(return_value=[{"document_id": "new-1"}, {"document_id": "new-2"}]),
        "discard": AsyncMock(),
    }
    monkeypatch.setattr(module.review_request_service, "resolve_review_rules", stubs["resolve"])
    monkeypatch.setattr(module.review_request_service, "admit_review", stubs["admit"])
    monkeypatch.setattr(module, "ingest_documents_separately", stubs["ingest"])
    monkeypatch.setattr(module, "_discard_documents", stubs["discard"])
    monkeypatch.setattr(module, "_uploads", AsyncMock(return_value=([_upload(), _upload()], _digest())))
    monkeypatch.setattr(module, "_poll", AsyncMock(return_value=_review_job(status)))
    rows = [{"data": _REVIEWED, "engine": {"usage": {"input_tokens": 3, "output_tokens": 1, "model_requests": 1}}}]
    monkeypatch.setattr(result_service, "list_results", AsyncMock(return_value=rows if status == "completed" else []))
    return stubs


def _two_urls(**fields):
    return [("file_urls", (None, "https://example.test/a.pdf")),
            ("file_urls", (None, "https://example.test/b.pdf")), *_sorting_form(**fields)]


def _two_documents(**fields):
    return [("document_ids", (None, _DOC_UUID)), ("document_ids", (None, _DOC_UUID_2)), *_sorting_form(**fields)]


def test_review_upload_makes_one_document_per_file(v1_client, monkeypatch):
    client, module = v1_client
    stubs = _review_stubs(monkeypatch, module)

    response = client.post(
        "/api/v1/review-jobs",
        files=_two_urls(checks=_CHECKS, labels='[" 订单 ", null]', document_labels='["订单","发票"]'),
        headers={"Idempotency-Key": "k1"},
    )

    assert response.status_code == 202, response.text
    assert response.headers["location"] == "/api/v1/review-jobs/job-1"
    assert response.json()["document_ids"] == ["doc-1", "doc-2"]
    assert response.json()["template_code"] == "three-way"
    assert stubs["resolve"].await_args.kwargs["checks"] == ["金额一致"]
    assert stubs["resolve"].await_args.kwargs["document_labels"] == ["订单", "发票"]
    admitted = stubs["admit"].await_args.kwargs
    assert admitted["documents"] == [{"document_id": "new-1", "label": "订单"}, {"document_id": "new-2", "label": None}]
    assert admitted["request_fingerprint_extra"] == {"file_sha256": "digest"}
    assert admitted["idempotency_key"] == "k1"
    stubs["discard"].assert_not_awaited()


def test_review_of_existing_documents_waits_for_the_result(v1_client, monkeypatch):
    client, module = v1_client
    stubs = _review_stubs(monkeypatch, module, status="completed")

    response = client.post("/api/v1/review-jobs", files=_two_documents(checks=_CHECKS), headers={"Prefer": "wait=3"})

    assert response.status_code == 200, response.text
    assert response.json()["result"] == _REVIEWED
    assert response.json()["usage"]["total_tokens"] == 4
    assert [item["document_id"] for item in stubs["admit"].await_args.kwargs["documents"]] == [_DOC_UUID, _DOC_UUID_2]
    assert stubs["admit"].await_args.kwargs["request_fingerprint_extra"] is None
    stubs["ingest"].assert_not_awaited()
    assert client.get("/api/v1/review-jobs/job-1").json()["result"] == _REVIEWED


@pytest.mark.parametrize(("admitted", "status", "code"), [
    ({"status": "reused", "job_id": "job-1", "reason": "idempotent_replay"}, 202, None),
    ({"status": "limit_exceeded", "reason": "max_active_jobs_per_tenant"}, 422, "INVALID_INPUT"),
    ({"status": "conflict", "reason": "idempotency_key_reused_with_different_request"}, 422, "IDEMPOTENCY_KEY_REUSED"),
])
def test_review_uploads_are_discarded_unless_admitted(v1_client, monkeypatch, admitted, status, code):
    client, module = v1_client
    stubs = _review_stubs(monkeypatch, module, admitted=admitted)
    response = client.post("/api/v1/review-jobs", files=_two_urls(checks=_CHECKS))
    assert response.status_code == status, response.text
    assert response.json().get("code") == code
    assert [item["document_id"] for item in stubs["discard"].await_args.args[0]] == ["new-1", "new-2"]


def test_review_document_of_another_tenant_is_not_found(v1_client, monkeypatch):
    client, module = v1_client
    _review_stubs(monkeypatch, module, admitted={"status": "not_found", "reason": "document_unavailable"})
    response = client.post("/api/v1/review-jobs", files=_two_documents(checks=_CHECKS))
    assert response.status_code == 404
    assert response.json()["code"] == "JOB_NOT_FOUND"


@pytest.mark.parametrize("form", [
    _sorting_form(checks=_CHECKS),
    _two_documents(checks=_CHECKS, file_urls="https://example.test/a.pdf"),
    _two_urls(),
    _two_urls(checks=_CHECKS, template_code="T"),
    _two_urls(checks="not json"),
    _two_urls(checks="[]"),
    _two_urls(template_code="T", instructions="x"),
    _two_urls(template_code="T", document_labels='["订单"]'),
    _two_urls(checks=_CHECKS, document_labels='["订单","订单"]'),
    _two_urls(checks=_CHECKS, labels='["订单"]'),
    _two_urls(checks=_CHECKS, labels='["订单", 1]'),
    _two_urls(checks=_CHECKS, labels=json.dumps(["x" * 51, None])),
    _two_urls(checks=_CHECKS, labels="订单"),
    _two_urls(checks=_CHECKS, parse_mode="turbo"),
    _two_urls(checks=_CHECKS, tenant_id="t"),
    [("document_ids", (None, _DOC_UUID))] * 2 + _sorting_form(checks=_CHECKS),
    [("file_urls", (None, f"https://example.test/{n}.pdf")) for n in range(11)] + _sorting_form(checks=_CHECKS),
])
def test_review_input_is_refused_before_any_file_is_stored(v1_client, monkeypatch, form):
    client, module = v1_client
    ingest, admit, fetch = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(module, "ingest_documents_separately", ingest)
    monkeypatch.setattr(module.review_request_service, "admit_review", admit)
    monkeypatch.setattr(module, "_uploads", fetch)
    response = client.post("/api/v1/review-jobs", files=form)
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "INVALID_INPUT"
    fetch.assert_not_awaited()
    ingest.assert_not_awaited()
    admit.assert_not_awaited()


def test_review_upload_rollback_leaves_nothing_admitted(v1_client, monkeypatch):
    """第二个文件落盘失败：ingest_documents_separately 删掉已建的第一份，且不受理。"""
    from services import document_ingestion

    client, module = v1_client
    stubs = _review_stubs(monkeypatch, module)
    monkeypatch.setattr(module, "ingest_documents_separately", document_ingestion.ingest_documents_separately)
    rule = document_ingestion.resolve_physical_format("a.pdf", b"%PDF-1.4\n")
    monkeypatch.setattr(document_ingestion, "_validate_one", AsyncMock(return_value=("a.pdf", b"%PDF-1.4\n", rule)))
    first = {"document_id": "new-1", "file_path": "/nonexistent"}
    monkeypatch.setattr(document_ingestion, "_persist_document", AsyncMock(side_effect=[first, RuntimeError("disk")]))
    discard = AsyncMock()
    monkeypatch.setattr(document_ingestion, "_discard_document", discard)

    with pytest.raises(RuntimeError):
        client.post("/api/v1/review-jobs", files=_two_urls(checks=_CHECKS))

    discard.assert_awaited_once_with(first)
    stubs["admit"].assert_not_awaited()


@pytest.mark.parametrize("stored", ["classify", "extract"])
def test_review_get_hides_jobs_of_other_capabilities(v1_client, monkeypatch, stored):
    client, module = v1_client
    monkeypatch.setattr(module, "_poll", AsyncMock(return_value=_sorting_job(stored)))
    response = client.get("/api/v1/review-jobs/job-1")
    assert (response.status_code, response.json()["code"]) == (404, "JOB_NOT_FOUND")


def test_failed_review_job_has_its_own_code(v1_client, monkeypatch):
    client, module = v1_client
    monkeypatch.setattr(module, "_poll", AsyncMock(return_value={**_review_job("failed"), "error": "内部细节"}))
    error = client.get("/api/v1/review-jobs/job-1").json()["error"]
    assert (error["code"], error["detail"]) == ("REVIEW_FAILED", "审核失败")


# ---- 比对 ----

def _compare_job_row(status="queued"):
    return {**_job(status), "document_ids": ["doc-1", "doc-2"], "execution_spec": {"capability": "compare"}}


def _compare_stubs(monkeypatch, module, *, status="queued", admitted=None):
    stubs = _review_stubs(monkeypatch, module, status=status, admitted=admitted)
    monkeypatch.setattr(module.review_request_service, "admit_compare", stubs["admit"])
    monkeypatch.setattr(module, "_poll", AsyncMock(return_value=_compare_job_row(status)))
    return stubs


def test_compare_upload_keeps_the_before_after_order(v1_client, monkeypatch):
    client, module = v1_client
    stubs = _compare_stubs(monkeypatch, module)

    response = client.post("/api/v1/compare-jobs", files=_two_urls(), headers={"Idempotency-Key": "k1"})

    assert response.status_code == 202, response.text
    assert response.headers["location"] == "/api/v1/compare-jobs/job-1"
    assert response.json()["document_ids"] == ["doc-1", "doc-2"]
    assert "template_code" not in response.json()
    admitted = stubs["admit"].await_args.kwargs
    assert admitted["documents"] == [{"document_id": "new-1", "label": None}, {"document_id": "new-2", "label": None}]
    assert "rules" not in admitted
    assert admitted["request_fingerprint_extra"] == {"file_sha256": "digest"}
    stubs["discard"].assert_not_awaited()


def test_compare_of_existing_documents_returns_the_result(v1_client, monkeypatch):
    client, module = v1_client
    stubs = _compare_stubs(monkeypatch, module, status="completed")

    response = client.post("/api/v1/compare-jobs", files=_two_documents(), headers={"Prefer": "wait=3"})

    assert response.status_code == 200, response.text
    assert response.json()["result"] == _REVIEWED
    assert [item["document_id"] for item in stubs["admit"].await_args.kwargs["documents"]] == [_DOC_UUID, _DOC_UUID_2]
    stubs["ingest"].assert_not_awaited()
    assert client.get("/api/v1/compare-jobs/job-1").json()["result"] == _REVIEWED


def test_compare_uploads_are_discarded_when_the_task_is_reused(v1_client, monkeypatch):
    client, module = v1_client
    stubs = _compare_stubs(monkeypatch, module, admitted={"status": "reused", "job_id": "job-1", "reason": "x"})
    assert client.post("/api/v1/compare-jobs", files=_two_urls()).status_code == 202
    assert [item["document_id"] for item in stubs["discard"].await_args.args[0]] == ["new-1", "new-2"]


@pytest.mark.parametrize("form", [
    _sorting_form(parse_mode="pipeline"),
    [("document_ids", (None, _DOC_UUID))],
    [("document_ids", (None, _DOC_UUID))] * 2,
    [("file_urls", (None, f"https://example.test/{n}.pdf")) for n in range(3)],
    _two_documents(file_urls="https://example.test/a.pdf"),
    _two_urls(parse_mode="turbo"),
    _two_urls(tenant_id="t"),
])
def test_compare_input_is_refused_before_any_file_is_stored(v1_client, monkeypatch, form):
    client, module = v1_client
    ingest, admit, fetch = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(module, "ingest_documents_separately", ingest)
    monkeypatch.setattr(module.review_request_service, "admit_compare", admit)
    monkeypatch.setattr(module, "_uploads", fetch)
    response = client.post("/api/v1/compare-jobs", files=form)
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "INVALID_INPUT"
    fetch.assert_not_awaited()
    ingest.assert_not_awaited()
    admit.assert_not_awaited()


@pytest.mark.parametrize("path", ["/api/v1/compare-jobs/job-1", "/api/v1/review-jobs/job-1"])
def test_compare_and_review_do_not_show_each_other(v1_client, monkeypatch, path):
    client, module = v1_client
    other = _review_job() if "compare" in path else _compare_job_row()
    monkeypatch.setattr(module, "_poll", AsyncMock(return_value=other))
    response = client.get(path)
    assert (response.status_code, response.json()["code"]) == (404, "JOB_NOT_FOUND")


def test_failed_compare_job_has_its_own_code(v1_client, monkeypatch):
    client, module = v1_client
    monkeypatch.setattr(module, "_poll", AsyncMock(return_value={**_compare_job_row("failed"), "error": "内部细节"}))
    error = client.get("/api/v1/compare-jobs/job-1").json()["error"]
    assert (error["code"], error["detail"]) == ("COMPARE_FAILED", "比对失败")
