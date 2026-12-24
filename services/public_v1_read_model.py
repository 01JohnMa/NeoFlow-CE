"""公共 v1 读路径的读时投影：读存储、把记录投影成接口要的值；线格式不在这里。

与 api/contract/v1.py 的分工是"合同层定形状，这里出值"：用量取 Job 上的记录还是结果行里的 engine、
字段证据的原文从哪份 Parse Result 重切、解析文本怎样按块渲染、谁能读到哪个任务或批次，都由本模块回答。
本模块不 import api 层（user 只用到 CurrentUser 的角色与租户方法），也不写任何 Job 或 Result。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from loguru import logger

from services.configuration_service import configuration_service
from services.evidence import public_task_evidence
from services.evidence_grounding import block_page_boxes
# 原文投影必须与抽取时渲染给模型的一致：engine.evidence_by_path 里的 start/end 就是按那份文本数的。
# 所以这里直接用引擎的公开渲染函数，不另抄一份。
from services.extract_service import render_document_source_with_blocks, render_page_source
from services.result_service import PARSE_SAMPLE_KEY, result_service
from services.supabase_service import supabase_service

# 与写入方 services/extract_service.py 的同名常量同值。
EXTRACT_SAMPLE_KEY = "extract"
# 分类、拆分和审核的结果行（与交卷方同值）。
SORTING_SAMPLE_KEY = "default"
SORTING_CAPABILITIES = ("classify", "split")
USAGE_FIELDS = ("input_tokens", "output_tokens", "total_tokens", "model_requests")


def zero_usage() -> Dict[str, int]:
    return {field: 0 for field in USAGE_FIELDS}


def usage_from_calls(calls: Any) -> Dict[str, int]:
    if not isinstance(calls, list):
        return zero_usage()
    input_tokens = sum(
        value for call in calls
        if isinstance(call, dict)
        and isinstance(value := call.get("input_tokens"), int)
        and not isinstance(value, bool)
    )
    output_tokens = sum(
        value for call in calls
        if isinstance(call, dict)
        and isinstance(value := call.get("output_tokens"), int)
        and not isinstance(value, bool)
    )
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
        "model_requests": len(calls),
    }


def normalize_usage(value: Any) -> Dict[str, int]:
    """优先用记录的整数总数；旧结果总数为 null 或缺 model_requests 时按 calls 求和。"""
    if not isinstance(value, dict):
        return zero_usage()
    from_calls = usage_from_calls(value.get("calls"))

    def count(field: str) -> int:
        number = value.get(field)
        if isinstance(number, int) and not isinstance(number, bool) and number >= 0:
            return number
        return from_calls[field]

    input_tokens = count("input_tokens")
    output_tokens = count("output_tokens")
    requests = count("model_requests")
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
        "model_requests": requests,
    }


def usage_from_engine(engine: Any) -> Dict[str, int]:
    if not isinstance(engine, dict):
        return zero_usage()
    return normalize_usage(engine.get("usage"))


async def can_access_job(job: Dict[str, Any], user: Any) -> bool:
    """调用方能否读到这个 Job：公共 v1 与内部路由共用这一条规则。"""
    if user.is_super_admin():
        return True
    if job.get("tenant_id") and not user.can_access_tenant(job["tenant_id"]):
        return False
    if user.is_tenant_admin():
        return True

    document_ids = [str(doc_id) for doc_id in (job.get("document_ids") or []) if doc_id]
    if not document_ids:
        return job.get("created_by") == user.user_id

    for document_id in document_ids:
        document = await supabase_service.get_document(document_id)
        if not document or not can_access_document(document, user):
            return False
    return True


def can_access_document(document: Dict[str, Any], user: Any) -> bool:
    if user.is_super_admin():
        return True
    if user.is_tenant_admin() and document.get("tenant_id") == user.tenant_id:
        return True
    if document.get("user_id") != user.user_id:
        return False
    return not user.tenant_id or document.get("tenant_id") == user.tenant_id


async def can_view_job(job: Dict[str, Any], user: Any) -> bool:
    """公共接口能否读到这个 Job：网关平台调用方按租户范围放行，其余按 can_access_job。"""
    if user.platform_context and user.can_access_tenant(str(job.get("tenant_id") or "")):
        return True
    return await can_access_job(job, user)


def can_view_batch(row: Dict[str, Any], user: Any) -> bool:
    """调用方能否读到这个解析批次：只看得到自己租户的 parse 批次，且是平台调用方、租户管理员或发起人。"""
    if row.get("capability") != "parse" or not user.can_access_tenant(str(row.get("tenant_id") or "")):
        return False
    return bool(user.platform_context) or user.is_tenant_admin() or str(row.get("requester_id")) == user.user_id


async def parse_result_row(job_id: str, tenant_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """Job 自己的 Parse Result 行（最新一条）；还没有时为 None。"""
    rows = await result_service.list_results(job_id=job_id, tenant_id=tenant_id, sample_key=PARSE_SAMPLE_KEY, limit=1)
    return rows[0] if rows else None


def page_texts(pages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """解析文本接口的一页一项：页号，加按块渲染的原文（每块一行，行首是块 ID）。"""
    return [{"page": page.get("page_no"), "text": render_page_source(page)} for page in pages]


async def extract_result_row(job_id: str, tenant_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """Job 的 Extraction Result 行（最新一条）；还没有时为 None。"""
    rows = await result_service.list_results(job_id=job_id, tenant_id=tenant_id, sample_key=EXTRACT_SAMPLE_KEY, limit=1)
    return rows[0] if rows else None


def job_capability(job: Dict[str, Any]) -> Optional[str]:
    spec = job.get("execution_spec")
    return spec.get("capability") if isinstance(spec, dict) else None


async def sorting_result_row(job_id: str, tenant_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """分类、拆分或审核 Job 的结果行（最新一条）；还没有时为 None。"""
    rows = await result_service.list_results(job_id=job_id, tenant_id=tenant_id, sample_key=SORTING_SAMPLE_KEY, limit=1)
    return rows[0] if rows else None


async def extract_evidence(job: Dict[str, Any], row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Field proof of a succeeded extract job, quotes and their page boxes re-cut from the job's own parse result; None when none was stored."""
    engine = row.get("engine")
    stored = engine.get("evidence_by_path") if isinstance(engine, dict) else None
    if not isinstance(stored, dict) or not stored:
        return None
    blocks: Dict[str, Any] = {}
    boxes: Dict[str, Any] = {}
    try:
        parse_row = await parse_result_row(str(job["job_id"]), job.get("tenant_id"))
        if parse_row and isinstance(parse_row.get("data"), dict):
            blocks = render_document_source_with_blocks(parse_row["data"].get("pages") or [])[1]
            boxes = block_page_boxes(parse_row["data"])
    except Exception as exc:
        # 原句切不出来时页码和状态仍然可用，不让它挡住已经取到的 result。
        logger.opt(exception=exc).warning(f"读取解析结果失败，字段证据不带原文片段: job_id={job.get('job_id')}")
    return public_task_evidence(stored, blocks, boxes) or None


async def job_template_code(job: Dict[str, Any]) -> str:
    """任务实际使用的模板编码；没传编码时是自动登记的 AUTO_ 编码。"""
    if not job.get("configuration_id"):
        return ""
    config = await configuration_service.get_configuration(str(job["configuration_id"]))
    return str((config or {}).get("code") or "")
