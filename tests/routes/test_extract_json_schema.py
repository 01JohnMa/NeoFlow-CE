"""直接抽取入口：调用方传入我们没有的模板（标准 JSON Schema）时自动登记并受理。"""

import json
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from api.application import extract_admission as admission
from api.application.extract_admission import ExtractAdmission
from tests.routes.test_direct_capabilities import _platform_user, _submit, _upload

SCHEMA = {"type": "object", "description": "抽取方案基本信息。", "properties": {
    "protocol_no": {"type": "string", "title": "方案编号"},
    "sample_size": {"type": "integer", "title": "样本量"},
    "blinded": {"type": "boolean", "title": "是否设盲"},
}}


def _admit(monkeypatch):
    admit = AsyncMock(return_value=ExtractAdmission(job_id="job-auto"))
    monkeypatch.setattr(admission, "_admit_automatic_extract", admit)
    return admit


@pytest.mark.asyncio
async def test_json_schema_without_our_template_is_registered_automatically(monkeypatch):
    monkeypatch.setattr(admission.configuration_service, "get_published_extract_configuration_by_code",
                        AsyncMock(return_value=None))
    admit = _admit(monkeypatch)

    await _submit(uploads=[_upload()], template_code=None, data_schema=json.dumps(SCHEMA),
                  fields=None, file_url=None, user=_platform_user())

    payload = json.loads(admit.await_args.args[0])
    assert payload["root_instruction"] == "抽取方案基本信息。"
    assert [(f["key"], f["label"], f["type"]) for f in payload["fields"]] == [
        ("protocol_no", "方案编号", "string"), ("sample_size", "样本量", "integer"), ("blinded", "是否设盲", "boolean")]


@pytest.mark.asyncio
async def test_unsupported_json_schema_is_rejected_before_any_io(monkeypatch):
    lookup = AsyncMock(return_value=None)
    monkeypatch.setattr(admission.configuration_service, "get_published_extract_configuration_by_code", lookup)
    admit = _admit(monkeypatch)
    schema = {"type": "object", "properties": {"code": {"type": "string", "pattern": "^[A-Z]+$"}}}

    with pytest.raises(HTTPException) as exc:
        await _submit(uploads=[_upload()], template_code=None, data_schema=json.dumps(schema),
                      fields=None, file_url=None, user=_platform_user())

    assert exc.value.status_code == 422 and "pattern" in exc.value.detail
    admit.assert_not_awaited()
    lookup.assert_not_awaited()


@pytest.mark.asyncio
async def test_field_declaration_form_is_unchanged(monkeypatch):
    admit = _admit(monkeypatch)
    declaration = {"fields": [{"key": "protocol_no", "label": "方案编号", "type": "string"}]}

    await _submit(uploads=[_upload()], template_code=None, data_schema=json.dumps(declaration),
                  fields=None, file_url=None, user=_platform_user())

    assert json.loads(admit.await_args.args[0]) == declaration
