"""抽取受理应用服务的边界：幂等键的预留 / 绑定 / 撤销，上传只读一遍，受理未成立时的文档清理。"""

import asyncio
import hashlib
import io
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from starlette.datastructures import UploadFile

from api.application import extract_admission as admission
from api.application.extract_admission import (
    ExtractSubmission,
    UploadDigest,
    digest_uploads,
    request_fingerprint,
)
from api.dependencies.auth import CurrentUser, PlatformContext

PDF = b"%PDF-1.4 sniffable"


def _user(platform=False):
    context = (
        PlatformContext(tenant_id="tenant", application_id="app", application_version_id="v1",
                        invocation_id="invocation-1", caller_id="caller-1", scopes=("extract",))
        if platform else None
    )
    return CurrentUser(user_id="u", token="t", tenant_id="tenant", role="tenant_admin", platform_context=context)


class _Counting:
    """数读取次数的文件对象。"""

    def __init__(self, data):
        self._buffer = io.BytesIO(data)
        self.reads = 0

    def read(self, *args):
        self.reads += 1
        return self._buffer.read(*args)

    def seek(self, *args):
        return self._buffer.seek(*args)


def _counted_upload(data=PDF, name="a.pdf"):
    file = _Counting(data)
    return UploadFile(file=file, filename=name), file


def _submit(**overrides):
    values = {"user": _user(), "uploads": [_counted_upload()[0]], "template_code": "T1"}
    values.update(overrides)
    return ExtractSubmission(**values)


def _published_template(monkeypatch):
    """已发布的模板 T1（只传编码的发布路径）；上传前的在途预检不命中。"""
    monkeypatch.setattr(admission.configuration_service, "get_published_extract_configuration_by_code", AsyncMock(
        return_value={"id": "cfg-1", "code": "T1", "status": "published", "current_revision_id": "rev-1",
                      "accepts_caller_field_set": True}))
    monkeypatch.setattr(admission.configuration_service, "get_revision", AsyncMock(return_value={
        "id": "rev-1", "definition": {"target": "per_doc", "root_instruction": "整体抽取说明",
                                      "data_schema": {"type": "object", "properties": {}}}}))
    monkeypatch.setattr(admission.supabase_service, "list_document_ids_by_content_hash", AsyncMock(return_value=[]))
    monkeypatch.setattr(admission.supabase_service, "has_in_flight_job_for_documents", AsyncMock(return_value=False))


def _claim(monkeypatch, **response):
    claim = AsyncMock(return_value={"status": "new", "resource_id": None, "different": False, **response})
    complete = AsyncMock(side_effect=AssertionError("受理事务绑定幂等键之后不再有第二次写入"))
    release = AsyncMock()
    monkeypatch.setattr(admission.idempotency_service, "claim", claim)
    monkeypatch.setattr(admission.idempotency_service, "complete", complete)
    monkeypatch.setattr(admission.idempotency_service, "release", release)
    return claim, complete, release


def _admitted(monkeypatch, **row):
    """事务受理换成固定答案，返回这个 mock（按 supabase_service.admit_extract_request 的参数检查）。"""
    rpc = AsyncMock(return_value={"status": "ok", "job_id": "job-1", "document_id": "doc-1", "reason": None, **row})
    monkeypatch.setattr(admission.supabase_service, "admit_extract_request", rpc)
    # 受理未成立时的清理走的是带占用检查的删除；默认回"行已删除"，需要别的结局的测试自己覆盖
    monkeypatch.setattr(admission.supabase_service, "delete_document_guarded", AsyncMock(
        return_value={"status": "ok", "file_path": None, "reason": None}))
    return rpc


@pytest.mark.asyncio
async def test_digest_uploads_reads_each_file_once_and_yields_both_hashes():
    first, a = _counted_upload(b"a")
    second, b = _counted_upload(b"bb")
    digest = await digest_uploads([first, second])
    # 与原来公共 v1 给请求指纹算的上传摘要同式：按提交顺序（长度, 内容）连续求 SHA-256
    assert digest.combined == hashlib.sha256(
        (1).to_bytes(8, "big") + b"a" + (2).to_bytes(8, "big") + b"bb").hexdigest()
    assert digest.single_content_hash is None          # 多文件拼装：没有单文件哈希，在途预检豁免
    assert (a.reads, b.reads) == (1, 1)
    assert await first.read() == b"a"                 # 读完回到文件头，入库照常从头上读

    single, s = _counted_upload(PDF)
    digest = await digest_uploads([single])
    assert digest.single_content_hash == hashlib.sha256(PDF).hexdigest()   # 与 documents.content_hash 同值
    assert digest.combined == hashlib.sha256(len(PDF).to_bytes(8, "big") + PDF).hexdigest()
    assert s.reads == 1


