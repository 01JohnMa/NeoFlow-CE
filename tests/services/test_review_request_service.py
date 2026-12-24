"""审核受理服务：规则来源、冻结的执行规格与请求指纹。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from services import review_request_service as review
from services import sorting_request_service as sorting
from tests.conftest import DOCUMENT_ID, TENANT_ID, USER_ID

TEMPLATE = {"configuration_id": "config-1", "revision_id": "revision-2", "code": "three-way", "name": "三单"}
RULES = {"checks": [{"name": "金额一致", "requirement": None, "severity": "medium"}],
         "instructions": None, "document_labels": []}
DOCUMENTS = [{"document_id": DOCUMENT_ID, "label": "订单"}, {"document_id": "second", "label": None}]


def _resolve(**options):
    arguments = dict(template_code=None, checks=None, instructions=None, document_labels=None)
    arguments.update(options)
    return review.resolve_review_rules(tenant_id=TENANT_ID, **arguments)


class TestResolveRules:
    @pytest.mark.asyncio
    async def test_inline_checks_are_normalized(self):
        rules, template = await _resolve(checks=["金额一致"], instructions="x", document_labels=["订单"])
        assert rules == dict(RULES, instructions="x", document_labels=["订单"])
        assert template is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("options", [
        {},
        {"checks": ["a"], "template_code": "three-way"},
        {"checks": []},
        {"template_code": "three-way", "instructions": "x"},
        {"template_code": "three-way", "document_labels": ["订单"]},
    ])
    async def test_invalid_combinations_are_refused(self, options):
        with pytest.raises(sorting.SortingRequestError) as caught:
            await _resolve(**options)
        assert caught.value.code == "INVALID_INPUT"

    @pytest.mark.asyncio
    async def test_relay_mode_is_refused_first(self):
        with patch("services.platform_model_client.model_access_mode", return_value="relay"), \
             pytest.raises(sorting.SortingRequestError) as caught:
            await _resolve()
        assert (caught.value.code, caught.value.message) == ("CAPABILITY_UNAVAILABLE", "平台模式暂不提供审核")

    @pytest.mark.asyncio
    async def test_template_rules_come_from_the_current_published_revision(self):
        lookup = AsyncMock(return_value={
            "id": "config-1", "code": "three-way", "name": "三单", "current_revision_id": "revision-2"})
        revision = AsyncMock(return_value={"id": "revision-2", "definition": {"review": RULES}})
        with patch.object(sorting.configuration_service, "get_published_configuration_by_code", lookup), \
             patch.object(sorting.configuration_service, "get_revision", revision):
            assert await _resolve(template_code="three-way") == (RULES, TEMPLATE)
        lookup.assert_awaited_once_with(TENANT_ID, "three-way", "review")

    @pytest.mark.asyncio
    async def test_unknown_template(self):
        with patch.object(sorting.configuration_service, "get_published_configuration_by_code",
                          AsyncMock(return_value=None)), \
             pytest.raises(sorting.SortingRequestError) as caught:
            await _resolve(template_code="missing")
        assert caught.value.code == "TEMPLATE_NOT_FOUND"


async def _admit(sent, *, capability="review", **overrides):
    row = {"out_status": "ok", "out_request_id": "request-1", "out_job_id": "job-1", "out_reason": None}

    def rpc(name, payload):
        assert name == "admit_review_request"
        sent.append(payload)
        return SimpleNamespace(execute=lambda: SimpleNamespace(data=[row]))

    arguments = dict(
        tenant_id=TENANT_ID, requester_id=USER_ID, is_admin=False, documents=DOCUMENTS, rules=RULES,
        template=None, parse_mode=None, idempotency_key="key-1", request_fingerprint_extra=None,
        platform_invocation_id=None)
    if capability == "compare":
        del arguments["rules"], arguments["template"]
    arguments.update(overrides)
    with patch.object(review, "supabase_service", SimpleNamespace(client=SimpleNamespace(rpc=rpc))):
        return await getattr(review, f"admit_{capability}")(**arguments)


class TestAdmit:
    @pytest.mark.asyncio
    async def test_the_spec_freezes_rules_documents_and_template(self):
        sent = []
        result = await _admit(sent, template=TEMPLATE, parse_mode="vlm")
        assert result == {"status": "ok", "request_id": "request-1", "job_id": "job-1", "reason": None}
        payload = sent[0]
        spec = payload["p_spec"]
        assert (spec["capability"], spec["spec_version"]) == ("review", "1")
        assert spec["effective_params"]["rules"] == RULES
        assert spec["effective_params"]["parse_params"]["model_version"] == "vlm"
        assert spec["documents"] == DOCUMENTS and spec["template"] == TEMPLATE
        assert payload["p_document_ids"] == [DOCUMENT_ID, "second"]
        assert (payload["p_configuration_id"], payload["p_configuration_revision_id"]) == ("config-1", "revision-2")

    @pytest.mark.asyncio
    async def test_fingerprint_covers_caller_intent_only(self):
        sent = []
        rebuilt = [dict(item, document_id=f"new-{n}") for n, item in enumerate(DOCUMENTS)]
        relabelled = [dict(item, label="发票") for item in rebuilt]
        upload = {"file_sha256": "abc"}
        # 同一批上传重建了文档：指纹不变；换了标签就是另一个请求
        await _admit(sent, request_fingerprint_extra=upload)
        await _admit(sent, request_fingerprint_extra=upload, documents=rebuilt)
        await _admit(sent, request_fingerprint_extra=upload, documents=relabelled)
        # 按 document_id 提交时文档和顺序是意图的一部分
        await _admit(sent)
        await _admit(sent, documents=DOCUMENTS[::-1])
        prints = [payload["p_request_fingerprint"] for payload in sent]
        assert prints[0] == prints[1]
        assert len(set(prints[1:])) == 4

    @pytest.mark.asyncio
    async def test_unknown_parse_mode_is_refused_before_the_database(self):
        sent = []
        with pytest.raises(sorting.SortingRequestError):
            await _admit(sent, parse_mode="fast")
        assert sent == []

    @pytest.mark.asyncio
    async def test_compare_has_no_rules_and_is_not_refused_in_relay_mode(self):
        sent = []
        with patch("services.platform_model_client.model_access_mode", return_value="relay"):
            await _admit(sent, capability="compare")
            await _admit(sent, capability="compare", documents=DOCUMENTS[::-1])
        spec = sent[0]["p_spec"]
        assert (spec["capability"], spec["spec_version"], spec["template"]) == ("compare", "1", None)
        assert spec["effective_params"]["rules"] == {} and spec["documents"] == DOCUMENTS
        assert sent[0]["p_configuration_id"] is None
        # 原来的和新的调换就是另一个请求
        assert sent[0]["p_request_fingerprint"] != sent[1]["p_request_fingerprint"]
