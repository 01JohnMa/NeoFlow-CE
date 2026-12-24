"""Job Lifecycle Kernel 测试 — Claim 身份、stage/status 映射、执行窗口、认领感知交卷、Kernel 导出面。

数据库与 handler 全部打桩，不连任何在线服务。
"""

import asyncio
import ast
from contextlib import contextmanager, ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from config.settings import settings
from services import extract_service
from services import jobs as job_kernel
from services.job_runner import JobRunner
from services.jobs import ledger
from services.jobs.ledger import (
    CLAIM_LOST,
    COMMIT_RPC,
    DEADLINE_EXCEEDED,
    Claim,
    CommitStatus,
    ControlFailure,
    JobExecution,
    status_for_stage,
)
from services.parse_service import handle_parse_job

JOB_ID = "99999999-9999-4999-8999-999999999999"
DOCUMENT_ID = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
CLAIM = Claim(job_id=JOB_ID, worker_id="worker-1", attempts=2)
PARSE_SPEC = {
    "capability": "parse",
    "spec_version": "1",
    "effective_params": {"model_version": "vlm", "backend": "mineru-api"},
}


def _claimed_job(**overrides):
    """worker 认领后拿到的 Job 行：带 locked_by / attempts。"""
    job = {
        "job_id": JOB_ID,
        "document_ids": [DOCUMENT_ID],
        "tenant_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
        "status": "processing",
        "locked_by": "worker-1",
        "attempts": 2,
        "execution_spec": dict(PARSE_SPEC),
    }
    job.update(overrides)
    return job


def _store(**overrides):
    """绑定到 Job Ledger 同名函数的假 store：记录调用，不触达数据库。"""
    namespace = SimpleNamespace(
        renew_job_claim=AsyncMock(return_value=True),
        update_job_if_owned=AsyncMock(return_value=True),
        consume_extract_request=AsyncMock(
            return_value={"allowed": True, "reason": None, "requests_used": 1, "max_requests": 200}
        ),
        commit_parse_job=AsyncMock(return_value="completed"),
        commit_extract_job=AsyncMock(return_value="completed"),
    )
    vars(namespace).update(overrides)
    return namespace


def _execution(capability="parse", **options):
    options.setdefault("store", _store())
    return JobExecution(CLAIM, capability=capability, **options)


class _FakeQuery:
    """processing_jobs 的链式查询：记录 update 载荷与 eq 谓词。"""

    def __init__(self, data):
        self._data = data
        self.payload = None
        self.predicates = []

    def select(self, _columns):
        return self

    def update(self, payload):
        self.payload = payload
        return self

    def eq(self, column, value):
        self.predicates.append((column, value))
        return self

    def limit(self, _count):
        return self

    def execute(self):
        return SimpleNamespace(data=self._data)


def _fake_supabase(*, rows=None, rpc_rows=None):
    """返回 (client, table_query, rpc_calls)：rows 是表查询返回，rpc_rows 按函数名给 RPC 返回。"""
    query = _FakeQuery([] if rows is None else rows)
    rpc_calls = []

    def table(name):
        assert name == "processing_jobs", f"Job 写入只应经 processing_jobs，实际: {name}"
        return query

    def rpc(name, params):
        rpc_calls.append((name, params))
        response = (rpc_rows or {}).get(name, [])
        return SimpleNamespace(execute=lambda: SimpleNamespace(data=response))

    return SimpleNamespace(table=table, rpc=rpc), query, rpc_calls


def _use_client(client):
    return patch.object(ledger, "supabase_service", SimpleNamespace(client=client))


@contextmanager
def _parse_writes():
    """拦截 parse handler 可能用到的全部 Job 写入口。"""
    with ExitStack() as stack:
        yield SimpleNamespace(
            unowned=stack.enter_context(patch("services.jobs.update_job", new_callable=AsyncMock)),
            owned=stack.enter_context(patch("services.jobs.update_job_if_owned", new_callable=AsyncMock)),
            commit=stack.enter_context(patch("services.jobs.commit_parse_job", new_callable=AsyncMock)),
        )


class TestClaimIdentity:
    def test_claimed_row_yields_the_claim_triple(self):
        assert Claim.from_job(_claimed_job()) == CLAIM
        assert (CLAIM.job_id, CLAIM.worker_id, CLAIM.attempts) == (JOB_ID, "worker-1", 2)

    def test_each_reclaim_is_a_distinct_claim(self):
        """attempts 随每次认领递增：同一 worker 上一次的持有不能冒充这一次。"""
        earlier = Claim(job_id=JOB_ID, worker_id="worker-1", attempts=1)
        assert earlier != CLAIM
        assert len({earlier, CLAIM}) == 2

    @pytest.mark.parametrize(
        "job",
        [
            None,
            {},
            {"locked_by": "worker-1", "attempts": 2},
            {"job_id": "", "locked_by": "worker-1", "attempts": 2},
            {"job_id": JOB_ID, "attempts": 2},
            {"job_id": JOB_ID, "locked_by": None, "attempts": 2},
            {"job_id": JOB_ID, "locked_by": "", "attempts": 2},
            {"job_id": JOB_ID, "locked_by": 7, "attempts": 2},
            {"job_id": JOB_ID, "locked_by": "worker-1"},
            {"job_id": JOB_ID, "locked_by": "worker-1", "attempts": 0},
            {"job_id": JOB_ID, "locked_by": "worker-1", "attempts": -1},
            {"job_id": JOB_ID, "locked_by": "worker-1", "attempts": "x"},
        ],
    )
    def test_row_without_a_usable_claim_yields_none(self, job):
        assert Claim.from_job(job) is None

    def test_job_execution_without_claim_is_none(self):
        assert JobExecution.from_job({"job_id": JOB_ID}, capability="parse") is None