def test_request_fingerprint_takes_the_raw_form_values():
    fingerprint = request_fingerprint(
        "digest", template_code=" T1 ", fields=None, data_schema='{"fields":[]}', cite_sources=True)
    assert fingerprint == hashlib.sha256('digest| T1 ||{"fields":[]}'.encode()).hexdigest()
    assert request_fingerprint(
        "digest", template_code=" T1 ", fields=None, data_schema='{"fields":[]}', cite_sources=False,
    ) == hashlib.sha256('digest| T1 ||{"fields":[]}|cite_sources=false'.encode()).hexdigest()


@pytest.mark.asyncio
async def test_admission_hands_the_reserved_key_to_the_transaction_and_never_writes_it_again(monkeypatch):
    _published_template(monkeypatch)
    claim, complete, release = _claim(monkeypatch)
    monkeypatch.setattr(admission, "save_uploaded_document", AsyncMock(
        return_value={"document_id": "doc-1", "file_path": None, "assembled": False}))
    rpc = _admitted(monkeypatch)

    admitted = await admission.submit_extract(_submit(idempotency_key=" k-1 "))

    assert (admitted.job_id, admitted.document_id, admitted.template_code) == ("job-1", "doc-1", "T1")
    assert (admitted.revision_id, admitted.replayed) == ("rev-1", False)
    params = rpc.await_args.args[0]
    # 预留与受理核对的是同一个指纹；占位记录由受理事务绑定，路由侧不再 complete
    assert params["p_idempotency_key"] == "k-1" and params["p_idempotency_owner"] == "tenant:u"
    assert params["p_request_fingerprint"] == claim.await_args.kwargs["fingerprint"]
    assert params["p_idempotency_reserved"] is True
    complete.assert_not_awaited()
    release.assert_not_awaited()


@pytest.mark.asyncio
async def test_platform_caller_owns_the_key_by_caller_id(monkeypatch):
    _published_template(monkeypatch)
    _claim(monkeypatch)
    monkeypatch.setattr(admission, "save_uploaded_document", AsyncMock(return_value={"document_id": "doc-1"}))
    rpc = _admitted(monkeypatch)

    await admission.submit_extract(_submit(user=_user(platform=True), idempotency_key="k-1"))

    params = rpc.await_args.args[0]
    assert params["p_idempotency_owner"] == "caller-1"
    assert params["p_platform_invocation_id"] == "invocation-1"


@pytest.mark.asyncio
@pytest.mark.parametrize("claim_response,status,code", [
    ({"status": "reused", "different": True}, 422, "IDEMPOTENCY_KEY_REUSED"),
    ({"status": "in_use"}, 409, "IDEMPOTENCY_KEY_IN_USE"),
])
async def test_reused_key_is_answered_before_any_lookup_or_upload(monkeypatch, claim_response, status, code):
    lookup = AsyncMock(side_effect=AssertionError("幂等键被拒时不解析模板"))
    monkeypatch.setattr(admission.configuration_service, "get_published_extract_configuration_by_code", lookup)
    save = AsyncMock(side_effect=AssertionError("幂等键被拒时不上传"))
    monkeypatch.setattr(admission, "save_uploaded_document", save)
    _, complete, release = _claim(monkeypatch, **claim_response)

    with pytest.raises(HTTPException) as raised:
        await admission.submit_extract(_submit(idempotency_key="k-1"))

    assert raised.value.status_code == status and raised.value.code == code
    complete.assert_not_awaited()
    release.assert_not_awaited()      # 没有本次预留，也就没有可撤销的东西


@pytest.mark.asyncio
async def test_bound_key_replays_the_original_job_without_uploading_or_touching_the_key(monkeypatch):
    _, complete, release = _claim(monkeypatch, status="reused", resource_id="job-9", different=False)
    save = AsyncMock(side_effect=AssertionError("重放不再上传"))
    monkeypatch.setattr(admission, "save_uploaded_document", save)

    admitted = await admission.submit_extract(_submit(idempotency_key="k-1"))

    assert (admitted.job_id, admitted.replayed) == ("job-9", True)
    save.assert_not_awaited()
    # 那条记录属于原任务：既不重写，也不撤销
    complete.assert_not_awaited()
    release.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("fails_at", ["guard", "template", "in_flight", "upload", "admission"])
