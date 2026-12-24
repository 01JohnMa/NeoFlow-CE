"""Classify / Split 受理服务（ADR-0047）：确定规则、冻结执行规格、调用受理 RPC。

- 规则来自提交本身或已发布的模板，受理时整份写进 execution_spec，之后只读它；
- 请求指纹只含调用方的意图（模板码或规则、解析模式、文件摘要或文档 ID）。

审核的受理（services/review_request_service.py）复用这里的错误类型和公共步骤。
"""

import hashlib
import json
from typing import Any, Callable, Dict, Optional, Tuple

from loguru import logger

from config.settings import settings
from services import platform_model_client
from services.base import run_sync
from services.category_rules import CategoryRulesError, normalize_rules
from services.configuration_service import configuration_service
from services.parse_request_service import ParseRequestError, build_execution_spec, resolve_parse_mode
from services.supabase_service import supabase_service

SORTING_SPEC_VERSION = "1"


class SortingRequestError(Exception):
    """受理前的拒绝；code 为 INVALID_INPUT / TEMPLATE_NOT_FOUND / CAPABILITY_UNAVAILABLE。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


async def resolve_rules(
    kind: str,
    *,
    tenant_id: str,
    template_code: Optional[str],
    categories: Optional[Any],
    instructions: Optional[str],
    max_pages: Optional[int],
    allow_uncategorized: Optional[str],
) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    """返回 (规则, 模板或 None)。template_code 与 categories 恰好给一个。

    受理的第一步，在收文件之前：平台 Relay 模式在这里就拒绝。
    """
    refuse_relay_mode("分类和拆分")
    options = {
        key: value for key, value in (
            ("instructions", instructions),
            ("max_pages", max_pages),
            ("allow_uncategorized", allow_uncategorized),
        ) if value is not None
    }
    if (template_code is None) == (categories is None):
        raise SortingRequestError("INVALID_INPUT", "template_code 与 categories 必须且只能提供一个")
    try:
        if categories is not None:
            return normalize_rules(kind, {"categories": categories, **options}), None
        if options:
            raise SortingRequestError(
                "INVALID_INPUT", f"使用模板时不能再指定 {'、'.join(options)}")
        section, template = await published_template(kind, tenant_id, template_code)
        return normalize_rules(kind, section), template
    except CategoryRulesError as exc:
        raise SortingRequestError("INVALID_INPUT", exc.message) from exc


def refuse_relay_mode(capability_name: str) -> None:
    if platform_model_client.model_access_mode() == "relay":
        raise SortingRequestError("CAPABILITY_UNAVAILABLE", f"平台模式暂不提供{capability_name}")


async def published_template(kind: str, tenant_id: str, template_code: str) -> Tuple[Any, Dict[str, Any]]:
    """(已发布修订里这一类型的规则, 冻结进执行规格的模板信息)。"""
    configuration = await configuration_service.get_published_configuration_by_code(
        tenant_id, template_code, kind)
    revision = (
        await configuration_service.get_revision(configuration["current_revision_id"])
        if configuration else None
    )
    if not revision:
        raise SortingRequestError("TEMPLATE_NOT_FOUND", f"没有已发布的模板: {template_code}")
    return (revision.get("definition") or {}).get(kind), {
        "configuration_id": configuration["id"],
        "revision_id": revision["id"],
        "code": configuration["code"],
        "name": configuration["name"],
    }


def frozen_parse_params(parse_mode: Optional[str]) -> Dict[str, Any]:
    """受理时冻结的解析参数：整份文件，不带页范围。"""
    try:
        mode = resolve_parse_mode(parse_mode)
    except ParseRequestError as exc:
        raise SortingRequestError("INVALID_INPUT", exc.message) from exc
    return build_execution_spec(parse_mode=mode, target_pages=None)["effective_params"]


async def admit(
    kind: str,
    *,
    tenant_id: str,
    requester_id: str,
    is_admin: bool,
    document_id: str,
    rules: Dict[str, Any],
    template: Optional[Dict[str, Any]],
    parse_mode: Optional[str],
    idempotency_key: Optional[str],
    request_fingerprint_extra: Optional[Dict[str, Any]],
    platform_invocation_id: Optional[str],
) -> Dict[str, Any]:
    """调用 admit_sorting_request；返回 {status, request_id, job_id, reason}。

    上传提交每次都会新建文档，指纹用 ``request_fingerprint_extra``（文件摘要）代替文档 ID。
    """
    parse_params = frozen_parse_params(parse_mode)
    spec = {
        "capability": kind,
        "spec_version": SORTING_SPEC_VERSION,
        "effective_params": {"rules": rules, "parse_params": parse_params},
        "template": template,
    }

    intent: Dict[str, Any] = {
        "capability": kind,
        "spec_version": SORTING_SPEC_VERSION,
        "parse_mode": parse_mode,
        **({"template_code": template["code"]} if template else {"rules": rules}),
        **({"request_fingerprint_extra": request_fingerprint_extra}
           if request_fingerprint_extra else {"document_id": document_id}),
    }
    payload = {
        "p_capability": kind,
        "p_tenant_id": tenant_id,
        "p_requester_id": requester_id,
        "p_is_admin": bool(is_admin),
        "p_document_id": document_id,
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
        kind, lambda: supabase_service.client.rpc("admit_sorting_request", payload).execute())


def fingerprint(intent: Dict[str, Any]) -> str:
    canonical = json.dumps(intent, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def run_admission(kind: str, call: Callable[[], Any]) -> Dict[str, Any]:
    """执行受理 RPC 并取出 {status, request_id, job_id, reason}。"""
    try:
        result = await run_sync(call)
    except Exception as exc:
        logger.opt(exception=exc).error(f"{kind} 受理失败")
        raise

    rows = result.data if isinstance(result.data, list) else [result.data]
    row = (rows or [{}])[0] or {}
    return {
        "status": row.get("out_status"),
        "request_id": row.get("out_request_id"),
        "job_id": row.get("out_job_id"),
        "reason": row.get("out_reason"),
    }