class TestStageStatusMapping:
    @pytest.mark.parametrize(
        "stage,status,progress",
        [
            ("queued", "queued", 0),
            ("pending", "queued", 5),
            ("parsing", "processing", 30),
            ("llm", "processing", 70),
            ("saving", "processing", 90),
            ("completed", "completed", 100),
            ("failed", "failed", -1),
            ("unlisted-stage", "processing", 0),
        ],
    )
    def test_stage_maps_to_one_status_and_progress(self, stage, status, progress):
        assert status_for_stage(stage) == status
        assert ledger.STAGE_PROGRESS.get(stage, 0) == progress

    def test_terminal_stage_releases_the_claim_and_sets_finished_at(self):
        with patch.object(ledger, "_utc_now_iso", return_value="2026-12-13T00:00:00"):
            payload = ledger._stage_payload("failed", error="boom")
        assert payload["status"] == "failed" and payload["stage"] == "failed"
        assert payload["error"] == "boom"
        assert payload["finished_at"] == "2026-12-13T00:00:00"
        assert payload["locked_by"] is None and payload["locked_at"] is None

    def test_in_flight_stage_keeps_the_claim(self):
        payload = ledger._stage_payload("saving")
        assert payload["status"] == "processing"
        assert "finished_at" not in payload and "locked_by" not in payload

    @pytest.mark.asyncio
    async def test_update_job_if_owned_carries_the_claim_predicates(self):
        client, query, _ = _fake_supabase(rows=[{"job_id": JOB_ID}])
        with _use_client(client):
            assert await ledger.update_job_if_owned(JOB_ID, "worker-1", 2, "saving") is True
        assert query.predicates == [
            ("job_id", JOB_ID), ("locked_by", "worker-1"), ("attempts", 2), ("status", "processing"),
        ]
        assert query.payload["status"] == "processing" and query.payload["stage"] == "saving"

    @pytest.mark.asyncio
    async def test_update_job_if_owned_reports_a_rejected_write(self):
        """谓词不匹配时数据库不返回行：认领已失效，什么都没写。"""
        client, query, _ = _fake_supabase(rows=[])
        with _use_client(client):
            rejected = await ledger.update_job_if_owned(JOB_ID, "worker-1", 1, "failed", error="boom")
        assert rejected is False
        assert query.payload["status"] == "failed"

    @pytest.mark.asyncio
    async def test_update_job_has_no_claim_predicate(self):
        client, query, _ = _fake_supabase(rows=[{"job_id": JOB_ID}])
        with _use_client(client):
            await ledger.update_job(JOB_ID, "failed", error="boom")
        assert query.predicates == [("job_id", JOB_ID)]

    @pytest.mark.asyncio
    async def test_renew_job_claim_only_touches_the_lease(self):
        client, query, _ = _fake_supabase(rows=[{"job_id": JOB_ID}])
        with _use_client(client):
            assert await ledger.renew_job_claim(JOB_ID, "worker-1", 2) is True
        assert query.predicates == [
            ("job_id", JOB_ID), ("locked_by", "worker-1"), ("attempts", 2), ("status", "processing"),
        ]
        assert set(query.payload) == {"locked_at", "updated_at"}


class TestLedgerRpc:
    @pytest.mark.asyncio
    async def test_commit_parse_job_sends_the_claim_and_returns_raw_status(self):
        client, _, calls = _fake_supabase(
            rpc_rows={"commit_parse_job": [{"out_status": "stale_token", "out_reason": "claim_ownership_lost"}]}
        )
        with _use_client(client):
            status = await ledger.commit_parse_job(JOB_ID, "worker-1", 2, "failed", error="boom")
        assert status == "stale_token"
        assert calls == [("commit_parse_job", {
            "p_job_id": JOB_ID, "p_worker_id": "worker-1", "p_attempts": 2,
            "p_outcome": "failed", "p_error": "boom", "p_parse_data": None,
        })]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "response,expected",
        [
            ([{"out_status": "already_committed"}], "already_committed"),
            ({"out_status": "expired"}, "expired"),
            ([], None),
        ],
    )
    async def test_commit_status_row_shape_is_tolerated(self, response, expected):
        client, _, _ = _fake_supabase(rpc_rows={"commit_extract_job": response})
        with _use_client(client):
            status = await ledger.commit_extract_job(JOB_ID, "worker-1", 2, "ok", extract_data={}, engine={})
        assert status == expected

    @pytest.mark.asyncio
    async def test_claim_next_job_returns_the_claim_source_row(self):
        row = {"job_id": JOB_ID, "locked_by": "worker-1", "attempts": 3, "stage": "pending", "progress": 5}
        client, _, calls = _fake_supabase(rpc_rows={"claim_next_processing_job": [row]})
        with _use_client(client):
            claimed = await ledger.claim_next_job("worker-1", 60)
        assert calls == [
            ("claim_next_processing_job", {"p_worker_id": "worker-1", "p_stale_after_seconds": 60})
        ]
        assert Claim.from_job(claimed) == Claim(job_id=JOB_ID, worker_id="worker-1", attempts=3)

    @pytest.mark.asyncio
    async def test_claim_next_job_returns_none_on_an_empty_queue(self):
        client, _, _ = _fake_supabase(rpc_rows={"claim_next_processing_job": []})
        with _use_client(client):
            assert await ledger.claim_next_job("worker-1") is None

    @pytest.mark.asyncio
    async def test_get_job_normalizes_the_row(self):
        client, _, _ = _fake_supabase(rows=[{"id": JOB_ID, "stage": "parsing"}])
        with _use_client(client):
            job = await ledger.get_job(JOB_ID)
        assert job["job_id"] == JOB_ID
        assert job["status"] == "queued" and job["progress"] == 30 and job["document_ids"] == []