async def test_submission_that_does_not_reach_admission_releases_the_reservation(monkeypatch, fails_at):
    _published_template(monkeypatch)
    _, _, release = _claim(monkeypatch)
    save = AsyncMock(return_value={"document_id": "doc-1", "file_path": None})
    monkeypatch.setattr(admission, "save_uploaded_document", save)
    rpc = _admitted(monkeypatch)
    expected = HTTPException(status_code=422, detail="提交没有成立")

    async def guard():
        raise expected

    if fails_at == "template":
        monkeypatch.setattr(admission.configuration_service, "get_published_extract_configuration_by_code",
                            AsyncMock(side_effect=expected))
    elif fails_at == "in_flight":
        monkeypatch.setattr(admission.supabase_service, "has_in_flight_job_for_documents", AsyncMock(return_value=True))
    elif fails_at == "upload":
        save.side_effect = expected
    elif fails_at == "admission":
        rpc.side_effect = RuntimeError("database is unreachable")

    with pytest.raises(HTTPException if fails_at != "admission" else RuntimeError):
        await admission.submit_extract(_submit(idempotency_key="k-1"), request_guard=guard if fails_at == "guard" else None)

    release.assert_awaited_once_with(owner="tenant:u", operation="extract-jobs", key="k-1")


@pytest.mark.asyncio
async def test_request_guard_runs_after_the_reservation_and_its_rejection_releases_it(monkeypatch):
    _published_template(monkeypatch)
    claim, _, release = _claim(monkeypatch)
    save = AsyncMock()
    monkeypatch.setattr(admission, "save_uploaded_document", save)
    seen = []

    async def guard():
        seen.append(claim.await_count)
        raise HTTPException(status_code=422, detail="公共能力不接受内部字段: configuration_id")

    with pytest.raises(HTTPException) as raised:
        await admission.submit_extract(_submit(idempotency_key="k-1"), request_guard=guard)

    assert raised.value.status_code == 422 and seen == [1]
    save.assert_not_awaited()
    release.assert_awaited_once_with(owner="tenant:u", operation="extract-jobs", key="k-1")


@pytest.mark.asyncio
async def test_cancelled_submission_releases_the_reservation(monkeypatch):
    _published_template(monkeypatch)
    _, _, release = _claim(monkeypatch)
    monkeypatch.setattr(admission, "save_uploaded_document", AsyncMock(side_effect=asyncio.CancelledError()))

    with pytest.raises(asyncio.CancelledError):
        await admission.submit_extract(_submit(idempotency_key="k-1"))

    release.assert_awaited_once()


@pytest.mark.asyncio
async def test_release_failure_does_not_mask_the_submission_error(monkeypatch):
    _published_template(monkeypatch)
    _, _, release = _claim(monkeypatch)
    release.side_effect = RuntimeError("database is unreachable")
    monkeypatch.setattr(admission.supabase_service, "has_in_flight_job_for_documents", AsyncMock(return_value=True))
    monkeypatch.setattr(admission, "save_uploaded_document", AsyncMock())

    with pytest.raises(HTTPException) as raised:
        await admission.submit_extract(_submit(idempotency_key="k-1"))

    assert raised.value.status_code == 409 and raised.value.code == "JOB_IN_PROGRESS"


@pytest.mark.asyncio
async def test_rejected_by_in_flight_content_releases_the_key_and_removes_the_fresh_upload(monkeypatch, tmp_path):
    _published_template(monkeypatch)
    _, _, release = _claim(monkeypatch)
    path = tmp_path / "doc.pdf"
    path.write_bytes(PDF)
    monkeypatch.setattr(admission, "save_uploaded_document", AsyncMock(
        return_value={"document_id": "doc-1", "file_path": str(path)}))
    _admitted(monkeypatch, status="conflict", reason="document_in_active_job", job_id=None, document_id=None)
    guarded = AsyncMock(return_value={"status": "ok", "file_path": None, "reason": None})
    monkeypatch.setattr(admission.supabase_service, "delete_document_guarded", guarded)

    with pytest.raises(HTTPException) as raised:
        await admission.submit_extract(_submit(idempotency_key="k-1"))

    assert raised.value.status_code == 409 and raised.value.code == "JOB_IN_PROGRESS"
    guarded.assert_awaited_once_with(document_id="doc-1", requester_id="u", is_admin=True)
    assert not path.exists()
    release.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("guarded_status,document_kept", [("ok", False), ("conflict", True)])
