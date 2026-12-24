"""Parse Job handler：解析文档并落 Result（参数化执行规格，ADR-0007）。

- execution_spec：单文件、冻结参数、心跳续租、commit_parse_job 原子交卷
- 认领身份、续租与交卷统一走 Lifecycle Kernel（services.jobs）：没有可用 Claim 的执行不写任何终态
"""

import asyncio
import hashlib
import json
import re
import shutil
import subprocess
from typing import Any, Dict, Optional

from loguru import logger

from config.settings import settings
from services.configuration_service import PARSE_DEFAULTS
from services.jobs import CommitStatus, JobExecution
from services.parse_postprocess import detect_repeated_texts, strip_watermark_content
from services.parse_result import ParseResult
from services.parser_adapter import get_parser_adapter, parse_with_retry


SUPPORTED_PARSE_MODES = ("pipeline", "vlm")
_PAGE_RANGE_TOKEN = re.compile(r"^(\d+)(?:-(\d+))?$")


def normalize_parse_mode(mode: Optional[str]) -> str:
    """解析模式只支持 pipeline / vlm，非法值回退快速解析。"""
    return mode if mode in SUPPORTED_PARSE_MODES else "pipeline"


def apply_parse_postprocess(result: ParseResult, params: Dict[str, Any]) -> None:
    if not params.get("remove_watermark"):
        return
    keywords = params.get("watermark_keywords") or []
    if keywords:
        removed = strip_watermark_content(result, keywords=keywords)
    else:
        auto_texts = detect_repeated_texts(result, settings.PARSE_WATERMARK_REPEAT_THRESHOLD)
        removed = strip_watermark_content(result, auto_texts=auto_texts)
    if removed:
        logger.info(f"水印过滤移除 {removed} 个块: engine={result.engine.get('name')}")