class TestKernelExports:
    @pytest.mark.parametrize(
        "name",
        [
            "update_job", "update_job_if_owned", "commit_parse_job", "commit_extract_job",
            "renew_job_claim", "get_job", "claim_next_job", "create_job", "list_jobs",
            "ensure_extract_budget", "bind_extract_parse_result", "commit_extract_parse_result",
            "consume_extract_request", "STAGE_PROGRESS",
        ],
    )
    def test_kernel_names_are_the_ledger(self, name):
        assert getattr(job_kernel, name) is getattr(ledger, name)

    @pytest.mark.asyncio
    async def test_kernel_patch_is_seen_at_call_time(self):
        """parse handler 把 store 绑定到 services.jobs：patch 它的属性就替换了执行期看到的函数。"""
        stop = asyncio.Event()
        renewals = []

        async def renew(job_id, worker_id, attempts):
            renewals.append((job_id, worker_id, attempts))
            stop.set()
            return True

        with patch("services.jobs.renew_job_claim", renew):
            execution = JobExecution.from_job(_claimed_job(), capability="parse", store=job_kernel)
            await asyncio.wait_for(execution.heartbeat(stop, interval=0.001), timeout=1)

        assert renewals == [(JOB_ID, "worker-1", 2)]

    def test_ledger_does_not_import_the_api_layer(self):
        """Job 持久化归 services 所有：Job Ledger 不得反向依赖 api 层。"""
        tree = ast.parse(Path(ledger.__file__).read_text(encoding="utf-8"))
        modules = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules += [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                modules.append(node.module or "")
        assert not [module for module in modules if module.split(".")[0] == "api"]


class TestCommitStatus:
    @pytest.mark.parametrize(
        "raw,confirmed,unowned",
        [
            ("completed", True, False),
            ("failed", True, False),
            ("already_committed", True, False),
            ("stale", False, True),
            ("stale_token", False, True),
            ("not_found", False, True),
            ("expired", False, False),
            ("invalid", False, False),
        ],
    )
    def test_known_statuses(self, raw, confirmed, unowned):
        status = CommitStatus.of(raw)
        assert status == raw and str(status) == raw and f"{status}" == raw
        assert status.is_confirmed is confirmed
        assert status.is_unowned is unowned

    @pytest.mark.parametrize("raw", [None, "", "weird", 7])
    def test_unknown_status_is_unconfirmed(self, raw):
        assert CommitStatus.of(raw) is None


class TestExecutionWindow:
    @pytest.mark.asyncio
    async def test_lost_claim_stops_before_any_request(self):
        store = _store()
        execution = _execution(store=store)
        execution.lost.set()
        with pytest.raises(ControlFailure) as error:
            await execution.request_gate("context_query_plan")
        assert error.value.reason == CLAIM_LOST
        store.consume_extract_request.assert_not_called()

    @pytest.mark.asyncio
    async def test_expired_deadline_stops_and_names_the_stage(self):
        execution = _execution(deadline=datetime.now(timezone.utc) - timedelta(seconds=1))
        with pytest.raises(ControlFailure) as error:
            await execution.request_gate("first_pass")
        assert (error.value.reason, error.value.message) == (DEADLINE_EXCEEDED, "first_pass")

    def test_window_returns_remaining_seconds_or_none_without_deadline(self):
        future = datetime.now(timezone.utc) + timedelta(seconds=600)
        assert 0 < _execution(deadline=future).ensure_window("stage") <= 600
        assert _execution().ensure_window("stage") is None

    def test_handler_failure_type_and_clock_are_injected(self):
        execution = _execution(failure=extract_service.ExtractFailure, remaining=lambda deadline: 0.0)
        with pytest.raises(extract_service.ExtractFailure) as error:
            execution.ensure_window("unit-1")
        assert (error.value.reason, error.value.message) == (DEADLINE_EXCEEDED, "unit-1")

    @pytest.mark.asyncio
    async def test_request_gate_consumes_with_the_claim_then_counts_usage(self):
        store = _store()
        store.consume_extract_request = AsyncMock(
            return_value={"allowed": True, "reason": None, "requests_used": 7}
        )
        usage = {"requests": 0}
        await _execution(store=store, usage=usage).request_gate("first_pass")
        store.consume_extract_request.assert_awaited_once_with(JOB_ID, "worker-1", 2)
        assert usage["requests"] == 7

    @pytest.mark.asyncio
    async def test_denied_budget_stops_with_its_reason(self):
        store = _store()
        store.consume_extract_request = AsyncMock(
            return_value={"allowed": False, "reason": "requests_exhausted", "requests_used": 200}
        )
        with pytest.raises(ControlFailure) as error:
            await _execution(store=store).request_gate("first_pass")
        assert error.value.reason == "budget_requests_exhausted"

    @pytest.mark.asyncio
    async def test_window_is_rechecked_after_the_budget_rpc(self):
        """扣减额度期间可能失锁：复查不过就不发请求。"""
        lost = asyncio.Event()

        async def consume_then_lose_claim(*args):
            lost.set()
            return {"allowed": True, "reason": None, "requests_used": 1}

        store = _store(consume_extract_request=consume_then_lose_claim)
        with pytest.raises(ControlFailure) as error:
            await _execution(store=store, lost=lost).request_gate("first_pass")
        assert error.value.reason == CLAIM_LOST

    @pytest.mark.asyncio
    async def test_deadline_passing_before_the_budget_rpc_never_sends_it(self):
        ticks = []

        def remaining(deadline):
            ticks.append(1)
            return 600.0 if len(ticks) == 1 else 0.0

        async def consume(*args):  # pragma: no cover - 发出去即失败
            raise AssertionError("已过 deadline 的请求不得发出")

        store = _store(consume_extract_request=consume)
        with pytest.raises(ControlFailure) as error:
            await _execution(store=store, remaining=remaining).request_gate("first_pass")
        assert error.value.reason == DEADLINE_EXCEEDED


class TestExtractGateWrapper:
    """extract 的 RequestGate 签名不变，行为由 Kernel 提供；写操作仍解析本模块的 patch 点。"""

    @pytest.mark.asyncio
    async def test_gate_consumes_through_the_module_patch_point(self):
        consumed = AsyncMock(return_value={"allowed": True, "reason": None, "requests_used": 4})
        usage = {"requests": 0}
        with patch.object(extract_service, "consume_extract_request", consumed):
            gate = extract_service.RequestGate(JOB_ID, "worker-1", 2, asyncio.Event(), None, usage)
            await gate("first_pass")
        consumed.assert_awaited_once_with(JOB_ID, "worker-1", 2)
        assert usage["requests"] == 4

    @pytest.mark.asyncio
    async def test_lost_claim_stops_the_gate_with_the_handler_failure_type(self):
        lost = asyncio.Event()
        lost.set()
        with patch.object(extract_service, "consume_extract_request", new_callable=AsyncMock) as consumed:
            gate = extract_service.RequestGate(JOB_ID, "worker-1", 2, lost, None, {"requests": 0})
            with pytest.raises(extract_service.ExtractFailure) as error:
                await gate("first_pass")
        assert error.value.reason == CLAIM_LOST
        consumed.assert_not_called()


class TestHeartbeat:
    @pytest.mark.asyncio
    async def test_renews_with_the_claim_until_stopped(self):
        stop = asyncio.Event()
        renewals = []

        async def renew(job_id, worker_id, attempts):
            renewals.append((job_id, worker_id, attempts))
            stop.set()
            return True

        execution = _execution(store=_store(renew_job_claim=renew))
        await asyncio.wait_for(execution.heartbeat(stop, interval=0.001), timeout=1)
        assert renewals == [(JOB_ID, "worker-1", 2)]
        assert not execution.lost.is_set()

    @pytest.mark.asyncio
    async def test_rejected_renew_marks_the_claim_lost(self):
        execution = _execution(store=_store(renew_job_claim=AsyncMock(return_value=False)))
        await asyncio.wait_for(execution.heartbeat(asyncio.Event(), interval=0.001), timeout=1)
        assert execution.lost.is_set()
        with pytest.raises(ControlFailure) as error:
            execution.ensure_window("first_pass")
        assert error.value.reason == CLAIM_LOST

    @pytest.mark.asyncio
    async def test_renew_error_marks_the_claim_lost_without_raising(self, monkeypatch):
        """心跳任务不得把数据库异常抛回执行流：超过陈旧阈值仍续不上即停。"""
        monkeypatch.setattr(settings, "DOC_WORKER_STALE_LOCK_SECONDS", 0.01)
        execution = _execution(store=_store(renew_job_claim=AsyncMock(side_effect=RuntimeError("db down"))))
        await asyncio.wait_for(execution.heartbeat(asyncio.Event(), interval=0.001), timeout=1)
        assert execution.lost.is_set()

    @pytest.mark.asyncio
    async def test_extract_heartbeat_still_reads_the_module_level_patch_point(self):
        stop, lost = asyncio.Event(), asyncio.Event()

        async def renew(job_id, worker_id, attempts):
            stop.set()
            return True

        with patch.object(extract_service, "renew_job_claim", renew):
            await extract_service._heartbeat_until(
                stop, lost, job_id=JOB_ID, worker_id="worker-1", attempts=2, interval=0.001
            )
        assert not lost.is_set()


class TestClaimAwareCommit:
    @pytest.mark.asyncio
    async def test_commit_routes_to_the_capability_rpc_with_the_claim(self):
        store = _store()
        status = await _execution(store=store).commit("ok", parse_data={"markdown": "hello"})
        assert status is CommitStatus.COMPLETED
        assert status.is_confirmed
        store.commit_parse_job.assert_awaited_once_with(
            JOB_ID, "worker-1", 2, "ok", error=None, parse_data={"markdown": "hello"}
        )
        store.commit_extract_job.assert_not_called()

    @pytest.mark.asyncio
    async def test_error_is_always_sent_even_when_absent(self):
        """commit_parse_job 的参数没有 SQL DEFAULT（迁移 025）：PostgREST 按具名参数调用，漏发
        p_error 就匹配不到函数，成功交卷会在数据库侧整体失败。mock 看不出这一点，所以钉住形状。"""
        store = _store()
        await _execution(store=store).commit("ok", parse_data={})
        assert "error" in store.commit_parse_job.await_args.kwargs
        await _execution("extract", store=store).commit("ok", extract_data={}, engine={})
        assert "error" in store.commit_extract_job.await_args.kwargs

    @pytest.mark.asyncio
    async def test_extract_commit_passes_its_payload_through(self):
        store = _store()
        status = await _execution("extract", store=store).commit("ok", extract_data={"a": 1}, engine={})
        assert status is CommitStatus.COMPLETED
        store.commit_extract_job.assert_awaited_once_with(
            JOB_ID, "worker-1", 2, "ok", error=None, extract_data={"a": 1}, engine={}
        )

    @pytest.mark.asyncio
    async def test_unowned_commit_reports_the_database_verdict(self):
        store = _store(commit_parse_job=AsyncMock(return_value="stale_token"))
        status = await _execution(store=store).commit("failed", error="boom")
        assert status is CommitStatus.STALE_TOKEN
        assert not status.is_confirmed
        assert status.is_unowned

    @pytest.mark.asyncio
    async def test_unknown_status_is_unconfirmed(self):
        store = _store(commit_parse_job=AsyncMock(return_value="future-status"))
        assert await _execution(store=store).commit("ok", parse_data={}) is None

    @pytest.mark.asyncio
    async def test_uncertain_commit_response_is_raised_not_swallowed(self):
        """RPC 异常只说明响应不确定：交给 commit_success 回读，不能当成“没写进去”。"""
        store = _store(commit_parse_job=AsyncMock(side_effect=RuntimeError("timeout")))
        with pytest.raises(RuntimeError):
            await _execution(store=store).commit("ok", parse_data={})

    @pytest.mark.asyncio
    async def test_failure_commit_passes_the_error_and_never_raises(self):
        store = _store(commit_extract_job=AsyncMock(side_effect=RuntimeError("timeout")))
        execution = _execution("extract", store=store)
        assert await execution.commit_failure("boom: bang", engine={"usage": {}}) is None
        store.commit_extract_job.assert_awaited_once_with(
            JOB_ID, "worker-1", 2, "failed", error="boom: bang", engine={"usage": {}}
        )

    @pytest.mark.asyncio
    async def test_stage_update_needs_no_capability(self):
        """worker 的兜底失败写入不知道能力，只需要认领感知。"""
        store = _store()
        assert await JobExecution(CLAIM, store=store).update_stage("failed", error="boom") is True
        store.update_job_if_owned.assert_awaited_once_with(JOB_ID, "worker-1", 2, "failed", error="boom")

    def test_registered_capabilities_have_a_commit_rpc(self):
        """每个可执行能力都必须登记 claim-aware 原子交卷 RPC。"""
        assert set(COMMIT_RPC) == {"parse", "extract", "classify", "split", "review", "compare"}
        for capability in COMMIT_RPC:
            JobExecution(CLAIM, capability=capability)

    @pytest.mark.asyncio
    async def test_commit_without_a_capability_is_refused(self):
        with pytest.raises(RuntimeError):
            await JobExecution(CLAIM, store=_store()).commit("ok")

    @pytest.mark.asyncio
    async def test_default_store_is_the_ledger(self):
        with patch.object(ledger, "commit_parse_job", new_callable=AsyncMock, return_value="completed") as rpc:
            status = await JobExecution(CLAIM, capability="parse").commit("ok", parse_data={})
        assert status is CommitStatus.COMPLETED
        rpc.assert_awaited_once_with(JOB_ID, "worker-1", 2, "ok", error=None, parse_data={})


class TestLostResponseRecovery:
    @staticmethod
    def _readers(*, confirmed=None, stored=None):
        return AsyncMock(return_value=confirmed), AsyncMock(return_value=stored)

    @pytest.mark.asyncio
    async def test_completed_commit_returns_the_payload(self):
        confirm, existing = self._readers()
        result = await _execution().commit_success(
            {"v": 1}, submit=AsyncMock(return_value="completed"), confirm=confirm, existing=existing
        )
        assert result == {"v": 1}
        confirm.assert_not_called()
        existing.assert_not_called()

    @pytest.mark.asyncio
    async def test_lost_response_confirmed_by_readback_is_not_retried(self):
        confirm, existing = self._readers(confirmed={"v": 1})
        submit = AsyncMock(side_effect=[RuntimeError("timeout"), "completed"])
        result = await _execution().commit_success({"v": 1}, submit=submit, confirm=confirm, existing=existing)
        assert result == {"v": 1}
        assert submit.await_count == 1
        existing.assert_not_called()

    @pytest.mark.asyncio
    async def test_unconfirmed_response_retries_the_same_commit_once(self):
        """重试的是同一次成功交卷，绝不改写成失败。"""
        confirm, existing = self._readers()
        submit = AsyncMock(side_effect=RuntimeError("timeout"))
        result = await _execution().commit_success({"v": 1}, submit=submit, confirm=confirm, existing=existing)
        assert result is None
        assert submit.await_count == 2
        existing.assert_not_called()

    @pytest.mark.asyncio
    async def test_failed_confirmation_read_keeps_the_state_unknown(self):
        confirm, existing = self._readers()
        confirm.side_effect = RuntimeError("read failed")
        submit = AsyncMock(side_effect=RuntimeError("timeout"))
        result = await _execution().commit_success({"v": 1}, submit=submit, confirm=confirm, existing=existing)
        assert result is None
        assert submit.await_count == 1

    @pytest.mark.asyncio
    async def test_already_committed_returns_the_stored_result(self):
        confirm, existing = self._readers(stored={"v": "stored"})
        submit = AsyncMock(return_value="already_committed")
        result = await _execution().commit_success({"v": 1}, submit=submit, confirm=confirm, existing=existing)
        assert result == {"v": "stored"}
        confirm.assert_not_called()
        existing.assert_awaited_once_with()

    @pytest.mark.asyncio
    async def test_unreadable_stored_result_keeps_the_state_unknown(self):
        confirm, existing = self._readers()
        existing.side_effect = RuntimeError("result read failed")
        submit = AsyncMock(return_value="already_committed")
        result = await _execution().commit_success({"v": 1}, submit=submit, confirm=confirm, existing=existing)
        assert result is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("raw", ["stale", "stale_token", "not_found"])
    async def test_unowned_success_commit_touches_nothing(self, raw):
        confirm, existing = self._readers()
        submit = AsyncMock(return_value=raw)
        result = await _execution().commit_success({"v": 1}, submit=submit, confirm=confirm, existing=existing)
        assert result is None
        confirm.assert_not_called()
        existing.assert_not_called()

    @pytest.mark.asyncio
    async def test_expired_commit_is_a_deadline_failure_at_the_commit_stage(self):
        confirm, existing = self._readers()
        submit = AsyncMock(return_value="expired")
        with pytest.raises(ControlFailure) as error:
            await _execution().commit_success({"v": 1}, submit=submit, confirm=confirm, existing=existing)
        assert (error.value.reason, error.value.message) == (DEADLINE_EXCEEDED, "commit")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "raw,message", [("invalid", "invalid"), ("future-status", "future-status"), (None, "None")]
    )
    async def test_rejected_commit_keeps_the_raw_status(self, raw, message):
        confirm, existing = self._readers()
        submit = AsyncMock(return_value=raw)
        with pytest.raises(ControlFailure) as error:
            await _execution().commit_success({"v": 1}, submit=submit, confirm=confirm, existing=existing)
        assert (error.value.reason, error.value.message) == ("commit_rejected", message)

    @pytest.mark.asyncio
    async def test_submit_defaults_to_the_capability_rpc(self):
        store = _store()
        confirm, existing = self._readers()
        result = await _execution(store=store).commit_success(
            {"v": 1}, confirm=confirm, existing=existing, parse_data={"v": 1}
        )
        assert result == {"v": 1}
        store.commit_parse_job.assert_awaited_once_with(
            JOB_ID, "worker-1", 2, "ok", error=None, parse_data={"v": 1}
        )

    @pytest.mark.asyncio
    async def test_extract_success_commit_recovers_through_the_module_patch_points(self):
        """端到端走 extract 的包装：响应丢失 → 回读确认，不重试也不标失败。"""
        payload = {"report_no": "WT-8"}
        with patch.object(extract_service, "commit_extract_job",
                          AsyncMock(side_effect=RuntimeError("timeout"))) as commit, \
             patch.object(extract_service, "get_job",
                          AsyncMock(return_value={"job_id": JOB_ID, "status": "completed"})), \
             patch.object(extract_service, "result_service") as results:
            results.list_results = AsyncMock(return_value=[{"id": "res-1", "job_id": JOB_ID, "data": payload}])
            result = await extract_service._commit_success(JOB_ID, "worker-1", 2, payload, {"usage": {}})
        assert result == payload
        assert commit.await_count == 1
        assert commit.await_args.args[3] == "ok"


