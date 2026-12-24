"""多文档能力（审核、比对）的受理服务：确定审核点清单、冻结执行规格、调用受理 RPC。

与分类 / 拆分同一套做法（services/sorting_request_service.py），区别是一个任务带多份文档，
每份文档可以有一个标签（如“采购订单”）。比对没有规则和模板，两份文档按“原来的、新的”排列。
"""

from typing import Any, Dict, List, Optional, Tuple

from config.settings import settings
from services.review_rules import ReviewRulesError, normalize_review_rules
from services.sorting_request_service import (
    SortingRequestError,
    fingerprint,
    frozen_parse_params,
    published_template,
    refuse_relay_mode,
    run_admission,
)
from services.supabase_service import supabase_service

DOCUMENTS_SPEC_VERSION = "1"


async def resolve_review_rules(
    *,
    tenant_id: str,
    template_code: Optional[str],
    checks: Optional[Any],
    instructions: Optional[str],
    document_labels: Optional[Any] = None,
) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    """返回 (规则, 模板或 None)。template_code 与 checks 恰好给一个。

    受理的第一步，在收文件之前：平台 Relay 模式在这里就拒绝。
    """
    refuse_relay_mode("审核")
    if (template_code is None) == (checks is None):
        raise SortingRequestError("INVALID_INPUT", "template_code 与 checks 必须且只能提供一个")
    try:
        if checks is not None:
            return normalize_review_rules(
                {"checks": checks, "instructions": instructions, "document_labels": document_labels}), None
        options = [name for name, value in (
            ("instructions", instructions), ("document_labels", document_labels)) if value is not None]
        if options:
            raise SortingRequestError("INVALID_INPUT", f"使用模板时不能再指定 {'、'.join(options)}")
        section, template = await published_template("review", tenant_id, template_code)
        return normalize_review_rules(section), template
    except ReviewRulesError as exc:
        raise SortingRequestError("INVALID_INPUT", exc.message) from exc


async def admit_review(**request: Any) -> Dict[str, Any]:
    """参数同 _admit（不含 capability）。"""
    return await _admit("review", **request)


async def admit_compare(**request: Any) -> Dict[str, Any]:
    """比对的受理：参数同 admit_review，没有 rules 和 template。"""
    return await _admit("compare", rules={}, template=None, **request)


async def _admit(
    capability: str,
    *,
    tenant_id: str,
    requester_id: str,
    is_admin: bool,
    documents: List[Dict[str, Any]],
    rules: Dict[str, Any],
    template: Optional[Dict[str, Any]],
    parse_mode: Optional[str],
    idempotency_key: Optional[str],
    request_fingerprint_extra: Optional[Dict[str, Any]],
    platform_invocation_id: Optional[str],
) -> Dict[str, Any]:
    """调用 admit_review_request；返回 {status, request_id, job_id, reason}。

    documents 是 [{"document_id", "label"}]，顺序即任务里的文档顺序。上传提交每次都会新建文档，
    指纹用 ``request_fingerprint_extra``（文件摘要）加标签代替文档 ID。
    """
    spec = {
        "capability": capability,
        "spec_version": DOCUMENTS_SPEC_VERSION,
        "effective_params": {"rules": rules, "parse_params": frozen_parse_params(parse_mode)},
        "documents": documents,
        "template": template,
    }
    intent: Dict[str, Any] = {
        "capability": capability,
        "spec_version": DOCUMENTS_SPEC_VERSION,
        "parse_mode": parse_mode,
        **({"template_code": template["code"]} if template else {"rules": rules}),
        **({"request_fingerprint_extra": request_fingerprint_extra,
            "labels": [item["label"] for item in documents]}
           if request_fingerprint_extra else {"documents": documents}),
    }
    payload = {
        "p_tenant_id": tenant_id,
        "p_requester_id": requester_id,
        "p_is_admin": bool(is_admin),
        "p_document_ids": [item["document_id"] for item in documents],
        "p_spec": spec,
        "p_configuration_id": template["configuration_id"] if template else None,
        "p_configuration_revision_id": template["revision_id"] if template else None,
        "p_idempotency_key": idempotency_key,
        "p_request_fingerprint": fingerprint(intent),
        "p_policy_version": settings.PARSE_POLICY_VERSION,
        "p_max_active_jobs": settings.PARSE_MAX_ACTIVE_JOBS_PER_TENANT,
        "p_platform_invocation_id": platform_invocation_id,
    }
    return await run_admission(
        capability, lambda: supabase_service.client.rpc("admit_review_request", payload).execute())