def build_parse_params(
    configuration: Optional[Dict[str, Any]] = None,
    revision: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    definition: Dict[str, Any] = {}
    if revision:
        definition = revision.get("definition") or {}
    elif configuration:
        definition = configuration.get("draft_definition") or {}

    params: Dict[str, Any] = dict(PARSE_DEFAULTS)
    section = definition.get("parse")
    if isinstance(section, dict):
        params.update(section)
    from services.mineru_task_adapter import effective_task_params, runs_on_task_backend
    if runs_on_task_backend(params):
        params = effective_task_params(params)
    return params


def _sha256_file(file_path: str) -> Optional[str]:
    try:
        digest = hashlib.sha256()
        with open(file_path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _pdf_page_count(file_path: str) -> Optional[int]:
    """Use the optional Poppler tool when available; unknown is safer than guessed."""
    if not file_path.lower().endswith(".pdf"):
        return None
    pdfinfo = shutil.which("pdfinfo")
    if not pdfinfo:
        return None
    try:
        result = subprocess.run(
            [pdfinfo, file_path],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        if line.startswith("Pages:"):
            try:
                value = int(line.split(":", 1)[1].strip())
                return value if value > 0 else None
            except ValueError:
                return None
    return None


def _requested_page_numbers(page_ranges: Any) -> Optional[list[int]]:
    if not page_ranges:
        return None
    pages: set[int] = set()
    for raw in str(page_ranges).split(","):
        match = _PAGE_RANGE_TOKEN.match(raw.strip())
        if not match:
            return None
        start = int(match.group(1))
        end = int(match.group(2) or start)
        if end < start:
            return None
        pages.update(range(start, end + 1))
    return sorted(pages)


def annotate_parse_provenance(
    result: ParseResult,
    file_path: str,
    params: Dict[str, Any],
) -> ParseResult:
    """Attach immutable source/profile/coverage facts to a newly produced ParseResult."""
    observed = sorted({int(page.page_no) for page in result.pages if page.page_no is not None})
    requested = _requested_page_numbers(params.get("page_ranges"))
    expected = _pdf_page_count(file_path)
    provider_coverage = result.engine.get("coverage") if isinstance(result.engine, dict) else None
    states = (provider_coverage or {}).get("page_states") or {}
    provider_pages = set((provider_coverage or {}).get("reported_pages") or [])
    if requested is not None:
        status = "incomplete"
        reason = "page_ranges_requested"
    elif expected is None:
        status = "unknown"
        reason = "source_page_count_unavailable"
    elif expected is not None and provider_pages and provider_pages != set(range(1, expected + 1)):
        status, reason = "incomplete", "provider_page_inventory_mismatch"
    elif expected is not None and set(states) >= {str(n) for n in range(1, expected + 1)} and all(
        states.get(str(n)) in ("parsed", "blank") for n in range(1, expected + 1)
    ):
        status = "complete"
        reason = "all_source_pages_represented"
    else:
        status = "incomplete"
        reason = "observed_page_set_mismatch"
    if params.get("backend") == "mineru-task-api" and (provider_coverage or {}).get("uninterpreted_image_pages"):
        status, reason = "incomplete", "uninterpreted_visual_content"

    profile_payload = {
        "parser": "mineru",
        "normalizer": "mineru-normalizer-v2",
        "params": {key: params.get(key) for key in (
            "model_version", "method", "language", "enable_formula", "enable_table",
        ) if key in params},
        "watermark": {
            "enabled": bool(params.get("remove_watermark")),
            "threshold": (
                getattr(settings, "PARSE_WATERMARK_REPEAT_THRESHOLD", None)
                if isinstance(getattr(settings, "PARSE_WATERMARK_REPEAT_THRESHOLD", None), int)
                else None
            ),
        },
    }
    if params.get("backend") == "mineru-task-api":
        # Keep the legacy hash byte-for-byte stable; new backend uses its own
        # versioned effective profile, including service identity and tier.
        from services.mineru_task_adapter import effective_task_params
        effective = effective_task_params(params)
        profile_payload.update({
            "profile_version": "mineru-task-api-v1",
            "parser": "mineru-task-api", "normalizer": result.engine.get("normalizer") or "unknown",
            "service_origin": result.engine.get("service_origin"),
            "params": {key: effective.get(key) for key in ("backend", "tier", "method", "page_ranges", "task_service_origin")},
        })
        if "source_policy" in effective:
            profile_payload["profile_version"] = "mineru-task-api-v2"
            profile_payload["params"]["source_policy"] = effective["source_policy"]
    profile_hash = hashlib.sha256(
        json.dumps(profile_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()
    coverage = dict(provider_coverage or {})
    # Provider pdf_info coverage wins; local inspection is only a fallback.
    if requested is not None:
        coverage["status"] = "incomplete"
        coverage["reason"] = "page_ranges_requested"
    coverage.update({
        "status": status,
        "reason": reason,
        "expected_page_count": expected if coverage.get("expected_page_count") is None else coverage.get("expected_page_count"),
        "requested_page_numbers": requested,
        "observed_page_numbers": coverage.get("observed_page_numbers", observed),
    })
    source_hash = (
        result.engine["source_document_hash"]
        if isinstance(result.engine, dict) and "source_document_hash" in result.engine
        else _sha256_file(file_path)
    )
    result.engine = {
        **result.engine,
        "source_document_hash": source_hash,
        "parse_profile_hash": profile_hash,
        "coverage": coverage,
    }
    return result


async def _commit_parameterized_job(
    execution: JobExecution,
    outcome: str,
    error: Optional[str] = None,
    parse_data: Optional[Dict[str, Any]] = None,
) -> Optional[CommitStatus]:
    """认领感知交卷（commit_parse_job RPC）；失效令牌由数据库拒绝，这里只记录未确认的交卷。"""
    status = await execution.commit(outcome, error=error, parse_data=parse_data)
    if status is None or not status.is_confirmed:
        logger.warning(f"Parse 交卷未确认: job_id={execution.job_id}, status={status}")
    return status


def _claim_parse_execution(job: Dict[str, Any]) -> Optional[JobExecution]:
    """取 Parse Job 的执行上下文。

    store 绑定 services.jobs：patch 点（services.jobs.update_job_if_owned / commit_parse_job /
    renew_job_claim）在调用时解析，继续有效。
    """
    from services import jobs as job_store

    return JobExecution.from_job(job, capability="parse", store=job_store)


async def _handle_parameterized_parse_job(
    job: Dict[str, Any],
    spec: Dict[str, Any],
) -> Any:
    from services.parse_request_service import PARSE_CAPABILITY, PARSE_SPEC_VERSION
    from services.supabase_service import supabase_service

    execution = _claim_parse_execution(job)
    if execution is None:
        # 没有认领身份就没有写终态的资格：Job 可能正由另一个 attempt 执行。
        logger.error(
            "参数化 Parse Job 缺少认领令牌，不写终态: "
            f"job_id={job.get('job_id')} locked_by={job.get('locked_by')} attempts={job.get('attempts')}"
        )
        return None
    job_id = execution.job_id

    if spec.get("capability") != PARSE_CAPABILITY:
        await _commit_parameterized_job(
            execution, "failed",
            f"不支持的执行能力: {spec.get('capability')}",
        )
        return None
    if spec.get("spec_version") != PARSE_SPEC_VERSION:
        await _commit_parameterized_job(
            execution, "failed",
            f"不支持的执行规格版本: {spec.get('spec_version')}",
        )
        return None

    document_ids = job.get("document_ids") or []
    if len(document_ids) != 1:
        await _commit_parameterized_job(
            execution, "failed",
            "参数化 Parse Job 必须且只能包含一个文档",
        )
        return None

    document_id = str(document_ids[0])
    document = await supabase_service.get_document(document_id)
    if not document or not document.get("file_path"):
        await _commit_parameterized_job(
            execution, "failed", f"文档不存在或缺少文件: {document_id}"
        )
        return None

    from services.mineru_task_adapter import adopt_retired_backend
    params = adopt_retired_backend(dict(spec.get("effective_params") or {}))

    if not await execution.update_stage("parsing"):
        logger.warning(f"Parse 任务认领已失效，跳过执行: job_id={job_id}")
        return None

    stop_event = asyncio.Event()
    interval = max(30.0, float(settings.DOC_WORKER_STALE_LOCK_SECONDS) / 3.0)
    heartbeat = asyncio.create_task(execution.heartbeat(stop_event, interval=interval))

    # 心跳贯穿解析、后处理与交卷：任何一段没续租，都会在陈旧阈值后被重领。
    try:
        try:
            adapter = get_parser_adapter(params)
            result = await parse_with_retry(adapter, document["file_path"], params)
        except Exception as exc:
            logger.opt(exception=exc).error(
                f"参数化 Parse 失败: job_id={job_id}, document_id={document_id}"
            )
            await _commit_parameterized_job(execution, "failed", str(exc))
            return None

        apply_parse_postprocess(result, params)
        annotate_parse_provenance(result, document["file_path"], params)

        if not await execution.update_stage("saving"):
            return None

        await _commit_parameterized_job(execution, "ok", parse_data=result.to_dict())
        return result
    finally:
        stop_event.set()
        await heartbeat


async def handle_parse_job(
    job: Dict[str, Any],
    revision: Optional[Dict[str, Any]] = None,
    configuration: Optional[Dict[str, Any]] = None,
) -> Any:
    """JobRunner 的 parse handler（仅参数化路径，ADR-0007）。"""
    spec = job.get("execution_spec")
    if isinstance(spec, dict) and spec:
        return await _handle_parameterized_parse_job(job, spec)

    # 缺执行规格无法执行，但终态仍须认领感知：没有（或已失去）认领的执行者不得改写 Job。
    execution = _claim_parse_execution(job)
    if execution is None:
        logger.error(
            "Parse Job 缺少执行规格（execution_spec）且无认领令牌，不写终态: "
            f"job_id={job.get('job_id')} locked_by={job.get('locked_by')} attempts={job.get('attempts')}"
        )
        return None
    await execution.update_stage("failed", error="Parse Job 缺少执行规格（execution_spec）")
    return None