class TestNoUnownedTerminalWrite:
    """同一条规则（Claim.from_job）约束每个写终态的入口：没有可用 Claim 就什么都不写。"""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "overrides",
        [{"locked_by": None}, {"attempts": None}, {"attempts": 0}, {"attempts": "x"}],
    )
    async def test_parse_without_claim_writes_no_terminal_state(self, overrides):
        adapter = AsyncMock()
        with patch("services.parse_service.get_parser_adapter", return_value=adapter) as get_adapter, \
             _parse_writes() as writes:
            assert await handle_parse_job(_claimed_job(**overrides)) is None
        writes.unowned.assert_not_awaited()
        writes.owned.assert_not_awaited()
        writes.commit.assert_not_awaited()
        get_adapter.assert_not_called()

    @pytest.mark.asyncio
    async def test_parse_without_spec_and_without_claim_writes_nothing(self):
        with _parse_writes() as writes:
            assert await handle_parse_job({"job_id": JOB_ID, "document_ids": [DOCUMENT_ID]}) is None
        writes.unowned.assert_not_awaited()
        writes.owned.assert_not_awaited()
        writes.commit.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_parse_without_spec_fails_only_through_the_claim_aware_write(self):
        with _parse_writes() as writes:
            assert await handle_parse_job(_claimed_job(execution_spec=None)) is None
        writes.unowned.assert_not_awaited()
        writes.owned.assert_awaited_once_with(
            JOB_ID, "worker-1", 2, "failed", error="Parse Job 缺少执行规格（execution_spec）"
        )
        writes.commit.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_parse_with_a_stale_claim_cannot_fail_the_job(self):
        """谓词由数据库裁决：已被接管的 Job 不因迟到的执行者变成 failed。"""
        with _parse_writes() as writes:
            writes.owned.return_value = False
            assert await handle_parse_job(_claimed_job(execution_spec=None)) is None
        writes.unowned.assert_not_awaited()
        writes.owned.assert_awaited_once()
        writes.commit.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_extract_without_claim_writes_no_terminal_state(self):
        with patch.object(extract_service, "commit_extract_job", new_callable=AsyncMock) as commit, \
             patch.object(extract_service, "invoke_llm", new_callable=AsyncMock) as invoke:
            assert await extract_service.handle_extract_job(_claimed_job(locked_by=None)) is None
            assert await extract_service.handle_extract_job(_claimed_job(attempts=0)) is None
        commit.assert_not_awaited()
        invoke.assert_not_called()

    @pytest.mark.asyncio
    async def test_worker_without_claim_writes_no_terminal_state(self):
        from workers import document_worker

        with patch.object(document_worker, "update_job_if_owned", new_callable=AsyncMock) as owned:
            await document_worker._fail_job_if_owned({"job_id": JOB_ID, "attempts": 1}, "boom")
            stale = {"job_id": JOB_ID, "locked_by": "worker-1", "attempts": 0}
            await document_worker._fail_job_if_owned(stale, "boom")
        owned.assert_not_awaited()


