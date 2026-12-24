"""Direct AI Center Parse/Extract capability contracts."""

import io
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from starlette.datastructures import UploadFile

from api.dependencies.auth import CurrentUser, require_platform_scope
from api.exceptions import EmptyFileError
from services import document_ingestion
from api.application import extract_admission as admission
from api.application.extract_admission import ExtractAdmission, ExtractSubmission
from api.routes import parse as parse_route
from config.settings import settings
from tests.conftest import TENANT_ID, USER_ID


def _user() -> CurrentUser:
    return CurrentUser(user_id=USER_ID, token="platform", tenant_id=TENANT_ID)


async def _submit(**kwargs):
    """一次直连 Extract 提交，走抽取受理的应用服务；没给调用方就是平台调用。"""
    kwargs.setdefault("user", _platform_user())
    return await admission.submit_extract(ExtractSubmission(**kwargs))


def _upload(name: str = "sample.pdf") -> UploadFile:
    return UploadFile(file=io.BytesIO(b"%PDF-1.4 sniffable"), filename=name, headers={})


class _Request:
    def __init__(self, values=None):
        self.values = values or {}

    async def form(self):
        return self.values




@pytest.mark.asyncio
async def test_direct_extract_selects_published_template_code_and_pins_revision(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(settings, "UPLOAD_FOLDER", str(tmp_path))
    monkeypatch.setattr(document_ingestion.supabase_service, "create_document", AsyncMock())
    monkeypatch.setattr(document_ingestion.supabase_service, "delete_document", AsyncMock())
    monkeypatch.setattr(
        admission.configuration_service,
        "get_published_extract_configuration_by_code",
        AsyncMock(
            return_value={
                "id": "cfg-1",
                "tenant_id": TENANT_ID,
                "code": "inspection_report",
                "type": "extract",
                "status": "published",
                "current_revision_id": "rev-1",
            }
        ),
    )
    monkeypatch.setattr(
        admission.configuration_service,
        "get_revision",
        AsyncMock(
            return_value={
                "id": "rev-1",
                "definition": {
                    "target": "per_doc",
                    "root_instruction": "整体抽取说明",
                    "data_schema": {"type": "object", "description": "整体抽取说明", "properties": {}},
                },
            }
        ),
    )
    _patch_dedup(monkeypatch)
    admit = _patch_admission(monkeypatch, "job-2")

    response = await _submit(uploads=[_upload()], template_code=" inspection_report ", user=_user())

    assert response.template_code == "inspection_report"
    assert response.revision_id == "rev-1"
    assert response.job_id == "job-2"
    admission.configuration_service.get_published_extract_configuration_by_code.assert_awaited_once_with(
        TENANT_ID, "inspection_report"
    )
    admit.assert_awaited_once()
    assert admit.await_args.kwargs["configuration_revision_id"] == "rev-1"


@pytest.mark.asyncio
async def test_private_gateway_context_requires_tenant_and_scope(monkeypatch):
    async def fake_canonical_tenant(raw_tenant_id):
        return TENANT_ID

    monkeypatch.setattr(
        "api.dependencies.auth._canonical_platform_tenant_id", fake_canonical_tenant
    )
    dependency = require_platform_scope("extract")
    user = await dependency(
        tenant_id=TENANT_ID,
        application_id="app-neoflow",
        version_id="version-1",
        invocation_id="invocation-1",
        caller_id=USER_ID,
        raw_scope="extract jobs.read results.read",
    )
    assert user.user_id == USER_ID
    assert user.tenant_id == TENANT_ID

    with pytest.raises(Exception):
        await dependency(
            tenant_id=TENANT_ID,
            application_id="app-neoflow",
            version_id="version-1",
            invocation_id="invocation-1",
            caller_id=USER_ID,
            raw_scope="parse",
        )


@pytest.mark.asyncio
async def test_direct_capabilities_reject_internal_selectors():
    with pytest.raises(HTTPException) as exc:
        await parse_route.reject_forbidden_direct_fields(
            _Request({"configuration_id": "internal", "file": _upload()})
        )
    assert exc.value.status_code == 422


def _platform_user() -> CurrentUser:
    from api.dependencies.auth import PlatformContext

    return CurrentUser(
        user_id=USER_ID,
        token="platform",
        tenant_id=TENANT_ID,
        platform_context=PlatformContext(
            tenant_id=TENANT_ID,
            application_id="app-neoflow",
            application_version_id="version-1",
            invocation_id="invocation-platform-9",
            caller_id="caller-1",
            scopes=("parse", "extract"),
        ),
    )






_PARSE_OPTIONS = {
    "parse_mode": None, "language": None, "enable_formula": None, "enable_table": None,
    "remove_watermark": None, "watermark_keywords": None, "target_pages": None,
}






@pytest.mark.asyncio
async def test_direct_extract_persists_platform_invocation(monkeypatch, tmp_path):
    monkeypatch.setattr(
        admission, "save_uploaded_document", AsyncMock(
            return_value={"document_id": "doc-1", "file_path": str(tmp_path / "f.pdf")}
        )
    )
    _patch_published_configuration(monkeypatch)
    _patch_dedup(monkeypatch)
    monkeypatch.setattr(document_ingestion.supabase_service, "create_document", AsyncMock())
    admit = _patch_admission(monkeypatch, "job-9")

    await _submit(uploads=[_upload()], template_code="T1", data_schema=None, user=_platform_user())

    admit.assert_awaited_once()
    kwargs = admit.await_args.kwargs
    assert kwargs["platform_invocation_id"] == "invocation-platform-9"
    assert kwargs["configuration_id"] == "cfg-1"
    assert kwargs["configuration_revision_id"] == "rev-1"
    assert kwargs["execution_spec"]["context_policy"] == "task-context-v2"


_DECLARATION = (
    '{"fields": ['
    '{"key": "project_name", "label": "项目名称", "type": "string"},'
    '{"key": "blinding_method", "label": "盲法", "type": "enum", "options": ["开放", "双盲"]}'
    "]}"
)

_ROOT_INSTRUCTION = "整体抽取说明：仅依据原文抽取下列字段；原文无依据的字段整体省略。"


def _configuration(**overrides):
    base = {
        "id": "cfg-1",
        "code": "T1",
        "status": "published",
        "current_revision_id": "rev-1",
        "accepts_caller_field_set": True,
    }
    base.update(overrides)
    return base


def _revision(**overrides):
    base = {
        "id": "rev-1",
        "definition": {
            "target": "per_doc",
            "root_instruction": _ROOT_INSTRUCTION,
            "data_schema": {
                "type": "object",
                "description": _ROOT_INSTRUCTION,
                "properties": {},
            },
        },
    }
    base.update(overrides)
    return base


def _patch_published_configuration(
    monkeypatch, configuration=None, revision=None
):
    monkeypatch.setattr(
        admission.configuration_service,
        "get_published_extract_configuration_by_code",
        AsyncMock(return_value=configuration or _configuration()),
    )
    monkeypatch.setattr(
        admission.configuration_service,
        "get_revision",
        AsyncMock(return_value=revision or _revision()),
    )


def _patch_dedup(monkeypatch, document_ids=None, in_flight=False):
    monkeypatch.setattr(
        document_ingestion.supabase_service,
        "list_document_ids_by_content_hash",
        AsyncMock(return_value=document_ids or []),
    )
    monkeypatch.setattr(
        document_ingestion.supabase_service,
        "has_in_flight_job_for_documents",
        AsyncMock(return_value=in_flight),
    )


def _patch_admission(monkeypatch, job_id="job-1"):
    """把上传之后的事务受理（admit_extract_job）换成"已受理"的固定答案，返回这个 mock。"""
    admit = AsyncMock(return_value={"status": "ok", "job_id": job_id, "document_id": "doc-admitted", "reason": None})
    monkeypatch.setattr(admission, "admit_extract_job", admit)
    return admit


def _patch_upload(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "UPLOAD_FOLDER", str(tmp_path))
    monkeypatch.setattr(document_ingestion.supabase_service, "create_document", AsyncMock())
    monkeypatch.setattr(document_ingestion.supabase_service, "delete_document", AsyncMock())


@pytest.mark.asyncio
async def test_direct_extract_accepts_data_schema_freezing_execution_spec(
    monkeypatch, tmp_path
):
    _patch_upload(monkeypatch, tmp_path)
    _patch_published_configuration(monkeypatch)
    _patch_dedup(monkeypatch)
    admit = _patch_admission(monkeypatch, "job-3")

    response = await _submit(uploads=[_upload()], template_code="T1", data_schema=_DECLARATION, user=_platform_user())

    kwargs = admit.await_args.kwargs
    assert kwargs["configuration_revision_id"] is None
    assert kwargs["configuration_id"] == "cfg-1"
    assert kwargs["platform_invocation_id"] == "invocation-platform-9"
    params = kwargs["execution_spec"]["effective_params"]
    properties = params["data_schema"]["properties"]
    assert set(properties) == {"project_name", "blinding_method"}
    assert properties["blinding_method"]["enum"] == ["开放", "双盲"]
    assert params["data_schema"]["description"] == _ROOT_INSTRUCTION

    assert response.job_id == "job-3"
    assert response.template_code == "T1"
    assert response.revision_id is None
    document_ingestion.supabase_service.create_document.assert_awaited_once()
    persisted = document_ingestion.supabase_service.create_document.await_args.args[0]
    assert persisted["content_hash"]


@pytest.mark.asyncio
async def test_direct_extract_rejects_override_when_switch_off(monkeypatch):
    """开关关 + 带 data_schema → 422；覆盖是显式授权，不是默认能力。"""
    save = AsyncMock()
    monkeypatch.setattr(admission, "save_uploaded_document", save)
    _patch_published_configuration(
        monkeypatch, configuration=_configuration(accepts_caller_field_set=False)
    )
    with pytest.raises(HTTPException) as exc:
        await _submit(uploads=[_upload()], template_code="T1", data_schema=_DECLARATION, user=_platform_user())
    assert exc.value.status_code == 422
    save.assert_not_awaited()


@pytest.mark.asyncio
async def test_direct_extract_requires_fields_when_template_omitted(monkeypatch):
    """首次抽取字段仍必填；仅取消模板必填，不能接受空任务。"""
    save = AsyncMock()
    monkeypatch.setattr(admission, "save_uploaded_document", save)
    for kwargs in (
        {"template_code": None, "data_schema": None},
    ):
        with pytest.raises(HTTPException) as exc:
            await _submit(uploads=[_upload()], user=_platform_user(), **kwargs)
        assert exc.value.status_code == 422
    save.assert_not_awaited()


@pytest.mark.asyncio
async def test_direct_extract_requires_exactly_one_of_files_and_file_url(monkeypatch):
    save = AsyncMock()
    monkeypatch.setattr(admission, "save_uploaded_document", save)
    for kwargs in (
        {"uploads": (), "file_url": None},
        {"uploads": [_upload()], "file_url": "https://files.example/a.pdf"},
    ):
        with pytest.raises(HTTPException) as exc:
            await _submit(template_code="T1", data_schema=None, user=_platform_user(), **kwargs)
        assert exc.value.status_code == 422
    save.assert_not_awaited()


@pytest.mark.asyncio
async def test_direct_extract_file_url_ingests_downloaded_file(monkeypatch, tmp_path):
    downloaded = _upload("remote.pdf")
    fetch = AsyncMock(return_value=downloaded)
    monkeypatch.setattr(admission, "fetch_remote_upload", fetch)
    save = AsyncMock(return_value={"document_id": "doc-1", "file_path": str(tmp_path / "f.pdf")})
    monkeypatch.setattr(admission, "save_uploaded_document", save)
    _patch_published_configuration(monkeypatch)
    _patch_dedup(monkeypatch)
    _patch_admission(monkeypatch, "job-7")

    response = await _submit(
        template_code="T1",
        data_schema=None,
        file_url=" https://files.example/a.pdf ",
        user=_platform_user(),
    )

    fetch.assert_awaited_once_with("https://files.example/a.pdf")
    assert save.await_args.args[0] == [downloaded]
    assert response.job_id == "job-7"


@pytest.mark.asyncio
async def test_direct_extract_unknown_code_rejected_before_upload(monkeypatch):
    save = AsyncMock()
    monkeypatch.setattr(admission, "save_uploaded_document", save)
    monkeypatch.setattr(
        admission.configuration_service,
        "get_published_extract_configuration_by_code",
        AsyncMock(return_value=None),
    )
    with pytest.raises(HTTPException) as exc:
        await _submit(uploads=[_upload()], template_code="T1", data_schema=None, user=_platform_user())
    assert exc.value.status_code == 422
    save.assert_not_awaited()


@pytest.mark.asyncio
async def test_direct_extract_invalid_declaration_rejected_before_upload(monkeypatch):
    save = AsyncMock()
    monkeypatch.setattr(admission, "save_uploaded_document", save)
    _patch_published_configuration(monkeypatch)
    for bad in ('{"fields": [{"key": "a", "type": "text"}]}', 'not-json', '{"fields": [], "scene": "x"}'):
        with pytest.raises(HTTPException) as exc:
            await _submit(uploads=[_upload()], template_code="T1", data_schema=bad, user=_platform_user())
        assert exc.value.status_code == 422
    save.assert_not_awaited()


@pytest.mark.asyncio
async def test_direct_extract_rejects_override_for_per_page_template(monkeypatch):
    """per_page 模版的按页口径总纲不得流入 per_doc 覆盖分支（ADR-0015）。"""
    save = AsyncMock()
    monkeypatch.setattr(admission, "save_uploaded_document", save)
    _patch_published_configuration(
        monkeypatch, revision=_revision(**{"definition": {
            "target": "per_page",
            "root_instruction": _ROOT_INSTRUCTION,
            "data_schema": {"type": "object", "description": _ROOT_INSTRUCTION, "properties": {}},
        }})
    )
    with pytest.raises(HTTPException) as exc:
        await _submit(uploads=[_upload()], template_code="T1", data_schema=_DECLARATION, user=_platform_user())
    assert exc.value.status_code == 422
    save.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("definition", [
    {"target": "per_doc", "data_schema": {"type": "object", "properties": {}}},
    {"target": "per_doc", "data_schema": {
        "type": "object", "description": "旧格式只有烘焙 description", "properties": {},
    }},
])
async def test_direct_extract_rejects_configuration_without_root_instruction(
    monkeypatch, definition
):
    """整体抽取说明缺失 → 准入期 422；不认旧格式 description（ADR-0015 无兼容口径）。"""
    save = AsyncMock()
    monkeypatch.setattr(admission, "save_uploaded_document", save)
    _patch_published_configuration(
        monkeypatch, revision=_revision(**{"definition": definition})
    )
    for data_schema in (None, _DECLARATION):
        with pytest.raises(HTTPException) as exc:
            await _submit(uploads=[_upload()], template_code="T1", data_schema=data_schema, user=_platform_user())
        assert exc.value.status_code == 422
    save.assert_not_awaited()


@pytest.mark.asyncio
async def test_direct_extract_rejects_in_flight_duplicate(monkeypatch):
    _patch_published_configuration(monkeypatch)
    _patch_dedup(monkeypatch, document_ids=["doc-old"], in_flight=True)
    save = AsyncMock()
    monkeypatch.setattr(admission, "save_uploaded_document", save)
    with pytest.raises(HTTPException) as exc:
        await _submit(uploads=[_upload()], template_code="T1", data_schema=_DECLARATION, user=_platform_user())
    assert exc.value.status_code == 409
    save.assert_not_awaited()


@pytest.mark.asyncio
async def test_direct_extract_rejects_in_flight_duplicate_on_template_path(monkeypatch):
    """在途去重是端点级契约行为（409）：纯模版路径同样受守卫（ADR-0015）。"""
    _patch_published_configuration(monkeypatch)
    _patch_dedup(monkeypatch, document_ids=["doc-old"], in_flight=True)
    save = AsyncMock()
    monkeypatch.setattr(admission, "save_uploaded_document", save)
    with pytest.raises(HTTPException) as exc:
        await _submit(uploads=[_upload()], template_code="T1", data_schema=None, user=_platform_user())
    assert exc.value.status_code == 409
    save.assert_not_awaited()


@pytest.mark.asyncio
async def test_direct_extract_allows_resubmission_after_terminal(monkeypatch, tmp_path):
    """上次已终态（去重未命中）时放行重交。"""
    _patch_upload(monkeypatch, tmp_path)
    _patch_published_configuration(monkeypatch)
    _patch_dedup(monkeypatch, document_ids=["doc-old"], in_flight=False)
    admit = _patch_admission(monkeypatch, "job-4")

    response = await _submit(uploads=[_upload()], template_code="T1", data_schema=_DECLARATION, user=_platform_user())
    assert response.job_id == "job-4"
    admit.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["1", "unknown"])
