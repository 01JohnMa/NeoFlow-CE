"""Worker 中断后的任务恢复：续租容错、领取次数上限、认领循环不因单次异常退出。数据库全部打桩。"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from postgrest.exceptions import APIError

from config.settings import Settings, settings
from services.job_runner import JobRunner
from services.jobs import Claim, JobExecution

JOB_ID = "99999999-9999-4999-8999-999999999999"
CLAIM = Claim(job_id=JOB_ID, worker_id="worker-1", attempts=1)


def _execution(renew):
    return JobExecution(CLAIM, capability="parse", store=SimpleNamespace(renew_job_claim=renew))


def test_default_stale_threshold_is_heartbeat_sized():
    """陈旧阈值由心跳决定：须远小于抽取总时限，且容得下至少两次心跳（间隔下限 30 秒）。"""
    default = Settings.model_fields["DOC_WORKER_STALE_LOCK_SECONDS"].default
    assert default == 120
    assert default < Settings.model_fields["EXTRACT_TIMEOUT_SECONDS"].default


class TestHeartbeatTolerance:
    @pytest.mark.asyncio
    async def test_one_failed_renewal_keeps_the_claim(self, monkeypatch):
        monkeypatch.setattr(settings, "DOC_WORKER_STALE_LOCK_SECONDS", 120)
        stop = asyncio.Event()
        calls = []

        async def renew(*args):
            calls.append(args)
            if len(calls) == 1:
                raise RuntimeError("blip")
            stop.set()
            return True

        execution = _execution(renew)
        await asyncio.wait_for(execution.heartbeat(stop, interval=0.001), timeout=1)
        assert len(calls) == 2
        assert not execution.lost.is_set()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("hang", [False, True], ids=["raises", "never_answers"])
    async def test_failures_past_the_stale_threshold_lose_the_claim(self, monkeypatch, hang):
        monkeypatch.setattr(settings, "DOC_WORKER_STALE_LOCK_SECONDS", 0.2)
        calls = []

        async def renew(*args):
            calls.append(args)
            if hang:
                await asyncio.sleep(3600)
            raise RuntimeError("db down")

        execution = _execution(renew)
        started = asyncio.get_running_loop().time()
        await asyncio.wait_for(execution.heartbeat(asyncio.Event(), interval=0.02), timeout=2)
        assert execution.lost.is_set()
        assert asyncio.get_running_loop().time() - started >= 0.2
        assert len(calls) > 1

    @pytest.mark.asyncio
    async def test_rejection_loses_the_claim_at_once(self, monkeypatch):
        monkeypatch.setattr(settings, "DOC_WORKER_STALE_LOCK_SECONDS", 3600)
        renew = AsyncMock(return_value=False)
        execution = _execution(renew)
        await asyncio.wait_for(execution.heartbeat(asyncio.Event(), interval=0.001), timeout=1)
        assert execution.lost.is_set()
        renew.assert_awaited_once()


class TestClaimLimit:
    @staticmethod
    def _job(capability, attempts):
        return {
            "job_id": JOB_ID, "locked_by": "worker-1", "attempts": attempts,
            "status": "processing", "platform_invocation_id": "inv-1",
            "execution_spec": {"capability": capability, "spec_version": "1"},
        }

    @staticmethod
    async def _run(capability, attempts):
        handler = AsyncMock(return_value="ran")
        commits = {name: AsyncMock(return_value="failed") for name in (
            "commit_parse_job", "commit_extract_job", "commit_capability_job")}
        with patch.multiple("services.jobs", **commits), \
                patch("services.platform_model_client.model_access_mode", return_value="direct"):
            result = await JobRunner(handlers={capability: handler}).run(
                TestClaimLimit._job(capability, attempts))
        return result, handler, {name: mock for name, mock in commits.items() if mock.await_count}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("capability,limit,rpc", [
        ("parse", 3, "commit_parse_job"),
        ("extract", 2, "commit_extract_job"),
        ("classify", 3, "commit_capability_job"),
        ("split", 3, "commit_capability_job"),
    ])
    async def test_poisoned_job_is_failed_without_running(self, capability, limit, rpc):
        result, handler, commits = await self._run(capability, limit)
        assert result == "ran" and not commits

        result, handler, commits = await self._run(capability, limit + 1)
        assert result is None
        handler.assert_not_awaited()
        assert list(commits) == [rpc]
        call = commits[rpc].await_args
        assert call.args[:4] == (JOB_ID, "worker-1", limit + 1, "failed")
        assert call.kwargs["error"].startswith("attempts_exceeded")


def _queue_error():
    return APIError({"message": "schema cache reloading", "code": "PGRST002"})


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", ["claim", "failure_write"])
async def test_one_loop_error_leaves_the_other_loops_job_running(monkeypatch, failing):
    from workers import document_worker

    monkeypatch.setattr(document_worker.settings, "DOC_WORKER_CONCURRENCY", 2)
    monkeypatch.setattr(document_worker.settings, "DOC_WORKER_POLL_INTERVAL_SECONDS", 0.001)
    started, errored_twice, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
    claims = {"w-c1": 0, "w-c2": 0}

    async def claim(worker_id, stale_after):
        claims[worker_id] += 1
        if worker_id == "w-c1":
            if claims[worker_id] == 1:
                return {"job_id": "in-flight", "locked_by": worker_id, "attempts": 1}
            await asyncio.sleep(0.001)
            return None
        await started.wait()
        if claims[worker_id] >= 2:
            errored_twice.set()
        if failing == "claim":
            raise _queue_error()
        return {"job_id": "broken", "locked_by": worker_id, "attempts": 1}

    async def execute(job):
        if job["job_id"] == "broken":
            raise RuntimeError("boom")
        started.set()
        await errored_twice.wait()
        finished.set()

    with patch.object(document_worker.supabase_service, "initialize", new_callable=AsyncMock), \
            patch.object(document_worker, "claim_next_job", claim), \
            patch.object(document_worker, "execute_job", execute), \
            patch.object(document_worker, "update_job_if_owned", AsyncMock(side_effect=_queue_error())):
        worker = asyncio.create_task(document_worker.run_forever("w"))
        waiter = asyncio.create_task(finished.wait())
        await asyncio.wait({worker, waiter}, timeout=2, return_when=asyncio.FIRST_COMPLETED)
        assert finished.is_set() and not worker.done()
        worker.cancel()
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker


@pytest.mark.asyncio
async def test_parse_heartbeat_covers_the_commit(monkeypatch):
    """交卷（大结果写库）期间仍在续租，否则阈值内写不完就会被重领。"""
    from services import parse_service

    renewed = asyncio.Event()

    async def renew(*args):
        renewed.set()
        return True

    async def slow_commit(*args, **kwargs):
        renewed.clear()
        await asyncio.wait_for(renewed.wait(), timeout=1)
        return "completed"

    result = SimpleNamespace(to_dict=lambda: {})
    monkeypatch.setattr("services.supabase_service.supabase_service.get_document",
                        AsyncMock(return_value={"file_path": "synthetic.pdf"}))
    monkeypatch.setattr(parse_service, "get_parser_adapter", lambda params: None)
    monkeypatch.setattr(parse_service, "parse_with_retry", AsyncMock(return_value=result))
    monkeypatch.setattr(parse_service, "apply_parse_postprocess", lambda *args: None)
    monkeypatch.setattr(parse_service, "annotate_parse_provenance", lambda *args: None)
    original = JobExecution.heartbeat

    async def fast_heartbeat(self, stop, *, interval):
        await original(self, stop, interval=0.001)

    monkeypatch.setattr(JobExecution, "heartbeat", fast_heartbeat)
    job = {"job_id": JOB_ID, "locked_by": "worker-1", "attempts": 1, "document_ids": ["d"],
           "execution_spec": {"capability": "parse", "spec_version": "1"}}
    with patch("services.jobs.renew_job_claim", renew), \
            patch("services.jobs.update_job_if_owned", AsyncMock(return_value=True)), \
            patch("services.jobs.commit_parse_job", slow_commit):
        assert await parse_service.handle_parse_job(job) is result