class TestOwnedClaimKeepsWriting:
    """收紧的只是无主写入：持有有效 Claim 的执行照常交卷。"""

    @pytest.mark.asyncio
    async def test_parse_owned_failure_is_committed_with_the_claim(self):
        job = _claimed_job(execution_spec={**PARSE_SPEC, "spec_version": "99"})
        with patch("services.jobs.commit_parse_job", new_callable=AsyncMock, return_value="failed") as commit:
            assert await handle_parse_job(job) is None
        commit.assert_awaited_once_with(
            JOB_ID, "worker-1", 2, "failed", parse_data=None, error="不支持的执行规格版本: 99"
        )

    @pytest.mark.asyncio
    async def test_worker_owned_failure_is_written_with_the_claim(self):
        from workers import document_worker

        with patch.object(document_worker, "update_job_if_owned",
                          new_callable=AsyncMock, return_value=True) as owned:
            await document_worker._fail_job_if_owned(_claimed_job(), "boom")
        owned.assert_awaited_once_with(JOB_ID, "worker-1", 2, "failed", error="boom")

    @pytest.mark.asyncio
    async def test_extract_owned_failure_is_committed_with_the_claim(self):
        with patch("services.jobs.commit_extract_job",
                   new_callable=AsyncMock, return_value="failed") as commit:
            job = _claimed_job(attempts=99, execution_spec={"capability": "extract"},
                               platform_invocation_id="inv-1")
            assert await JobRunner().run(job) is None
        commit.assert_awaited_once()
        assert list(commit.await_args.args[:4]) == [JOB_ID, "worker-1", 99, "failed"]
        assert commit.await_args.kwargs["error"] == "attempts_exceeded: attempts=99"


