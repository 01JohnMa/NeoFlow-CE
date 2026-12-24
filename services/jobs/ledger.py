"""Job Lifecycle Kernel：processing_jobs 的唯一写入口（Job Ledger）与执行侧守卫（JobExecution）。

- Job Ledger：认领、续租、阶段推进、预算、绑定与原子交卷的持久化函数。SQL / RPC 只存在于
  本模块；调用方从 services.jobs 导入。
- Claim：认领身份 (job_id, locked_by, attempts)。claim_next_processing_job 每次（重）认领都把
  attempts 加一，三元组因此唯一标识一次持有；所有 Job 写入都携带它，失效令牌由数据库拒绝。
- JobExecution：一次已认领 Job 的执行上下文，统一心跳/失锁、deadline 窗口、请求闸门与认领
  感知交卷。没有可用 Claim 的执行者无权写终态：Job 可能正由另一个 attempt 执行。

JobExecution 的持久化经 store 注入（默认是本模块）。handler 需要保留自己的 monkeypatch 点时，
传入各自模块的对象；store 的属性在每次调用时才解析。
"""

import asyncio
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from types import ModuleType
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Tuple
from uuid import uuid4

from loguru import logger

from services.base import run_sync
from services.supabase_service import supabase_service


# ============================================================
# Job Ledger：持久化
# ============================================================

STAGE_PROGRESS: Dict[str, int] = {
    "queued": 0,
    "pending": 5,
    "parsing": 30,
    "llm": 70,
    "saving": 90,
    "completed": 100,
    "failed": -1,
}

TERMINAL_STAGES = ("completed", "failed")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _job_table():
    return supabase_service.client.table("processing_jobs")


async def _run_db(fn):
    return await run_sync(fn)


