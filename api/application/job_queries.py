"""公共 v1 的任务查询用例：取任务、校验 ID 与可查询期、窗口内等终态、判定调用方可见。

路由只负责把结果装进响应头和状态码；这里的错误沿用合同层的 problem。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, List, Optional

from api.contract.v1 import is_expired, is_known_id, job_status, raise_problem
from api.dependencies.auth import CurrentUser
from services.jobs import get_job
from services.parse_request_service import parse_request_service
from services.public_v1_read_model import can_view_job

_TERMINAL = ("succeeded", "failed", "canceled")


async def poll_job(job_id: str, wait: Optional[float]) -> Dict[str, Any]:
    """按 ID 取任务；wait 给了窗口时，任务未终态就在窗口内每 0.5 秒回读，直到终态或窗口用完。"""
    if not is_known_id(job_id):
        raise_problem("JOB_NOT_FOUND", "任务不存在", 404, "任务不存在")
    job = await get_job(job_id)
    if not job:
        raise_problem("JOB_NOT_FOUND", "任务不存在", 404, "任务不存在")
    if is_expired(job):
        raise_problem("JOB_EXPIRED", "任务已过期", 404, "任务已过期，无法继续查询")
    if wait and job_status(job.get("status")) not in _TERMINAL:
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            await asyncio.sleep(min(0.5, deadline - time.monotonic()))
            job = await get_job(job_id) or job
            if job_status(job.get("status")) in _TERMINAL:
                break
    return job


async def visible_job(job: Dict[str, Any], user: CurrentUser) -> Dict[str, Any]:
    """调用方看不到的任务按不存在处理。"""
    if not await can_view_job(job, user):
        raise_problem("JOB_NOT_FOUND", "任务不存在", 404, "任务不存在")
    return job


async def await_batch_items(
    request_id: str, items: List[Dict[str, Any]], wait: Optional[float]
) -> List[Dict[str, Any]]:
    """批次条目：wait 给了窗口时，全部终态之前每 0.5 秒回读；窗口内没有全部终态就原样带回传入的条目。"""
    deadline = time.monotonic() + (wait or 0)
    while wait and time.monotonic() < deadline:
        current = await parse_request_service.list_request_items(request_id)
        if current and all(job_status(item.get("status")) in _TERMINAL for item in current):
            return current
        await asyncio.sleep(min(0.5, deadline - time.monotonic()))
    return items