async def test_explicit_field_rule_is_frozen_or_rejected_before_ingestion(monkeypatch, tmp_path, version):
    import json
    _patch_upload(monkeypatch, tmp_path)
    _patch_published_configuration(monkeypatch)
    _patch_dedup(monkeypatch)
    admit = _patch_admission(monkeypatch, "rule-job")
    declaration = json.dumps({"fields":[{"key":"note","type":"string","rule_ref":{"id":"text.full_content","version":version}}]})
    if version == "unknown":
        with pytest.raises(HTTPException) as error:
            await _submit(uploads=[_upload()], template_code="T1", data_schema=declaration, user=_platform_user())
        assert error.value.status_code == 422
        assert "未知字段规则或版本" in error.value.detail
        admit.assert_not_awaited()
        document_ingestion.supabase_service.create_document.assert_not_awaited()
        return
    response = await _submit(uploads=[_upload()], template_code="T1", data_schema=declaration, user=_platform_user())
    assert response.job_id == "rule-job"
    schema = admit.await_args.kwargs["execution_spec"]["effective_params"]["data_schema"]
    assert schema["properties"]["note"]["x-neoflow-field-rule"]["version"] == "1"
    assert "不得概括删减" in schema["properties"]["note"]["description"]



@pytest.mark.asyncio
async def test_automatic_reuse_preserves_declared_scope_and_root_version(monkeypatch,tmp_path):
    import json
    from services.caller_contract import prepare_contract
    stored=prepare_contract(['code'],document_kind='protocol')
    _patch_published_configuration(monkeypatch)
    monkeypatch.setattr(admission,'load_registered_contract',AsyncMock(return_value=stored))
    admit=AsyncMock(return_value=ExtractAdmission(job_id='job-auto'));monkeypatch.setattr(admission,'_admit_automatic_extract',admit)
    await _submit(uploads=[_upload()], template_code='AUTO_test', user=_platform_user())
    payload=json.loads(admit.await_args.args[0])
    assert payload['document_kind']=='protocol' and 'root_instruction' not in payload
    assert prepare_contract(**payload)['caller_contract_hash']==stored['caller_contract_hash']