class TestCapabilityInputBinding:
    """Classify/Split 的输入绑定与绑定感知交卷（迁移 063）：都带认领身份经 RPC，由数据库裁决。"""

    @pytest.mark.asyncio
    async def test_bind_sends_the_claim_and_returns_the_binding_row(self):
        client, _, calls = _fake_supabase(rpc_rows={"bind_capability_parse_result": [{
            "out_status": "bound", "out_parse_result_id": "parse-1",
            "out_parse_data": {"markdown": "hello"}, "out_reason": "existing_binding",
        }]})
        with _use_client(client):
            binding = await ledger.bind_capability_parse_result(JOB_ID, "worker-1", 2)
        assert calls == [("bind_capability_parse_result", {
            "p_job_id": JOB_ID, "p_worker_id": "worker-1", "p_attempts": 2,
        })]
        assert binding == {
            "status": "bound", "result_id": "parse-1",
            "parse_data": {"markdown": "hello"}, "reason": "existing_binding",
        }

    @pytest.mark.asyncio
    async def test_bind_without_a_row_is_unconfirmed_and_carries_no_input(self):
        client, _, _ = _fake_supabase(rpc_rows={"bind_capability_parse_result": []})
        with _use_client(client):
            binding = await ledger.bind_capability_parse_result(JOB_ID, "worker-1", 2)
        assert binding == {"status": None, "result_id": None, "parse_data": None, "reason": None}

    @pytest.mark.asyncio
    async def test_in_job_parse_is_written_and_bound_with_the_claim(self):
        client, _, calls = _fake_supabase(rpc_rows={"commit_capability_parse_result": [{
            "out_status": "bound", "out_parse_result_id": "parse-1", "out_reason": None,
        }]})
        with _use_client(client):
            committed = await ledger.commit_capability_parse_result(
                JOB_ID, "worker-1", 2, {"pages": []}, {"name": "mineru"})
        assert calls == [("commit_capability_parse_result", {
            "p_job_id": JOB_ID, "p_worker_id": "worker-1", "p_attempts": 2,
            "p_parse_data": {"pages": []}, "p_engine": {"name": "mineru"},
        })]
        assert committed == {"status": "bound", "result_id": "parse-1", "reason": None}

    @pytest.mark.asyncio
    async def test_review_functions_send_the_document_with_the_claim(self):
        client, _, calls = _fake_supabase(rpc_rows={
            "bind_review_parse_result": [{"out_status": "unavailable", "out_reason": "parse_result_missing"}],
            "commit_review_parse_result": [{"out_status": "bound", "out_parse_result_id": "parse-1"}],
            "commit_review_job": [{"out_status": "completed"}],
        })
        with _use_client(client):
            binding = await ledger.bind_review_parse_result(JOB_ID, "worker-1", 2, "doc-1")
            written = await ledger.commit_review_parse_result(
                JOB_ID, "worker-1", 2, "doc-1", {"pages": []}, {"name": "mineru"})
            status = await ledger.commit_review_job(
                JOB_ID, "worker-1", 2, "ok", result_data={"checks": []}, parse_result_id="parse-1")
        assert (binding["status"], written["result_id"], status) == ("unavailable", "parse-1", "completed")
        claim = {"p_job_id": JOB_ID, "p_worker_id": "worker-1", "p_attempts": 2}
        assert calls == [
            ("bind_review_parse_result", {**claim, "p_document_id": "doc-1"}),
            ("commit_review_parse_result", {
                **claim, "p_document_id": "doc-1", "p_parse_data": {"pages": []}, "p_engine": {"name": "mineru"}}),
            ("commit_review_job", {
                **claim, "p_outcome": "ok", "p_error": None, "p_result_data": {"checks": []},
                "p_engine": None, "p_parse_result_id": "parse-1"}),
        ]

    @pytest.mark.asyncio
    async def test_commit_always_sends_the_parse_result_id_with_the_claim(self):
        client, _, calls = _fake_supabase(rpc_rows={"commit_capability_job": [
            {"out_status": "invalid", "out_reason": "parse_binding_mismatch"},
        ]})
        with _use_client(client):
            status = await ledger.commit_capability_job(
                JOB_ID, "worker-1", 2, "ok",
                result_data={"label": "invoice"}, engine={"capability": "classify"},
                parse_result_id="parse-1",
            )
            await ledger.commit_capability_job(JOB_ID, "worker-1", 2, "failed", error="boom")
        assert status == "invalid"
        assert calls[0] == ("commit_capability_job", {
            "p_job_id": JOB_ID, "p_worker_id": "worker-1", "p_attempts": 2,
            "p_outcome": "ok", "p_error": None, "p_result_data": {"label": "invoice"},
            "p_engine": {"capability": "classify"}, "p_parse_result_id": "parse-1",
        })
        assert calls[1][1]["p_parse_result_id"] is None and "p_parse_result_id" in calls[1][1]

    @pytest.mark.asyncio
    async def test_capability_commit_routes_through_the_claim_with_the_binding(self):
        store = _store(commit_capability_job=AsyncMock(return_value="completed"))
        result = await _execution("classify", store=store).commit_success(
            {"label": "invoice"}, confirm=AsyncMock(), existing=AsyncMock(),
            result_data={"label": "invoice"}, engine={"capability": "classify"},
            parse_result_id="parse-1",
        )
        assert result == {"label": "invoice"}
        store.commit_capability_job.assert_awaited_once_with(
            JOB_ID, "worker-1", 2, "ok", error=None, result_data={"label": "invoice"},
            engine={"capability": "classify"}, parse_result_id="parse-1",
        )

    @pytest.mark.parametrize("name", ["bind_capability_parse_result", "commit_capability_job"])
    def test_capability_functions_are_the_ledger_in_kernel(self, name):
        assert getattr(job_kernel, name) is getattr(ledger, name)