async def test_lost_admission_response_cleans_up_only_a_document_no_job_owns(
    monkeypatch, tmp_path, guarded_status, document_kept
):
    """受理调用出错时事务可能其实已经提交（响应丢失）：文档归那个 Job，不能删。

    清理只走 delete_document_guarded（与受理同一把租户锁）；它回 conflict 就什么都不动。
    """
    _published_template(monkeypatch)
    _, _, release = _claim(monkeypatch)
    path = tmp_path / "doc.pdf"
    path.write_bytes(PDF)
    monkeypatch.setattr(admission, "save_uploaded_document", AsyncMock(
        return_value={"document_id": "doc-1", "file_path": str(path)}))
    _admitted(monkeypatch).side_effect = RuntimeError("response lost")
    guarded = AsyncMock(return_value={"status": guarded_status, "file_path": None, "reason": None})
    monkeypatch.setattr(admission.supabase_service, "delete_document_guarded", guarded)
    unguarded = AsyncMock(side_effect=AssertionError("清理不得绕过占用检查"))
    monkeypatch.setattr(admission.supabase_service, "delete_document", unguarded)

    with pytest.raises(RuntimeError):
        await admission.submit_extract(_submit(idempotency_key="k-1"))

    guarded.assert_awaited_once()
    unguarded.assert_not_awaited()
    assert path.exists() is document_kept
    # release 只删尚未绑定的记录：事务已经提交时键仍指向那个 Job
    release.assert_awaited_once()


@pytest.mark.asyncio
async def test_upload_is_read_once_for_both_hashes_and_not_at_all_when_the_digest_is_given(monkeypatch):
    _published_template(monkeypatch)
    monkeypatch.setattr(admission, "save_uploaded_document", AsyncMock(return_value={"document_id": "doc-1"}))
    _admitted(monkeypatch)
    by_hash = AsyncMock(return_value=[])
    monkeypatch.setattr(admission.supabase_service, "list_document_ids_by_content_hash", by_hash)

    upload, counted = _counted_upload(PDF)
    await admission.submit_extract(_submit(uploads=[upload]))
    # 自己算摘要：读一遍，同时得到指纹摘要和预检用的内容哈希
    assert counted.reads == 1
    assert by_hash.await_args.args == ("tenant", hashlib.sha256(PDF).hexdigest())

    upload, counted = _counted_upload(PDF)
    await admission.submit_extract(_submit(uploads=[upload], digest=UploadDigest("digest", "content-hash")))
    # 调用方已经算过（公共 v1 的 _uploads）：受理不再读文件
    assert counted.reads == 0
    assert by_hash.await_args.args == ("tenant", "content-hash")


@pytest.mark.asyncio
async def test_assembled_submission_skips_the_in_flight_precheck_and_the_dedup_in_the_transaction(monkeypatch):
    _published_template(monkeypatch)
    by_hash = AsyncMock(return_value=[])
    monkeypatch.setattr(admission.supabase_service, "list_document_ids_by_content_hash", by_hash)
    monkeypatch.setattr(admission, "save_uploaded_document", AsyncMock(
        return_value={"document_id": "doc-1", "assembled": True}))
    rpc = _admitted(monkeypatch)

    await admission.submit_extract(_submit(uploads=[_counted_upload(PDF, "a.pdf")[0], _counted_upload(PDF, "b.png")[0]]))

    by_hash.assert_not_awaited()                      # ADR-0013：多文件拼装豁免
    assert rpc.await_args.args[0]["p_dedup_content_hash"] is False


@pytest.mark.asyncio
async def test_upload_without_a_key_never_touches_idempotency_records(monkeypatch):
    _published_template(monkeypatch)
    claim, complete, release = _claim(monkeypatch)
    monkeypatch.setattr(admission, "save_uploaded_document", AsyncMock(
        return_value={"document_id": "doc-1", "assembled": False}))
    rpc = _admitted(monkeypatch)

    admitted = await admission.submit_extract(_submit())

    assert admitted.job_id == "job-1"
    params = rpc.await_args.args[0]
    assert params["p_idempotency_key"] is None and params["p_idempotency_reserved"] is False
    claim.assert_not_awaited()
    complete.assert_not_awaited()
    release.assert_not_awaited()
