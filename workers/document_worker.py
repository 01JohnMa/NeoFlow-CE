"""文档处理独立 worker。

API 进程只负责创建 processing_jobs；本模块负责认领并执行重 OCR/VLM/LLM 任务。
"""

import asyncio
import faulthandler
import os
import socket
import sys
from types import ModuleType
from typing import Any, Dict, Optional

from loguru import logger

from services.jobs import claim_next_job, update_job_if_owned  # noqa: F401 - kept as a module-level patch point
from config.settings import settings
from services.job_runner import job_runner
from services.jobs import JobExecution
from services.supabase_service import supabase_service


def build_worker_id() -> str:
    if settings.DOC_WORKER_ID:
        return settings.DOC_WORKER_ID
    return f"{socket.gethostname()}:{os.getpid()}"


async def execute_job(job: Dict[str, Any]) -> None:
    await job_runner.run(job)


async def poll_once(worker_id: str) -> bool:
    job = await claim_next_job(worker_id, settings.DOC_WORKER_STALE_LOCK_SECONDS)
    if not job:
        return False

    logger.info(f"[worker={worker_id}] 认领任务: {job.get('job_id')}")
    try:
        await execute_job(job)
    except Exception as exc:
        logger.opt(exception=exc).error(f"[worker={worker_id}] 任务执行异常: {job.get('job_id')}")
        await _fail_job_if_owned(job, str(exc) or type(exc).__name__, exception=exc)
    return True


def _job_store() -> ModuleType:
    """Lifecycle Kernel 的写操作端口：本模块的全局名，调用时解析（既有测试 patch 点不变）。"""
    return sys.modules[__name__]


async def _fail_job_if_owned(job: Dict[str, Any], error: str, exception: Optional[Exception] = None) -> None:
    # 认领身份的判定与 parse / extract handler 同源（Claim.from_job）：没有可用 Claim 的执行
    # 不写终态，Job 可能正由另一个 attempt 执行。
    execution = JobExecution.from_job(job, store=_job_store())
    if execution is None:
        logger.error(
            "任务缺少认领信息，不写终态: "
            f"job_id={job.get('job_id')} worker={job.get('locked_by')} attempts={job.get('attempts')}"
        )
        return
    if not await execution.update_stage("failed", error=error):
        logger.warning(f"认领已失效，不写终态（可能已由新 attempt 接管）: job_id={execution.job_id}")


def worker_loop_ids(base_worker_id: str, concurrency: int) -> list[str]:
    """并发循环各自的认领身份:1 条用原 id,多条加 -c{N} 后缀。"""
    count = max(1, int(concurrency))
    if count == 1:
        return [base_worker_id]
    return [f"{base_worker_id}-c{i + 1}" for i in range(count)]


async def _poll_loop(loop_worker_id: str, start_delay: float = 0.0) -> None:
    """单条认领循环:单次迭代出任何异常都记录后继续,空转按轮询间隔休眠。"""
    if start_delay:
        await asyncio.sleep(start_delay)
    while True:
        try:
            did_work = await poll_once(loop_worker_id)
        except Exception as exc:
            # 异常穿出循环会让 gather 连带取消其他循环的在途任务；CancelledError 不是 Exception，照常传播。
            logger.opt(exception=exc).warning(f"worker 本轮领取或执行失败，将重试: {type(exc).__name__}: {exc}")
            await asyncio.sleep(settings.DOC_WORKER_POLL_INTERVAL_SECONDS)
            continue
        if not did_work:
            await asyncio.sleep(settings.DOC_WORKER_POLL_INTERVAL_SECONDS)


async def run_forever(worker_id: Optional[str] = None) -> None:
    """按 DOC_WORKER_CONCURRENCY 启动并发认领循环(默认 4,1 即原串行)。"""
    effective_worker_id = worker_id or build_worker_id()
    loop_ids = worker_loop_ids(effective_worker_id, settings.DOC_WORKER_CONCURRENCY)
    logger.info(f"文档 worker 启动: {effective_worker_id} concurrency={len(loop_ids)}")

    try:
        await supabase_service.initialize()
    except Exception as exc:
        logger.opt(exception=exc).warning("Supabase 初始化失败，worker 将在任务执行时继续尝试")

    if len(loop_ids) == 1:
        await _poll_loop(loop_ids[0])
        return
    # 各循环错开起跑:同时起跑会一起查队列再一起睡满间隔,新任务最多等一整个间隔;
    # 错开后总查询量不变,空闲时每隔「间隔/并发数」就有一条循环来查。
    step = settings.DOC_WORKER_POLL_INTERVAL_SECONDS / len(loop_ids)
    await asyncio.gather(*(_poll_loop(loop_id, index * step) for index, loop_id in enumerate(loop_ids)))


def main() -> None:
    # 原生崩溃（如 pdfium 段错误）时把各线程回溯写到 stderr。
    # 平台部署不注入 PYTHONFAULTHANDLER，所以在入口里开。
    faulthandler.enable()
    asyncio.run(run_forever())


if __name__ == "__main__":
    main()
