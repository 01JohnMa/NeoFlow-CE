"""直接抽取入口按模板名称登记与继承（ADR-0032）：没见过的名称先登记再抽，见过的按键继承，新字段记入字段库。"""
import json
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from api.application import extract_admission as admission
from api.application.extract_admission import ExtractAdmission
from services.automatic_configuration import _ui_labels
from services.caller_contract import DEFAULT_ROOT, prepare_contract
from tests.routes.test_direct_capabilities import (
    _configuration, _patch_admission, _patch_dedup, _patch_upload, _platform_user, _submit, _upload,
)

ROOT = "只依据文档提取立项基本信息。"
FIELDS = [{"key": "project_name", "label": "项目名称", "type": "string"},
          {"key": "project_name1234", "label": "院内立项编号", "type": "string"}]


def _template_revision():
    return {"id": "rev-1", "definition": {
        "target": "per_doc", "root_instruction": ROOT,
        "data_schema": {"type": "object", "description": ROOT, "properties": {
            "project_name": {"type": "string", "description": "研究项目完整名称，通常在方案封面。"}}},
        "ui": {"/properties/project_name": {"label": "项目名称"}}}}


def _registered_revision(fields):
    contract = prepare_contract(fields)
    definition = {**contract["definition"], "root_instruction": DEFAULT_ROOT, "ui": _ui_labels(contract["fields"])}
    return {"id": "rev-9", "definition": definition}


def _patch(monkeypatch, tmp_path, *, lookups, revision, registered=None):
    _patch_upload(monkeypatch, tmp_path)
    _patch_dedup(monkeypatch)
    service = admission.configuration_service
    monkeypatch.setattr(service, "get_published_extract_configuration_by_code", AsyncMock(side_effect=lookups))
    monkeypatch.setattr(service, "get_revision", AsyncMock(return_value=revision))
    mocks = {"register": AsyncMock(return_value=(registered, {})), "accumulate": AsyncMock(return_value=1)}
    monkeypatch.setattr(admission, "register_named_configuration", mocks["register"])
    mocks["admit"] = _patch_admission(monkeypatch, "job-1")
    monkeypatch.setattr(admission, "record_template_field_library", mocks["accumulate"])
    return mocks


async def _extract(code, declaration):
    return await _submit(
        uploads=[_upload()], template_code=code, data_schema=json.dumps(declaration, ensure_ascii=False),
        fields=None, file_url=None, user=_platform_user())


@pytest.mark.asyncio
async def test_unknown_template_name_is_registered_under_that_name_then_extracted_label_only(monkeypatch, tmp_path):
    configuration = _configuration(id="cfg-9", code="HOSP_A_PRJ", current_revision_id="rev-9")
    mocks = _patch(monkeypatch, tmp_path, lookups=[None, configuration], revision=_registered_revision(FIELDS),
                   registered={"configuration_id": "cfg-9", "revision_id": "rev-9", "status": "published",
                               "type": "extract", "created": True})

    response = await _extract("HOSP_A_PRJ", {"fields": FIELDS})

    args = mocks["register"].await_args
    assert args.args[2] == "HOSP_A_PRJ" and args.args[3] == FIELDS
    spec = mocks["admit"].await_args.kwargs["execution_spec"]
    assert mocks["admit"].await_args.kwargs["configuration_id"] == "cfg-9"
    schema = spec["effective_params"]["data_schema"]
    assert schema["description"] == DEFAULT_ROOT
    assert {k: v["description"] for k, v in schema["properties"].items()} == {
        "project_name": "项目名称", "project_name1234": "院内立项编号"}
    assert {r["reason"] for r in spec["field_matching"]["fields"].values()} == {"no_standard_description"}
    mocks["accumulate"].assert_not_awaited()
    assert response.template_code == "HOSP_A_PRJ"


@pytest.mark.asyncio
@pytest.mark.parametrize("registered", [
    {"configuration_id": "cfg-x", "revision_id": None, "status": "draft", "type": "extract", "created": False},
    {"configuration_id": "cfg-x", "revision_id": "rev-x", "status": "published", "type": "parse", "created": False},
])
async def test_name_held_by_an_unpublished_or_other_configuration_is_rejected_before_upload(
        monkeypatch, tmp_path, registered):
    mocks = _patch(monkeypatch, tmp_path, lookups=[None], revision=None, registered=registered)
    save = AsyncMock()
    monkeypatch.setattr(admission, "save_uploaded_document", save)

    with pytest.raises(HTTPException) as exc:
        await _extract("HOSP_A_PRJ", {"fields": FIELDS})

    assert exc.value.status_code == 409
    save.assert_not_awaited()
    mocks["admit"].assert_not_awaited()