def _normalize_job_record(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not row:
        return None
    normalized = dict(row)
    normalized.setdefault("job_id", normalized.get("id"))
    normalized.setdefault("status", "queued")
    normalized.setdefault("stage", "queued")
    normalized.setdefault("progress", STAGE_PROGRESS.get(normalized["stage"], 0))
    normalized.setdefault("document_ids", [])
    normalized.setdefault("error", None)
    return normalized


def status_for_stage(stage: str) -> str:
    """stage → processing_jobs.status 的唯一映射；终态 stage 的名字就是它的 status。"""
    if stage in TERMINAL_STAGES:
        return stage
    if stage in ("queued", "pending"):
        return "queued"
    return "processing"


def _stage_payload(stage: str, **extra: Any) -> Dict[str, Any]:
    """阶段推进的 update 载荷；终态补 finished_at 并释放认领锁。"""
    status = status_for_stage(stage)
    payload: Dict[str, Any] = {
        "status": status,
        "stage": stage,
        "progress": STAGE_PROGRESS.get(stage, 0),
        "updated_at": _utc_now_iso(),
        **extra,
    }
    if status in TERMINAL_STAGES:
        payload.setdefault("finished_at", _utc_now_iso())
        payload.setdefault("locked_by", None)
        payload.setdefault("locked_at", None)
    return payload


async def _rpc_row(name: str, params: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """调用 Postgres RPC 并返回它的单行结果（PostgREST 对 RETURNS TABLE 可能回 list 或 dict）。"""
    result = await _run_db(
        lambda: supabase_service.client.rpc(name, params).execute()
    )
    data = result.data or []
    if isinstance(data, dict):
        return data
    return data[0] if data else None


async def list_jobs(
    *,
    tenant_id: Optional[str] = None,
    document_id: Optional[str] = None,
    configuration_revision_id: Optional[str] = None,
    created_by: Optional[str] = None,
    capability: Optional[str] = None,
    capability_revision_ids: Optional[List[str]] = None,
    status: Optional[str] = None,
    created_from: Optional[datetime] = None,
    limit: int = 50,
    offset: int = 0,
) -> Tuple[List[Dict[str, Any]], int]:
    """按租户/文档/Revision/发起人/能力/状态/时间查询 Job（新→旧），供列表接口使用。

    返回 (本页 Job, 符合条件的总数)。
    capability="extract"：匹配执行快照（草稿运行）或绑定到 Extract
    Configuration 的 Revision（正式运行，revision 集合由调用方解析）。
    """

    def _filtered(query):
        if tenant_id:
            query = query.eq("tenant_id", tenant_id)
        if configuration_revision_id:
            query = query.eq("configuration_revision_id", configuration_revision_id)
        if document_id:
            query = query.contains("document_ids", [document_id])
        if created_by:
            query = query.eq("created_by", created_by)
        if status:
            query = query.eq("status", status)
        if created_from:
            query = query.gte("created_at", created_from.isoformat())
        if capability:
            conditions = [f"execution_spec->>capability.eq.{capability}"]
            if capability == "extract" and capability_revision_ids:
                joined = ",".join(capability_revision_ids)
                conditions.append(f"configuration_revision_id.in.({joined})")
            query = query.or_(",".join(conditions))
        return query

    def _query():
        query = _filtered(_job_table().select("*")).order("created_at", desc=True)
        return query.range(offset, offset + limit - 1).execute()

    # 总数单独查：同一请求里带 count 时，offset 超过总数会被 PostgREST 以 416 拒绝。
    def _count():
        return _filtered(_job_table().select("job_id", count="exact")).limit(1).execute()

    result = await _run_db(_query)
    total = (await _run_db(_count)).count or 0
    jobs: List[Dict[str, Any]] = []
    for row in result.data or []:
        normalized = _normalize_job_record(row)
        if normalized:
            jobs.append(normalized)
    return jobs, total


async def create_job(
    *,
    created_by: Optional[str] = None,
    related_document_ids: Optional[list[str]] = None,
    tenant_id: Optional[str] = None,
    configuration_id: Optional[str] = None,
    configuration_revision_id: Optional[str] = None,
    execution_spec: Optional[Dict[str, Any]] = None,
    platform_invocation_id: Optional[str] = None,
) -> str:
    """创建持久化 Job，返回 job_id。

    configuration_revision_id 固定已发布 Revision；execution_spec 冻结草稿运行
    快照——两者必须在首次 INSERT 中写入，不产生“无执行定义可认领”的窗口。
    configuration_id 是可选审计锚点（ADR-0015）：覆盖分支 Job（无 Revision 引用）
    据此进入配置删除守卫的审计链计数；覆盖分支严禁写 configuration_revision_id。
    """
    job_id = str(uuid4())
    payload: Dict[str, Any] = {
        "job_id": job_id,
        "status": "queued",
        "stage": "queued",
        "progress": STAGE_PROGRESS["queued"],
        "document_ids": related_document_ids or [],
        "error": None,
        "created_by": created_by,
        "tenant_id": tenant_id,
        "configuration_id": configuration_id,
        "configuration_revision_id": configuration_revision_id,
        "execution_spec": execution_spec,
        "platform_invocation_id": platform_invocation_id,
        "created_at": _utc_now_iso(),
        "updated_at": _utc_now_iso(),
    }
    result = await _run_db(
        lambda: _job_table().insert(payload).execute()
    )
    created = (result.data or [{}])[0]
    return created.get("job_id") or job_id


async def update_job(job_id: str, stage: str, **extra: Any) -> None:
    """无认领校验的阶段推进：只适用于还没有持有者的 Job（如受理阶段）。

    已认领 Job 的阶段与终态必须经 update_job_if_owned 或原子交卷 RPC 写入，否则失去租约的
    执行者会覆盖另一个 attempt 的结果。
    """
    payload = _stage_payload(stage, **extra)
    await _run_db(
        lambda: _job_table().update(payload).eq("job_id", job_id).execute()
    )


async def update_job_if_owned(
    job_id: str,
    worker_id: str,
    attempts: int,
    stage: str,
    **extra: Any,
) -> bool:
    """仅当 (locked_by, attempts) 仍是当前认领且 Job 仍在 processing 时推进阶段。

    返回 False 表示认领已失效，什么都没写——调用方不得改用无认领校验的写入补终态。
    """
    payload = _stage_payload(stage, **extra)
    result = await _run_db(
        lambda: _job_table().update(payload)
        .eq("job_id", job_id)
        .eq("locked_by", worker_id)
        .eq("attempts", attempts)
        .eq("status", "processing")
        .execute()
    )
    return bool(result.data)


async def renew_job_claim(job_id: str, worker_id: str, attempts: int) -> bool:
    """心跳续租；认领谓词同 update_job_if_owned。"""
    result = await _run_db(
        lambda: _job_table().update({
            "locked_at": _utc_now_iso(),
            "updated_at": _utc_now_iso(),
        })
        .eq("job_id", job_id)
        .eq("locked_by", worker_id)
        .eq("attempts", attempts)
        .eq("status", "processing")
        .execute()
    )
    return bool(result.data)


async def commit_parse_job(
    job_id: str,
    worker_id: str,
    attempts: int,
    outcome: str,
    error: Optional[str] = None,
    parse_data: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """原子交卷（迁移 024 RPC）：锁 Job、校验认领、写规范产物或失败终态。

    返回 completed / failed / already_committed / stale_token / stale / not_found。
    """
    row = await _rpc_row(
        "commit_parse_job",
        {
            "p_job_id": job_id,
            "p_worker_id": worker_id,
            "p_attempts": attempts,
            "p_outcome": outcome,
            "p_error": error,
            "p_parse_data": parse_data,
        },
    )
    return (row or {}).get("out_status")


async def ensure_extract_budget(
    job_id: str,
    worker_id: str,
    attempts: int,
    max_requests: int,
    timeout_seconds: int,
) -> Dict[str, Any]:
    """初始化/读取跨 attempt 预算（迁移 026 RPC）。返回 {status, requests_used, max_requests, deadline}。"""
    row = await _rpc_row(
        "ensure_extract_budget",
        {
            "p_job_id": job_id,
            "p_worker_id": worker_id,
            "p_attempts": attempts,
            "p_max_requests": max_requests,
            "p_timeout_seconds": timeout_seconds,
        },
    )
    row = row or {}
    return {
        "status": row.get("out_status"),
        "requests_used": row.get("out_requests_used"),
        "max_requests": row.get("out_max_requests"),
        "deadline": row.get("out_deadline"),
    }


async def bind_extract_parse_result(
    job_id: str,
    worker_id: str,
    attempts: int,
    result_id: str,
) -> Optional[str]:
    """写一次绑定（迁移 026 RPC）；返回 bound / rejected。"""
    row = await _rpc_row(
        "bind_extract_parse_result",
        {
            "p_job_id": job_id,
            "p_worker_id": worker_id,
            "p_attempts": attempts,
            "p_result_id": result_id,
        },
    )
    return (row or {}).get("out_status")


async def commit_extract_parse_result(
    job_id: str,
    worker_id: str,
    attempts: int,
    parse_data: Dict[str, Any],
    engine: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """原子写入并绑定当前 Extract Job 的 ParseResult（迁移 030）。"""
    row = await _rpc_row(
        "commit_extract_parse_result",
        {
            "p_job_id": job_id,
            "p_worker_id": worker_id,
            "p_attempts": attempts,
            "p_parse_data": parse_data,
            "p_engine": engine,
        },
    )
    row = row or {}
    return {
        "status": row.get("out_status"),
        "result_id": row.get("out_parse_result_id"),
        "reason": row.get("out_reason"),
    }


async def consume_extract_request(
    job_id: str,
    worker_id: str,
    attempts: int,
) -> Dict[str, Any]:
    """消费一次请求额度（迁移 026 RPC）。返回 {allowed, reason, ...}。"""
    row = await _rpc_row(
        "consume_extract_request",
        {
            "p_job_id": job_id,
            "p_worker_id": worker_id,
            "p_attempts": attempts,
        },
    )
    row = row or {}
    return {
        "allowed": bool(row.get("out_allowed")),
        "reason": row.get("out_reason"),
        "requests_used": row.get("out_requests_used"),
        "max_requests": row.get("out_max_requests"),
    }


async def commit_extract_job(
    job_id: str,
    worker_id: str,
    attempts: int,
    outcome: str,
    error: Optional[str] = None,
    extract_data: Optional[Any] = None,
    engine: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """Extract 原子交卷（迁移 026 RPC）。返回 completed/failed/already_committed/..."""
    row = await _rpc_row(
        "commit_extract_job",
        {
            "p_job_id": job_id,
            "p_worker_id": worker_id,
            "p_attempts": attempts,
            "p_outcome": outcome,
            "p_error": error,
            "p_extract_data": extract_data,
            "p_engine": engine,
        },
    )
    return (row or {}).get("out_status")


async def get_job(job_id: str) -> Optional[Dict[str, Any]]:
    result = await _run_db(
        lambda: _job_table().select("*").eq("job_id", job_id).limit(1).execute()
    )
    row = result.data[0] if result.data else None
    return _normalize_job_record(row)


async def claim_next_job(worker_id: str, stale_after_seconds: int = 120) -> Optional[Dict[str, Any]]:
    """原子认领下一个 Job（迁移 013 RPC），队列空时返回 None。

    返回行带 locked_by / attempts，是 Claim 的唯一来源：attempts 每次认领加一。
    """
    row = await _rpc_row(
        "claim_next_processing_job",
        {
            "p_worker_id": worker_id,
            "p_stale_after_seconds": stale_after_seconds,
        },
    )
    return _normalize_job_record(row)


# ============================================================
# Lifecycle Kernel：Claim / CommitStatus / 执行窗口 / JobExecution
# ============================================================

CLAIM_LOST = "claim_lost"
DEADLINE_EXCEEDED = "deadline_exceeded"


class ControlFailure(Exception):
    """执行窗口失效（reason = claim_lost / deadline_exceeded）：立即停止，不得盲写终态。

    能力 handler 有自己的可解释失败类型时（如 ExtractFailure），构造 JobExecution 时
    传入 failure=该类型；它只需接受 (reason, message)。
    """

    def __init__(self, reason: str, message: str = ""):
        super().__init__(f"{reason}: {message}" if message else reason)
        self.reason = reason
        self.message = message


@dataclass(frozen=True)
class Claim:
    """认领身份：processing_jobs 行上的 (job_id, locked_by, attempts)。"""

    job_id: str
    worker_id: str
    attempts: int

    @classmethod
    def from_job(cls, job: Optional[Mapping[str, Any]]) -> Optional["Claim"]:
        """从已认领的 Job 行取认领身份；任一项缺失或非法返回 None。

        返回 None 不是“Job 不存在”，而是“本次执行没有写终态的资格”：Job 可能正由另一个
        attempt 执行。调用方只记日志并放弃，不得回落到无认领校验的写入。
        """
        if not job:
            return None
        job_id = str(job.get("job_id") or "")
        worker_id = job.get("locked_by")
        try:
            attempts = int(job.get("attempts") or 0)
        except (TypeError, ValueError):
            return None
        if not job_id or not isinstance(worker_id, str) or not worker_id or attempts <= 0:
            return None
        return cls(job_id=job_id, worker_id=worker_id, attempts=attempts)


class CommitStatus(str, Enum):
    """原子交卷 RPC 的 out_status（迁移 024 / 026 / 030 / 047）。

    stale / stale_token / not_found：本次认领已无权写入，数据库什么都没写。调用方停手即可，
    绝不能改用无认领校验的写入去“补”终态。
    """

    COMPLETED = "completed"
    FAILED = "failed"
    ALREADY_COMMITTED = "already_committed"
    STALE = "stale"
    STALE_TOKEN = "stale_token"
    NOT_FOUND = "not_found"
    EXPIRED = "expired"
    INVALID = "invalid"

    @classmethod
    def of(cls, raw: Any) -> Optional["CommitStatus"]:
        """RPC 原始状态 → 成员；空值或未知状态返回 None（调用方按“未确认”处理）。"""
        if not isinstance(raw, str):
            return None
        try:
            return cls(raw)
        except ValueError:
            return None

    @property
    def is_confirmed(self) -> bool:
        """终态已写入（本次或此前的一次交卷）：completed / failed / already_committed。"""
        return self in (
            CommitStatus.COMPLETED, CommitStatus.FAILED, CommitStatus.ALREADY_COMMITTED,
        )

    @property
    def is_unowned(self) -> bool:
        """本次认领已无权写入，什么都没写：stale / stale_token / not_found。"""
        return self in (CommitStatus.STALE, CommitStatus.STALE_TOKEN, CommitStatus.NOT_FOUND)

    def __str__(self) -> str:
        # 日志与 Job error 里要看到数据库原值，而不是 CommitStatus.XXX。
        return self.value


def remaining_seconds(deadline: Optional[datetime]) -> Optional[float]:
    """距 deadline 的剩余秒数；没有 deadline 时为 None（该 Job 不限时）。"""
    if deadline is None:
        return None
    return (deadline - datetime.now(timezone.utc)).total_seconds()


def ensure_execution_window(
    lost: asyncio.Event,
    deadline: Optional[datetime],
    stage: str,
    *,
    failure: Callable[..., Exception] = ControlFailure,
    remaining: Callable[[Optional[datetime]], Optional[float]] = remaining_seconds,
) -> Optional[float]:
    """执行窗口检查：失锁或已过 deadline 立即以控制失败中止；否则返回剩余秒数。"""
    if lost.is_set():
        raise failure(CLAIM_LOST)
    left = remaining(deadline)
    if left is not None and left <= 0:
        raise failure(DEADLINE_EXCEEDED, stage)
    return left


async def await_with_deadline(
    awaitable: Awaitable[Any],
    deadline: Optional[datetime],
    *,
    remaining: Callable[[Optional[datetime]], Optional[float]] = remaining_seconds,
) -> Any:
    """在 deadline 内等待 awaitable；已过期则不启动它（关闭协程）并抛 asyncio.TimeoutError。"""
    left = remaining(deadline)
    if left is None:
        return await awaitable
    if left <= 0:
        close = getattr(awaitable, "close", None)
        if close is not None:
            close()
        raise asyncio.TimeoutError
    return await asyncio.wait_for(awaitable, timeout=left)


async def ensure_extract_strategy_profile(
    job_id: str,
    worker_id: str,
    attempts: int,
    profile: Dict[str, Any],
) -> Dict[str, Any]:
    row = await _rpc_row(
        "ensure_extract_strategy_profile",
        {
            "p_job_id": job_id,
            "p_worker_id": worker_id,
            "p_attempts": attempts,
            "p_profile": profile,
        },
    ) or {}
    return {"status": row.get("out_status"), "profile": row.get("out_profile")}


async def bind_capability_parse_result(
    job_id: str,
    worker_id: str,
    attempts: int,
) -> Dict[str, Any]:
    """固定或回读 Classify/Split 的输入绑定（迁移 063 / 064 RPC）。

    首次执行按 tenant + document 固定一份完整的 ParseResult 并带回其 data；之后的执行只读该绑定
    （本 Job 自己解析的绑定 reason=own_parse）。
    返回 {status, result_id, parse_data, reason}，status 为 bound / unavailable / invalid /
    stale / stale_token / not_found；只有 bound 带 ParseResult。
    """
    return _bound_input(await _rpc_row(
        "bind_capability_parse_result",
        {
            "p_job_id": job_id,
            "p_worker_id": worker_id,
            "p_attempts": attempts,
        },
    ))


async def bind_review_parse_result(
    job_id: str,
    worker_id: str,
    attempts: int,
    document_id: str,
) -> Dict[str, Any]:
    """按文档固定或回读 Review / Compare 的输入绑定（迁移 066）；返回与 bind_capability_parse_result 相同。"""
    return _bound_input(await _rpc_row(
        "bind_review_parse_result",
        {
            "p_job_id": job_id,
            "p_worker_id": worker_id,
            "p_attempts": attempts,
            "p_document_id": document_id,
        },
    ))


def _bound_input(row: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    row = row or {}
    return {
        "status": row.get("out_status"),
        "result_id": row.get("out_parse_result_id"),
        "parse_data": row.get("out_parse_data"),
        "reason": row.get("out_reason"),
    }


async def commit_capability_parse_result(
    job_id: str,
    worker_id: str,
    attempts: int,
    parse_data: Dict[str, Any],
    engine: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """写入本 Classify/Split Job 自己解析的结果并绑定（迁移 064）。

    返回 {status, result_id, reason}，status 为 bound / already_bound / invalid / stale_token / not_found。
    """
    return _written_parse(await _rpc_row(
        "commit_capability_parse_result",
        {
            "p_job_id": job_id,
            "p_worker_id": worker_id,
            "p_attempts": attempts,
            "p_parse_data": parse_data,
            "p_engine": engine,
        },
    ))


async def commit_review_parse_result(
    job_id: str,
    worker_id: str,
    attempts: int,
    document_id: str,
    parse_data: Dict[str, Any],
    engine: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """写入本 Review / Compare Job 为某份文档解析的结果并绑定（迁移 066）。"""
    return _written_parse(await _rpc_row(
        "commit_review_parse_result",
        {
            "p_job_id": job_id,
            "p_worker_id": worker_id,
            "p_attempts": attempts,
            "p_document_id": document_id,
            "p_parse_data": parse_data,
            "p_engine": engine,
        },
    ))


def _written_parse(row: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    row = row or {}
    return {
        "status": row.get("out_status"),
        "result_id": row.get("out_parse_result_id"),
        "reason": row.get("out_reason"),
    }


async def commit_capability_job(
    job_id: str,
    worker_id: str,
    attempts: int,
    outcome: str,
    *,
    error: Optional[str] = None,
    result_data: Any = None,
    engine: Optional[Dict[str, Any]] = None,
    parse_result_id: Optional[str] = None,
) -> Optional[str]:
    """Classify/Split 原子交卷（迁移 064 的定义；engine.usage 写入 processing_jobs.usage）。

    parse_result_id 是本次消费的 ParseResult：成功交卷必须与 Job 上固定的绑定一致，否则 invalid。
    失败交卷不看绑定，但同样经过认领校验——认领已失效的执行者连失败也写不进去。
    p_parse_result_id 总是发送：PostgREST 按具名参数匹配函数，漏发就匹配不到。
    """
    row = await _rpc_row(
        "commit_capability_job",
        {
            "p_job_id": job_id,
            "p_worker_id": worker_id,
            "p_attempts": attempts,
            "p_outcome": outcome,
            "p_error": error,
            "p_result_data": result_data,
            "p_engine": engine,
            "p_parse_result_id": parse_result_id,
        },
    )
    return (row or {}).get("out_status")


async def commit_review_job(
    job_id: str,
    worker_id: str,
    attempts: int,
    outcome: str,
    *,
    error: Optional[str] = None,
    result_data: Any = None,
    engine: Optional[Dict[str, Any]] = None,
    parse_result_id: Optional[str] = None,
) -> Optional[str]:
    """Review / Compare 原子交卷（迁移 066）：每份文档都有绑定才成功，其余同 commit_capability_job。"""
    row = await _rpc_row(
        "commit_review_job",
        {
            "p_job_id": job_id,
            "p_worker_id": worker_id,
            "p_attempts": attempts,
            "p_outcome": outcome,
            "p_error": error,
            "p_result_data": result_data,
            "p_engine": engine,
            "p_parse_result_id": parse_result_id,
        },
    )
    return (row or {}).get("out_status")


# 能力 → 原子交卷 RPC（store 上的函数名）。未知能力拒绝交卷（fail-closed）。
COMMIT_RPC: Dict[str, str] = {
    "parse": "commit_parse_job",
    "extract": "commit_extract_job",
    "classify": "commit_capability_job",
    "split": "commit_capability_job",
    "review": "commit_review_job",
    "compare": "commit_review_job",  # 多文档共用一个交卷函数
}


class JobExecution:
    """一次已认领 Processing Job 的执行上下文。

    - heartbeat：续租直到 stop；数据库拒绝续租，或超过陈旧阈值没能续上，即置 lost。
    - ensure_window：失锁 / 过期立即以控制失败中止。
    - request_gate：窗口检查 → 原子扣减一次请求额度 → 复查窗口。
    - update_stage / commit / commit_success / commit_failure：全部携带 Claim，失效令牌不落库。

    store 提供 Job Ledger 的同名函数（默认 services.jobs.ledger），属性在调用时解析；
    failure / remaining 是能力 handler 注入自己失败类型与时钟的接缝。
    """

    def __init__(
        self,
        claim: Claim,
        *,
        capability: Optional[str] = None,
        store: Optional[ModuleType] = None,
        lost: Optional[asyncio.Event] = None,
        deadline: Optional[datetime] = None,
        usage: Optional[Dict[str, int]] = None,
        failure: Callable[..., Exception] = ControlFailure,
        remaining: Callable[[Optional[datetime]], Optional[float]] = remaining_seconds,
    ):
        if capability is not None and capability not in COMMIT_RPC:
            raise ValueError(f"未登记交卷 RPC 的执行能力: {capability}")
        self.claim = claim
        self.capability = capability
        self._store = store if store is not None else sys.modules[__name__]
        self.lost = lost if lost is not None else asyncio.Event()
        self.deadline = deadline
        self._usage = usage
        self._failure = failure
        self._remaining = remaining

    @classmethod
    def from_job(cls, job: Optional[Mapping[str, Any]], **options: Any) -> Optional["JobExecution"]:
        """从已认领的 Job 行构造；Job 行不带可用认领身份时返回 None（无身份即无权写终态）。"""
        claim = Claim.from_job(job)
        if claim is None:
            return None
        return cls(claim, **options)

    @property
    def job_id(self) -> str:
        return self.claim.job_id

    @property
    def _label(self) -> str:
        return self.capability.title() if self.capability else "Job"

    # --- 执行窗口 ---

    def ensure_window(self, stage: str) -> Optional[float]:
        return ensure_execution_window(
            self.lost, self.deadline, stage,
            failure=self._failure, remaining=self._remaining,
        )

    async def _await_within_deadline(self, awaitable: Awaitable[Any]) -> Any:
        return await await_with_deadline(awaitable, self.deadline, remaining=self._remaining)

    # --- 心跳 ---

    async def heartbeat(self, stop: asyncio.Event, *, interval: float) -> None:
        """续租直到 stop 置位。

        数据库明确答复认领已不属于本次执行时立即置 lost。请求异常或一个间隔内没有答复只说明
        “不知道”，下个间隔再试；距上次成功续租满陈旧阈值（此后别的 Worker 可以重领）才置 lost，
        后续窗口检查一律中止。
        """
        from config.settings import settings

        job_id = self.claim.job_id
        stale_after = float(settings.DOC_WORKER_STALE_LOCK_SECONDS)
        loop = asyncio.get_running_loop()
        renewed_at = loop.time()
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=interval)
                return
            except asyncio.TimeoutError:
                pass
            sent_at = loop.time()
            try:
                renewed = await asyncio.wait_for(
                    self._store.renew_job_claim(
                        job_id, self.claim.worker_id, self.claim.attempts
                    ),
                    timeout=interval,
                )
            except Exception as exc:
                if loop.time() - renewed_at < stale_after:
                    logger.warning(
                        f"{self._label} 心跳续租异常，下个间隔重试: job_id={job_id} {type(exc).__name__}: {exc}"
                    )
                    continue
                logger.opt(exception=exc).error(
                    f"{self._label} 超过陈旧阈值未能续租，认领状态不可信: job_id={job_id}"
                )
                self.lost.set()
                return
            if not renewed:
                logger.warning(f"{self._label} 心跳续租失败，认领已失效: job_id={job_id}")
                self.lost.set()
                return
            renewed_at = sent_at

    # --- 请求预算 ---

    async def request_gate(self, stage: str) -> None:
        """请求闸门：窗口检查 → 原子扣减一次请求额度 → 复查窗口；任一控制失败立即中止。"""
        self.ensure_window(stage)
        try:
            consumed = await self._await_within_deadline(
                self._store.consume_extract_request(
                    self.claim.job_id, self.claim.worker_id, self.claim.attempts
                )
            )
        except asyncio.TimeoutError as exc:
            raise self._failure(DEADLINE_EXCEEDED, stage) from exc
        if not consumed.get("allowed"):
            raise self._failure(f"budget_{consumed.get('reason') or 'denied'}", stage)
        if self._usage is not None:
            used = consumed.get("requests_used")
            self._usage["requests"] = (
                int(used) if isinstance(used, int) else self._usage["requests"] + 1
            )
        self.ensure_window(stage)

    # --- 认领感知写入 ---

    async def update_stage(self, stage: str, **extra: Any) -> bool:
        """认领感知的阶段推进；返回 False 表示认领已失效、什么都没写。"""
        updated = await self._store.update_job_if_owned(
            self.claim.job_id, self.claim.worker_id, self.claim.attempts, stage, **extra
        )
        return bool(updated)

    async def _commit_raw(
        self, outcome: str, *, error: Optional[str] = None, **payload: Any,
    ) -> Optional[str]:
        """发出交卷 RPC，返回原始 out_status。RPC 异常原样上抛：响应不确定不等于没写进去。

        error 总是发送（含 None）：commit_parse_job 的参数没有 SQL DEFAULT（迁移 025），
        PostgREST 按具名参数调用，漏发一个就匹配不到函数。
        """
        if self.capability is None:
            raise RuntimeError("JobExecution 未绑定执行能力，不能交卷")
        rpc = getattr(self._store, COMMIT_RPC[self.capability])
        return await rpc(
            self.claim.job_id, self.claim.worker_id, self.claim.attempts, outcome,
            error=error, **payload,
        )

    async def commit(
        self, outcome: str, *, error: Optional[str] = None, **payload: Any,
    ) -> Optional[CommitStatus]:
        """认领感知交卷：数据库校验 (locked_by, attempts)，失效令牌什么都不会写。

        返回 None 表示 RPC 没有给出可识别的状态（未确认）。响应不确定（RPC 异常）时上抛，
        需要兜底的调用方用 commit_success。
        """
        return CommitStatus.of(await self._commit_raw(outcome, error=error, **payload))

    async def commit_failure(self, error: str, **payload: Any) -> Optional[CommitStatus]:
        """失败交卷：写不进去（RPC 异常 / 认领失效）只记日志，不再引发二次失败。"""
        try:
            return await self.commit("failed", error=error, **payload)
        except Exception as exc:
            logger.opt(exception=exc).error(
                f"{self._label} 失败交卷异常: job_id={self.claim.job_id}"
            )
            return None

    async def commit_success(
        self,
        payload: Any,
        *,
        confirm: Callable[[], Awaitable[Any]],
        existing: Callable[[], Awaitable[Any]],
        submit: Optional[Callable[[], Awaitable[Optional[str]]]] = None,
        **meta: Any,
    ) -> Any:
        """成功交卷；响应丢失时回读确认或重试同一交卷，绝不盲目标失败。

        confirm   回读确认：Job 已完成且产物在，返回产物值；否则返回 None。
        existing  读取已交卷的产物值（RPC 回 already_committed 时）。
        submit    发出交卷并返回 RPC 原始状态；缺省用本执行能力的交卷 RPC。抛异常只表示
                  响应不确定，不代表没写进去。

        返回本次执行应交回的结果；认领已失效或状态仍不确定时返回 None。expired 以控制失败
        中止，被拒的交卷以 commit_rejected 中止。
        """
        job_id, label = self.claim.job_id, self._label
        send = submit if submit is not None else (lambda: self._commit_raw("ok", **meta))
        try:
            raw = await send()
        except Exception as exc:
            logger.opt(exception=exc).warning(f"{label} 交卷响应不确定，回读确认: job_id={job_id}")
            try:
                confirmed = await confirm()
            except Exception as confirm_exc:
                logger.opt(exception=confirm_exc).error(
                    f"{label} 交卷确认读取失败，保持不确定状态: job_id={job_id}"
                )
                return None
            if confirmed is not None:
                return confirmed
            try:
                raw = await send()
            except Exception as retry_exc:
                logger.opt(exception=retry_exc).error(
                    f"{label} 交卷仍不确定，交由重领兜底: job_id={job_id}"
                )
                return None

        status = CommitStatus.of(raw)
        if status is CommitStatus.COMPLETED:
            return payload
        if status is CommitStatus.ALREADY_COMMITTED:
            try:
                return await existing()
            except Exception as confirm_exc:
                logger.opt(exception=confirm_exc).error(
                    f"{label} 已交卷但 Result 回读失败，保持不确定状态: job_id={job_id}"
                )
                return None
        if status is not None and status.is_unowned:
            logger.warning(f"{label} 交卷未生效: job_id={job_id} status={raw}")
            return None
        if status is CommitStatus.EXPIRED:
            raise self._failure(DEADLINE_EXCEEDED, "commit")
        raise self._failure("commit_rejected", str(raw))