@pytest.mark.asyncio
async def test_approved_selector_free_fallback_does_not_change_legacy(monkeypatch,tmp_path):
    import json
    _patch_upload(monkeypatch,tmp_path);_patch_published_configuration(monkeypatch);_patch_dedup(monkeypatch)
    monkeypatch.setattr(admission,'load_approved_catalog',AsyncMock(return_value={'version':'empty','entries':[]}))
    admit=_patch_admission(monkeypatch,'job')
    declaration={'fields':[{'key':'name'}],'field_resolution':{'mode':'approved_v1','revision_id':'rev-1'}}
    await _submit(uploads=[_upload()], template_code='T1', data_schema=json.dumps(declaration), user=_platform_user())
    spec=admit.await_args.kwargs['execution_spec']
    assert spec['field_matching']['name']['reason']=='no_approved_match'
    assert 'x-neoflow-field-resolution' not in spec['effective_params']['data_schema']




def _patch_split_storage(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "UPLOAD_FOLDER", str(tmp_path))
    monkeypatch.setattr(document_ingestion.supabase_service, "create_document", AsyncMock())
    monkeypatch.setattr(document_ingestion.supabase_service, "delete_document", AsyncMock())


@pytest.mark.asyncio
async def test_direct_extract_automatic_path_freezes_cite_sources_off(monkeypatch, tmp_path):
    import json
    from services.caller_contract import prepare_contract

    _patch_upload(monkeypatch, tmp_path)
    _patch_dedup(monkeypatch)
    monkeypatch.setattr(
        admission.configuration_service, "get_published_extract_configuration_by_code",
        AsyncMock(return_value=None),
    )
    contract = prepare_contract(["title"])
    monkeypatch.setattr(
        admission, "register_caller_configuration",
        AsyncMock(return_value=({"configuration_id": "cfg-auto", "base_revision_id": "base"}, contract)),
    )
    admit = _patch_admission(monkeypatch, "job-auto")

    response = await _submit(
        uploads=[_upload()],
        template_code="AUTO_first",
        data_schema=json.dumps({"fields": [{"key": "title", "type": "string"}]}),
        user=_platform_user(),
        cite_sources=False,
    )

    assert response.job_id == "job-auto"
    spec = admit.await_args.kwargs["execution_spec"]
    assert spec["effective_params"]["cite_sources"] is False


@pytest.mark.asyncio
async def test_direct_extract_override_and_published_paths_freeze_cite_sources_off(monkeypatch, tmp_path):
    _patch_upload(monkeypatch, tmp_path)
    _patch_published_configuration(monkeypatch)
    _patch_dedup(monkeypatch)
    admit = _patch_admission(monkeypatch, "job-off")

    await _submit(
        uploads=[_upload()],
        template_code="T1",
        data_schema=_DECLARATION,
        user=_platform_user(),
        cite_sources=False,
    )
    override_spec = admit.await_args.kwargs["execution_spec"]
    assert override_spec["effective_params"]["cite_sources"] is False

    await _submit(
        uploads=[_upload()],
        template_code="T1",
        data_schema=None,
        user=_platform_user(),
        cite_sources=False,
    )
    published_spec = admit.await_args.kwargs["execution_spec"]
    assert published_spec["kind"] == "revision_parse_profile"
    assert published_spec["cite_sources"] is False