@pytest.mark.asyncio
async def test_unknown_auto_code_keeps_the_hash_identity_path(monkeypatch):
    monkeypatch.setattr(admission.configuration_service, "get_published_extract_configuration_by_code",
                        AsyncMock(return_value=None))
    admit = AsyncMock(return_value=ExtractAdmission(job_id="job-auto"))
    register = AsyncMock()
    monkeypatch.setattr(admission, "_admit_automatic_extract", admit)
    monkeypatch.setattr(admission, "register_named_configuration", register)

    await _extract("AUTO_" + "0" * 40, {"fields": FIELDS})

    admit.assert_awaited_once()
    register.assert_not_awaited()


@pytest.mark.asyncio
async def test_known_template_inherits_by_key_and_records_the_new_field(monkeypatch, tmp_path):
    mocks = _patch(monkeypatch, tmp_path, lookups=[_configuration()], revision=_template_revision())

    response = await _extract("T1", {"fields": FIELDS})

    spec = mocks["admit"].await_args.kwargs["execution_spec"]
    properties = spec["effective_params"]["data_schema"]["properties"]
    assert properties["project_name"]["description"] == "研究项目完整名称，通常在方案封面。"
    assert properties["project_name1234"]["description"] == "院内立项编号"
    assert spec["effective_params"]["data_schema"]["description"] == ROOT
    assert spec["field_matching"]["revision_id"] == "rev-1"
    tenant, configuration_id, job_id, rows = mocks["accumulate"].await_args.args
    assert (configuration_id, job_id) == ("cfg-1", "job-1")
    assert [(row["path"], row["reason"], row["label"]) for row in rows] == [
        ("/properties/project_name1234", "new_field", "院内立项编号")]
    assert response.template_code == "T1" and response.revision_id is None


@pytest.mark.asyncio
async def test_template_fields_the_caller_left_out_are_extracted_too(monkeypatch, tmp_path):
    revision = _template_revision()
    revision["definition"]["data_schema"]["properties"]["trial_type"] = {"type": "string", "description": "试验类型原文。"}
    mocks = _patch(monkeypatch, tmp_path, lookups=[_configuration()], revision=revision)

    await _extract("T1", {"fields": FIELDS})

    spec = mocks["admit"].await_args.kwargs["execution_spec"]
    properties = spec["effective_params"]["data_schema"]["properties"]
    assert list(properties) == ["project_name", "project_name1234", "trial_type"]
    assert properties["trial_type"] == {"type": "string", "description": "试验类型原文。"}
    rows = mocks["accumulate"].await_args.args[3]
    assert [row["path"] for row in rows] == ["/properties/project_name1234"]


@pytest.mark.asyncio
async def test_field_library_failure_does_not_fail_the_admitted_job(monkeypatch, tmp_path):
    mocks = _patch(monkeypatch, tmp_path, lookups=[_configuration()], revision=_template_revision())
    mocks["accumulate"].side_effect = RuntimeError("db down")

    response = await _extract("T1", {"fields": FIELDS})

    assert response.job_id == "job-1" and response.replayed is False


@pytest.mark.asyncio
async def test_repeated_root_instruction_must_match_the_template(monkeypatch, tmp_path):
    mocks = _patch(monkeypatch, tmp_path, lookups=[_configuration(), _configuration()], revision=_template_revision())

    await _extract("T1", {"fields": FIELDS, "root_instruction": ROOT, "document_kind": "立项"})
    assert mocks["admit"].await_count == 1

    with pytest.raises(HTTPException) as exc:
        await _extract("T1", {"fields": FIELDS, "root_instruction": "另一套说明"})
    assert exc.value.status_code == 422 and "root_instruction" in exc.value.detail
    assert mocks["admit"].await_count == 1


@pytest.mark.asyncio
async def test_explicit_hybrid_selection_keeps_its_old_contract(monkeypatch, tmp_path):
    mocks = _patch(monkeypatch, tmp_path, lookups=[_configuration()], revision=_template_revision())

    await _extract("T1", {"fields": FIELDS[1:], "field_resolution": {"mode": "hybrid_v1", "revision_id": "rev-1"}})

    spec = mocks["admit"].await_args.kwargs["execution_spec"]
    assert list(spec["effective_params"]["data_schema"]["properties"]) == ["project_name1234"]
    assert "field_matching" not in spec
    assert spec["effective_params"]["data_schema"]["x-neoflow-field-resolution"]["mode"] == "hybrid_v1"
    mocks["accumulate"].assert_not_awaited()
