import asyncio
from unittest.mock import AsyncMock, patch

import httpx

import pytest

from tests.conftest import DOCUMENT_ID


@pytest.mark.asyncio
async def test_execute_job_delegates_to_job_runner():
    """worker 领取后统一交给 JobRunner seam 分发执行。"""
    from workers.document_worker import execute_job

    job = {
        "job_id": "job-single",
        "document_ids": [DOCUMENT_ID],
        "execution_spec": {"capability": "parse", "spec_version": "1"},
    }

    with patch("workers.document_worker.job_runner") as mock_runner:
        mock_runner.run = AsyncMock()

        await execute_job(job)

    mock_runner.run.assert_awaited_once_with(job)


@pytest.mark.asyncio
async def test_poll_once_claims_and_executes_one_job():
    """worker 单轮轮询应认领一个 job 并执行它。"""
    from workers.document_worker import poll_once

    job = {"job_id": "job-single", "document_ids": [DOCUMENT_ID]}

    with patch("workers.document_worker.claim_next_job", new_callable=AsyncMock, return_value=job) as mock_claim, \
         patch("workers.document_worker.execute_job", new_callable=AsyncMock) as mock_execute:
        did_work = await poll_once("worker-1")

    assert did_work is True
    mock_claim.assert_awaited_once()
    assert mock_claim.await_args.args[0] == "worker-1"
    mock_execute.assert_awaited_once_with(job)


@pytest.mark.asyncio
async def test_worker_recovers_from_queue_transport_failure():
    """A broken queue connection must not stop the worker; cancellation still stops it."""
    from workers import document_worker

    job = {"job_id": "queued-after-disconnect", "document_ids": [DOCUMENT_ID]}
    with patch.object(document_worker.supabase_service, "initialize", new_callable=AsyncMock), \
         patch.object(document_worker.settings, "DOC_WORKER_CONCURRENCY", 1), \
         patch.object(document_worker, "claim_next_job", new_callable=AsyncMock,
                      side_effect=[httpx.WriteError("Broken pipe"), job, asyncio.CancelledError()]) as claim, \
         patch.object(document_worker, "execute_job", new_callable=AsyncMock) as execute, \
         patch.object(document_worker.asyncio, "sleep", new_callable=AsyncMock) as sleep:
        with pytest.raises(asyncio.CancelledError):
            await document_worker.run_forever("worker-recovery-test")

    assert claim.await_count == 3
    assert claim.await_args.args[0] == "worker-recovery-test"
    execute.assert_awaited_once_with(job)
    sleep.assert_awaited_once()


def test_worker_loop_ids_single_loop_keeps_base_identity():
    """并发=1 时沿用原 worker_id,认领归属与历史部署保持一致。"""
    from workers.document_worker import worker_loop_ids

    assert worker_loop_ids("neoflow-aicenter-test", 1) == ["neoflow-aicenter-test"]


def test_worker_loop_ids_concurrent_loops_get_distinct_suffixes():
    """并发 N>1 时每条循环独立身份,数据库抢锁按行认领不会重复消费。"""
    from workers.document_worker import worker_loop_ids

    assert worker_loop_ids("w", 4) == ["w-c1", "w-c2", "w-c3", "w-c4"]
    assert worker_loop_ids("w", 0) == ["w"]


def test_main_enables_faulthandler_before_running():
    """原生崩溃（如 pdfium 段错误）要留下线程回溯；平台不注入 PYTHONFAULTHANDLER，所以由入口自己开。"""
    from workers import document_worker

    order = []

    def fake_run(coroutine):
        coroutine.close()
        order.append("run")

    with patch("workers.document_worker.faulthandler.enable", side_effect=lambda: order.append("enable")), \
            patch("workers.document_worker.asyncio.run", side_effect=fake_run):
        document_worker.main()

    assert order == ["enable", "run"]


@pytest.mark.asyncio
async def test_idle_loops_check_the_queue_at_staggered_times():
    """空闲时 4 条循环错开查队列:一个间隔内的查询均匀分布,而不是挤在同一刻。"""
    from workers import document_worker

    loop = asyncio.get_running_loop()
    seen = []

    async def empty_queue(worker_id, stale_after_seconds):
        seen.append((loop.time(), worker_id))

    with patch.object(document_worker.supabase_service, "initialize", new_callable=AsyncMock), \
         patch.object(document_worker.settings, "DOC_WORKER_CONCURRENCY", 4), \
         patch.object(document_worker.settings, "DOC_WORKER_POLL_INTERVAL_SECONDS", 0.4), \
         patch.object(document_worker, "claim_next_job", empty_queue):
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(document_worker.run_forever("w"), timeout=0.38)

    assert [worker for _, worker in seen] == ["w-c1", "w-c2", "w-c3", "w-c4"]
    gaps = [later - earlier for (earlier, _), (later, _) in zip(seen, seen[1:])]
    assert min(gaps) > 0.05
