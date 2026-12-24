"""Classify / Split 受理服务：规则来源、冻结的执行规格与请求指纹（ADR-0047）。"""

from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from services import sorting_request_service as sorting
from tests.conftest import DOCUMENT_ID, TENANT_ID, USER_ID

TEMPLATE = {"configuration_id": "config-1", "revision_id": "revision-2", "code": "receipts", "name": "票据"}
RULES = {"categories": [{"name": "发票", "description": None}], "instructions": None, "max_pages": None}


def _resolve(kind="classify", **options):
    arguments = dict(template_code=None, categories=None, instructions=None,
                     max_pages=None, allow_uncategorized=None)
    arguments.update(options)
    return sorting.resolve_rules(kind, tenant_id=TENANT_ID, **arguments)


class TestResolveRules:
    @pytest.mark.asyncio
    async def test_inline_categories_are_normalized(self):
        rules, template = await _resolve(categories=[" 发票 "], max_pages=2)
        assert rules == dict(RULES, max_pages=2)
        assert template is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kind,options", [
        ("classify", {}),
        ("classify", {"categories": ["a"], "template_code": "receipts"}),
        ("classify", {"template_code": "receipts", "instructions": "x"}),
        ("classify", {"categories": []}),
        ("classify", {"categories": ["a"], "allow_uncategorized": "omit"}),
        ("split", {"categories": ["a"], "max_pages": 1}),
    ])
    async def test_invalid_combinations_are_refused(self, kind, options):
        with pytest.raises(sorting.SortingRequestError) as caught:
            await _resolve(kind, **options)
        assert caught.value.code == "INVALID_INPUT"

    @pytest.mark.asyncio
    async def test_relay_mode_is_refused_first(self):
        with patch("services.platform_model_client.model_access_mode", return_value="relay"), \
             pytest.raises(sorting.SortingRequestError) as caught:
            await _resolve(categories=["a"])
        assert caught.value.code == "CAPABILITY_UNAVAILABLE"

    @pytest.mark.asyncio
    async def test_template_rules_come_from_the_current_published_revision(self):
        lookup = AsyncMock(return_value={
            "id": "config-1", "code": "receipts", "name": "票据", "current_revision_id": "revision-2"})
        revision = AsyncMock(return_value={"id": "revision-2", "definition": {"classify": RULES}})
        with patch.object(sorting.configuration_service, "get_published_configuration_by_code", lookup), \
             patch.object(sorting.configuration_service, "get_revision", revision):
            assert await _resolve(template_code="receipts") == (RULES, TEMPLATE)
        lookup.assert_awaited_once_with(TENANT_ID, "receipts", "classify")

    @pytest.mark.asyncio
    async def test_unknown_template(self):
        with patch.object(sorting.configuration_service, "get_published_configuration_by_code",
                          AsyncMock(return_value=None)):
            with pytest.raises(sorting.SortingRequestError) as caught:
                await _resolve(template_code="missing")
        assert caught.value.code == "TEMPLATE_NOT_FOUND"


async def _admit(rpc_payloads, **overrides):
    row = {"out_status": "ok", "out_request_id": "request-1", "out_job_id": "job-1", "out_reason": None}

    def rpc(name, payload):
        assert name == "admit_sorting_request"
        rpc_payloads.append(payload)
        return SimpleNamespace(execute=lambda: SimpleNamespace(data=[row]))

    arguments = dict(
        tenant_id=TENANT_ID, requester_id=USER_ID, is_admin=False, document_id=DOCUMENT_ID,
        rules=RULES, template=None, parse_mode=None, idempotency_key="key-1",
        request_fingerprint_extra=None, platform_invocation_id=None)
    arguments.update(overrides)
    with ExitStack() as stack:
        stack.enter_context(patch.object(sorting, "supabase_service", SimpleNamespace(client=SimpleNamespace(rpc=rpc))))
        return await sorting.admit("classify", **arguments)


class TestAdmit:
    @pytest.mark.asyncio
    async def test_the_spec_freezes_rules_parse_params_and_template(self):
        sent = []
        result = await _admit(sent, template=TEMPLATE, parse_mode="vlm")
        assert result == {"status": "ok", "request_id": "request-1", "job_id": "job-1", "reason": None}
        payload = sent[0]
        spec = payload["p_spec"]
        assert spec["capability"] == "classify" and spec["spec_version"] == "1"
        assert spec["effective_params"]["rules"] == RULES
        assert spec["effective_params"]["parse_params"]["model_version"] == "vlm"
        assert spec["effective_params"]["parse_params"]["page_ranges"] is None
        assert spec["template"] == TEMPLATE
        assert (payload["p_configuration_id"], payload["p_configuration_revision_id"]) == ("config-1", "revision-2")

    @pytest.mark.asyncio
    async def test_fingerprint_covers_caller_intent_only(self):
        sent = []
        newer = dict(TEMPLATE, revision_id="revision-3")
        upload = {"file_sha256": "abc"}
        # 模板换了修订、同一份上传重建了文档：指纹不变
        await _admit(sent, template=TEMPLATE, request_fingerprint_extra=upload)
        await _admit(sent, template=newer, request_fingerprint_extra=upload, document_id="other-document")
        # 按 document_id 提交时文档是意图的一部分
        await _admit(sent)
        await _admit(sent, document_id="other-document")
        await _admit(sent, rules=dict(RULES, max_pages=1))
        await _admit(sent, parse_mode="vlm")
        prints = [payload["p_request_fingerprint"] for payload in sent]
        assert prints[0] == prints[1]
        assert len(set(prints[1:])) == 5

    @pytest.mark.asyncio
    async def test_unknown_parse_mode_is_refused_before_the_database(self):
        sent = []
        with pytest.raises(sorting.SortingRequestError) as caught:
            await _admit(sent, parse_mode="fast")
        assert caught.value.code == "INVALID_INPUT" and sent == []
