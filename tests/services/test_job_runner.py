"""JobRunner seam 测试 — 按 Configuration Type 分发、Revision 固定、legacy 兼容。"""

import importlib.util
from unittest.mock import AsyncMock, patch

import pytest
from types import SimpleNamespace

from tests.conftest import DOCUMENT_ID, TENANT_ID

REVISION_ID = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"
CONFIG_ID = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"


def _job(**overrides):
    job = {
        "job_id": "job-1",
        "document_ids": [DOCUMENT_ID],
        "configuration_revision_id": REVISION_ID,
        "tenant_id": TENANT_ID,
        "locked_by": "worker-1",
        "attempts": 1,
        "status": "processing",
    }
    job.update(overrides)
    return job


class TestDispatch:
    @pytest.mark.asyncio
    async def test_dispatches_by_configuration_type_and_pins_revision(self):
        from services.job_runner import JobRunner

        seen = {}

        async def fake_handler(*, job, revision, configuration):
            seen.update(job=job, revision=revision, configuration=configuration)
            return "ok"

        runner = JobRunner(handlers={
            "extract": fake_handler,
            "parse": AsyncMock(side_effect=AssertionError("不应分发到 parse")),
        })
        revision = {"id": REVISION_ID, "configuration_id": CONFIG_ID, "revision_number": 3}
        configuration = {"id": CONFIG_ID, "type": "extract", "status": "published"}

        with patch("services.job_runner.configuration_service") as mock_svc:
            mock_svc.get_revision = AsyncMock(return_value=revision)
            mock_svc.get_configuration = AsyncMock(return_value=configuration)
            result = await runner.run(_job())

        assert result == "ok"
        mock_svc.get_revision.assert_awaited_once_with(REVISION_ID)
        mock_svc.get_configuration.assert_awaited_once_with(CONFIG_ID)
        assert seen["revision"] == revision
        assert seen["configuration"] == configuration
        assert seen["job"]["configuration_revision_id"] == REVISION_ID

    @pytest.mark.asyncio
    async def test_unknown_handler_rejected(self):
        from services.job_runner import JobRunner, JobRunnerError

        runner = JobRunner(handlers={})
        revision = {"id": REVISION_ID, "configuration_id": CONFIG_ID}
        configuration = {"id": CONFIG_ID, "type": "parse", "status": "published"}

        with patch("services.job_runner.configuration_service") as mock_svc:
            mock_svc.get_revision = AsyncMock(return_value=revision)
            mock_svc.get_configuration = AsyncMock(return_value=configuration)
            with pytest.raises(JobRunnerError):
                await runner.run(_job())

    @pytest.mark.asyncio
    async def test_missing_revision_rejected(self):
        from services.job_runner import JobRunner, JobRunnerError

        runner = JobRunner(handlers={"extract": AsyncMock()})
        with patch("services.job_runner.configuration_service") as mock_svc:
            mock_svc.get_revision = AsyncMock(return_value=None)
            with pytest.raises(JobRunnerError):
                await runner.run(_job())

    @pytest.mark.asyncio
    async def test_job_without_execution_definition_rejected(self):
        """无 execution_spec 且无 Revision：来源不明，fail-closed 不回落旧抽取。"""
        from services.job_runner import JobRunner, JobRunnerError

        handler = AsyncMock()
        runner = JobRunner(handlers={"extract": handler})

        with patch("services.job_runner.configuration_service") as mock_svc:
            with pytest.raises(JobRunnerError):
                await runner.run(_job(configuration_revision_id=None))

        mock_svc.get_revision.assert_not_called()
        handler.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_execution_spec_dispatches_capability_without_revision(self):
        from services.job_runner import JobRunner

        handler = AsyncMock(return_value="parse-ok")
        runner = JobRunner(handlers={"parse": handler})
        job = _job(
            configuration_revision_id=None,
            execution_spec={
                "capability": "parse",
                "spec_version": "1",
                "effective_params": {"model_version": "vlm"},
            },
        )

        with patch("services.job_runner.configuration_service") as mock_svc:
            result = await runner.run(job)

        assert result == "parse-ok"
        mock_svc.get_revision.assert_not_called()
        assert handler.await_args.kwargs["revision"] is None
        assert handler.await_args.kwargs["configuration"] is None

    @pytest.mark.asyncio
    async def test_execution_spec_without_capability_rejected(self):
        from services.job_runner import JobRunner, JobRunnerError

        runner = JobRunner(handlers={"parse": AsyncMock()})
        with pytest.raises(JobRunnerError):
            await runner.run(_job(configuration_revision_id=None, execution_spec={"spec_version": "1"}))


class TestDefaultHandlers:
    def test_default_runner_registers_extract_and_parse(self):
        from services.job_runner import (
            CLASSIFY_CONFIGURATION_TYPE,
            EXTRACT_CONFIGURATION_TYPE,
            PARSE_CONFIGURATION_TYPE,
            SPLIT_CONFIGURATION_TYPE,
            JobRunner,
        )

        handlers = JobRunner().handlers
        assert EXTRACT_CONFIGURATION_TYPE in handlers
        assert PARSE_CONFIGURATION_TYPE in handlers
        assert CLASSIFY_CONFIGURATION_TYPE in handlers
        assert SPLIT_CONFIGURATION_TYPE in handlers
        assert "review" in handlers

    @pytest.mark.asyncio
    async def test_default_runner_dispatches_parse_jobs(self):
        from services.job_runner import JobRunner

        revision = {"id": REVISION_ID, "configuration_id": CONFIG_ID}
        configuration = {"id": CONFIG_ID, "type": "parse", "status": "published"}

        with patch("services.parse_service.handle_parse_job", new_callable=AsyncMock) as mock_handler, \
             patch("services.job_runner.configuration_service") as mock_svc:
            mock_handler.return_value = "parse-ok"
            mock_svc.get_revision = AsyncMock(return_value=revision)
            mock_svc.get_configuration = AsyncMock(return_value=configuration)

            result = await JobRunner().run(_job())

        assert result == "parse-ok"
        assert mock_handler.await_args.kwargs["configuration"]["type"] == "parse"


class TestExtractHandler:
    @pytest.mark.asyncio
    async def test_extract_handler_delegates_to_extract_service(self):
        """Extract handler 委托给 services.extract_service（#32 v3.1）。"""
        from services.job_runner import handle_extract_job

        job = _job()
        revision = {"id": REVISION_ID}
        configuration = {"type": "extract"}

        with patch(
            "services.extract_service.handle_extract_job",
            new_callable=AsyncMock,
            return_value={"report_no": "WT-1"},
        ) as mock_handle:
            result = await handle_extract_job(
                job=job, revision=revision, configuration=configuration
            )

        assert result == {"report_no": "WT-1"}
        mock_handle.assert_awaited_once_with(job, revision, configuration)


class TestPlatformInvocationBinding:
    """Relay 模式下的 Invocation 绑定。"""

    @pytest.mark.asyncio
    @pytest.mark.skipif(
        importlib.util.find_spec("ai_center_runtime") is None,
        reason="开放档不安装公司模型 SDK，Invocation 绑定由 SDK 实现",
    )
    @pytest.mark.parametrize("kind", ["extract", "classify", "split", "review"])
    async def test_binds_platform_invocation_during_handler(self, kind):
        from services import platform_model_client
        from services.job_runner import JobRunner

        async def fake_handler(*, job, revision, configuration):
            return platform_model_client.current_invocation_id()

        runner = JobRunner(handlers={kind: fake_handler})
        with patch(
            "services.platform_model_client.model_access_mode", return_value="relay"
        ), patch("services.job_runner.configuration_service") as mock_svc:
            mock_svc.get_revision = AsyncMock(
                return_value={"id": REVISION_ID, "configuration_id": CONFIG_ID}
            )
            mock_svc.get_configuration = AsyncMock(
                return_value={"id": CONFIG_ID, "type": kind}
            )
            result = await runner.run(
                _job(platform_invocation_id="invocation-platform-1")
            )
        assert result == "invocation-platform-1"
        assert platform_model_client.current_invocation_id() is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kind", ["extract", "classify", "split", "review"])
    async def test_relay_mode_rejects_model_job_without_invocation(self, kind):
        from services.job_runner import JobRunner, JobRunnerError

        async def fake_handler(*, job, revision, configuration):  # pragma: no cover
            raise AssertionError("不应执行")

        runner = JobRunner(handlers={kind: fake_handler})
        with patch(
            "services.platform_model_client.model_access_mode", return_value="relay"
        ), patch("services.job_runner.configuration_service") as mock_svc:
            mock_svc.get_revision = AsyncMock(
                return_value={"id": REVISION_ID, "configuration_id": CONFIG_ID}
            )
            mock_svc.get_configuration = AsyncMock(
                return_value={"id": CONFIG_ID, "type": kind}
            )
            with pytest.raises(JobRunnerError, match="MODEL_INVOCATION_MISSING"):
                await runner.run(_job())

    @pytest.mark.asyncio
    async def test_direct_mode_allows_job_without_invocation(self):
        from services.job_runner import JobRunner

        async def fake_handler(*, job, revision, configuration):
            return "ok"

        runner = JobRunner(handlers={"extract": fake_handler})
        with patch(
            "services.platform_model_client.model_access_mode", return_value="direct"
        ), patch("services.job_runner.configuration_service") as mock_svc:
            mock_svc.get_revision = AsyncMock(
                return_value={"id": REVISION_ID, "configuration_id": CONFIG_ID}
            )
            mock_svc.get_configuration = AsyncMock(
                return_value={"id": CONFIG_ID, "type": "extract"}
            )
            assert await runner.run(_job()) == "ok"


RESULT = {"category": "invoice", "confidence": "high", "reason": "发票", "source_pages": [1],
          "pages_read": 1, "page_count": 1}
PARSE_DATA = {"markdown": "invoice", "pages": []}
BOUND = {"status": "bound", "result_id": "parse-1", "parse_data": PARSE_DATA, "reason": "existing_binding"}
UNBOUND = {"status": None, "result_id": None, "parse_data": None, "reason": None}
USAGE = {"input_tokens": 7, "output_tokens": 3, "model_requests": 1}
NO_USAGE = {"input_tokens": 0, "output_tokens": 0, "model_requests": 0}


def _outcome(result=None):
    from services.document_sorting import SortOutcome

    return SortOutcome(result=dict(result or RESULT), usage=dict(USAGE), trace={"windows": []})


def _capability_store(**overrides):
    """Classify/Split handler 经 services.jobs 包看到的 Job 写入口；默认是有效认领下的顺利路径。"""
    from types import SimpleNamespace

    store = SimpleNamespace(
        update_job_if_owned=AsyncMock(return_value=True),
        update_job=AsyncMock(),
        renew_job_claim=AsyncMock(return_value=True),
        bind_capability_parse_result=AsyncMock(return_value=dict(BOUND)),
        commit_capability_job=AsyncMock(return_value="completed"),
        commit_capability_parse_result=AsyncMock(
            return_value={"status": "bound", "result_id": "parse-own", "reason": None}),
        get_job=AsyncMock(return_value={"job_id": "job-1", "status": "processing"}),
    )
    vars(store).update(overrides)
    return store


def _binding(status, reason):
    return dict(UNBOUND, status=status, reason=reason)


async def _run_capability(store, *, kind="classify", run=None, stored=None, job=None, interval=600.0):
    """在隔离的写入口下执行 Classify/Split handler。

    返回 (handler 结果, 模型调用, Result 回读)；心跳间隔默认长到一次测试内不会续租。
    """
    from contextlib import ExitStack
    from types import SimpleNamespace

    run = run if run is not None else AsyncMock(return_value=_outcome())
    readback = AsyncMock(return_value=list(stored or []))
    with ExitStack() as stack:
        for name in (
            "update_job_if_owned", "update_job", "renew_job_claim",
            "bind_capability_parse_result", "commit_capability_job", "get_job",
            "commit_capability_parse_result",
        ):
            stack.enter_context(patch(f"services.jobs.{name}", getattr(store, name)))
        stack.enter_context(
            patch("services.result_service.result_service", SimpleNamespace(list_results=readback))
        )
        stack.enter_context(patch(f"services.document_sorting.{kind}_document", run))
        stack.enter_context(
            patch("services.job_runner._capability_heartbeat_interval", return_value=interval)
        )
        from services.job_runner import handle_classify_job, handle_split_job

        handler = handle_classify_job if kind == "classify" else handle_split_job
        result = await handler(
            job=job if job is not None else _spec_job(RULES, kind),
        )
    return SimpleNamespace(result=result, run=run, readback=readback)


class TestParseResultCapabilityLifecycle:
    """Classify/Split 直接执行统一走 JobExecution：心跳、失锁停止、失败不冒领、交卷不确定回读。"""

    @pytest.mark.asyncio
    async def test_heartbeat_renews_the_claim_while_the_model_runs(self):
        import asyncio

        renewed = asyncio.Event()
        renewals = []

        async def renew(job_id, worker_id, attempts):
            renewals.append((job_id, worker_id, attempts))
            renewed.set()
            return True

        async def slow_classify(**kwargs):
            await asyncio.wait_for(renewed.wait(), timeout=1)
            return _outcome()

        store = _capability_store(renew_job_claim=renew)
        seen = await _run_capability(store, run=slow_classify, interval=0.001)
        assert seen.result == RESULT
        assert renewals and set(renewals) == {("job-1", "worker-1", 1)}
        # handler 返回后心跳随之停止，不再有续租。
        count = len(renewals)
        await asyncio.sleep(0.02)
        assert len(renewals) == count

    @pytest.mark.asyncio
    async def test_lost_lease_cancels_the_model_call_and_writes_no_terminal_state(self):
        import asyncio

        cancelled = []

        async def hanging_classify(**kwargs):
            try:
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                cancelled.append(True)
                raise
            return _outcome()

        store = _capability_store(renew_job_claim=AsyncMock(return_value=False))
        seen = await asyncio.wait_for(
            _run_capability(store, run=hanging_classify, interval=0.001), timeout=5
        )
        assert seen.result is None and cancelled == [True]
        store.commit_capability_job.assert_not_awaited()
        store.update_job.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_claim_lost_before_the_commit_skips_the_commit(self):
        from services import jobs as job_kernel

        executions = []
        original = job_kernel.JobExecution.from_job

        def record(job, **options):
            execution = original(job, **options)
            executions.append(execution)
            return execution

        async def lose_then_finish(**kwargs):
            executions[0].lost.set()
            return _outcome()

        store = _capability_store()
        with patch.object(job_kernel.JobExecution, "from_job", side_effect=record):
            seen = await _run_capability(store, run=lose_then_finish)
        assert seen.result is None
        store.commit_capability_job.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "status,reason,error",
        [
            ("invalid", "parse_binding_out_of_scope", "parse_binding_out_of_scope"),
        ],
    )
    async def test_unusable_input_fails_only_through_the_claim_aware_commit(self, status, reason, error):
        store = _capability_store(
            bind_capability_parse_result=AsyncMock(return_value=_binding(status, reason)),
            commit_capability_job=AsyncMock(return_value="failed"),
        )
        seen = await _run_capability(store)
        assert seen.result is None
        seen.run.assert_not_awaited()
        store.commit_capability_job.assert_awaited_once()
        assert store.commit_capability_job.await_args.args[3] == "failed"
        assert error in store.commit_capability_job.await_args.kwargs["error"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "status,reason",
        [
            ("stale", "claim_ownership_lost"),
            ("stale_token", "claim_ownership_lost"),
            ("not_found", "job_unknown"),
        ],
    )
    async def test_claim_no_longer_owned_reads_no_input_and_writes_nothing(self, status, reason):
        store = _capability_store(
            bind_capability_parse_result=AsyncMock(return_value=_binding(status, reason))
        )
        seen = await _run_capability(store)
        assert seen.result is None
        seen.run.assert_not_awaited()
        store.commit_capability_job.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_model_failure_is_committed_with_the_claim(self):
        store = _capability_store(commit_capability_job=AsyncMock(return_value="failed"))
        seen = await _run_capability(store, run=AsyncMock(side_effect=RuntimeError("boom")))
        assert seen.result is None
        store.commit_capability_job.assert_awaited_once_with(
            "job-1", "worker-1", 1, "failed", error="boom",
            engine={"capability": "classify", "usage": NO_USAGE})

    @pytest.mark.asyncio
    async def test_failure_on_a_lost_claim_is_not_retried_through_an_unowned_write(self):
        """失败不冒领：数据库判失败效令牌后，执行者不得改走无认领校验的写入去补一个 failed。"""
        store = _capability_store(commit_capability_job=AsyncMock(return_value="stale_token"))
        seen = await _run_capability(store, run=AsyncMock(side_effect=RuntimeError("boom")))
        assert seen.result is None
        store.commit_capability_job.assert_awaited_once()
        store.update_job.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_lost_commit_response_is_resolved_by_readback(self):
        """交卷已生效但响应丢失：回读确认，不重发，也不标失败。"""
        commit = AsyncMock(side_effect=[RuntimeError("timeout"), "completed"])
        store = _capability_store(
            commit_capability_job=commit,
            get_job=AsyncMock(return_value={"job_id": "job-1", "status": "completed"}),
        )
        seen = await _run_capability(
            store, stored=[{"id": "res-1", "job_id": "job-1", "data": dict(RESULT)}]
        )
        assert seen.result == RESULT
        assert commit.await_count == 1 and commit.await_args.args[3] == "ok"
        seen.readback.assert_awaited_once_with(
            job_id="job-1", tenant_id=TENANT_ID, sample_key="default", limit=1
        )

    @pytest.mark.asyncio
    async def test_unconfirmed_commit_retries_the_same_success_and_never_marks_failure(self):
        """回读也不能确认时，重发的是同一次成功交卷：绝不改标失败，交给失锁重领兜底。"""
        commit = AsyncMock(side_effect=RuntimeError("timeout"))
        store = _capability_store(commit_capability_job=commit)
        seen = await _run_capability(store)
        assert seen.result is None
        assert [call.args[3] for call in commit.await_args_list] == ["ok", "ok"]
        assert {call.kwargs["parse_result_id"] for call in commit.await_args_list} == {"parse-1"}
        assert {call.kwargs["error"] for call in commit.await_args_list} == {None}

    @pytest.mark.asyncio
    async def test_replay_after_a_lost_response_returns_the_stored_result(self):
        store = _capability_store(commit_capability_job=AsyncMock(return_value="already_committed"))
        stored = {"category": "stored-by-earlier-attempt"}
        seen = await _run_capability(
            store, stored=[{"id": "res-1", "job_id": "job-1", "data": stored}]
        )
        assert seen.result == stored
        seen.run.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_rejected_success_commit_is_failed_only_after_a_definite_rejection(self):
        commit = AsyncMock(side_effect=["invalid", "failed"])
        store = _capability_store(commit_capability_job=commit)
        seen = await _run_capability(store)
        assert seen.result is None
        assert [call.args[3] for call in commit.await_args_list] == ["ok", "failed"]
        assert "commit_rejected" in commit.await_args_list[1].kwargs["error"]

    @pytest.mark.asyncio
    async def test_split_shares_the_lifecycle(self):
        segments = {"page_count": 1, "segments": [], "omitted_pages": [1]}
        store = _capability_store()
        seen = await _run_capability(store, kind="split", run=AsyncMock(return_value=_outcome(segments)))
        assert seen.result == segments
        assert store.commit_capability_job.await_args.kwargs["engine"]["capability"] == "split"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("overrides", [{"locked_by": None}, {"attempts": 0}])
    async def test_without_a_claim_nothing_is_read_or_written(self, overrides):
        store = _capability_store()
        seen = await _run_capability(store, job=_job(**overrides))
        assert seen.result is None
        store.update_job_if_owned.assert_not_awaited()
        store.bind_capability_parse_result.assert_not_awaited()
        store.commit_capability_job.assert_not_awaited()
        seen.run.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_several_documents_are_refused_before_any_input_is_read(self):
        store = _capability_store(commit_capability_job=AsyncMock(return_value="failed"))
        seen = await _run_capability(store, job=_job(document_ids=[DOCUMENT_ID, "another-document"]))
        assert seen.result is None
        store.bind_capability_parse_result.assert_not_awaited()
        store.commit_capability_job.assert_awaited_once()
        assert store.commit_capability_job.await_args.args[3] == "failed"


def _parsed(pages=1):
    from services.parse_result import Page, ParseResult

    return ParseResult(
        pages=[Page(page_no=n, width=1, height=1) for n in range(1, pages + 1)],
        engine={"name": "fake"},
    )


def _spec_job(rules, kind="classify"):
    return _job(
        configuration_revision_id=None,
        execution_spec={
            "capability": kind,
            "spec_version": "1",
            "effective_params": {"rules": rules, "parse_params": {"model_version": "vlm", "page_ranges": None}},
            "template": None,
        },
    )


RULES = {"categories": [{"name": "invoice", "description": None}], "instructions": None, "max_pages": None}


@pytest.fixture
def parser():
    """任务内解析的外部依赖：文档行、解析器和页数。"""
    from types import SimpleNamespace

    parse = AsyncMock(return_value=_parsed())
    with patch("services.supabase_service.supabase_service.get_document",
               new_callable=AsyncMock, return_value={"file_path": "/tmp/a.pdf"}), \
         patch("services.parser_adapter.parse_with_retry", parse), \
         patch("services.parser_adapter.get_parser_adapter"), \
         patch("services.job_runner._pdf_pages", return_value=5):
        yield SimpleNamespace(parse=parse)


class TestSortingInput:
    @pytest.mark.asyncio
    async def test_a_reused_parse_is_reported_and_consumed(self):
        store = _capability_store()
        seen = await _run_capability(store)
        assert seen.result == RESULT
        store.bind_capability_parse_result.assert_awaited_once_with("job-1", "worker-1", 1)
        store.commit_capability_parse_result.assert_not_awaited()
        assert seen.run.await_args.kwargs["parse_data"] == PARSE_DATA
        assert seen.run.await_args.kwargs["rules"]["categories"] == [{"name": "invoice", "description": None}]
        commit = store.commit_capability_job.await_args
        assert commit.args[3] == "ok"
        assert commit.kwargs["parse_result_id"] == "parse-1"
        assert commit.kwargs["engine"] == {
            "capability": "classify", "parse_source": "reused", "usage": USAGE, "trace": {"windows": []}}

    @pytest.mark.asyncio
    async def test_retry_reading_its_own_parse_still_says_parsed(self):
        store = _capability_store(
            bind_capability_parse_result=AsyncMock(return_value=dict(BOUND, reason="own_parse")))
        await _run_capability(store)
        assert store.commit_capability_job.await_args.kwargs["engine"]["parse_source"] == "parsed"

    @pytest.mark.asyncio
    async def test_missing_parse_is_parsed_in_this_job_from_the_frozen_spec(self, parser):
        store = _capability_store(
            bind_capability_parse_result=AsyncMock(return_value=_binding("unavailable", "parse_result_missing")))
        seen = await _run_capability(store, job=_spec_job(RULES))
        assert seen.result == RESULT
        params = parser.parse.await_args.args[2]
        assert params["model_version"] == "vlm" and params["page_ranges"] is None
        data = store.commit_capability_parse_result.await_args.args[3]
        assert data["engine"]["coverage"]["requested_page_numbers"] is None
        assert seen.run.await_args.kwargs["parse_data"] == data
        commit = store.commit_capability_job.await_args.kwargs
        assert commit["parse_result_id"] == "parse-own"
        assert commit["engine"]["parse_source"] == "parsed"
        assert [c.args[3] for c in store.update_job_if_owned.await_args_list] == ["parsing", "llm"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("max_pages,expected", [(2, "1-2"), (1, "1"), (5, None), (9, None)])
    async def test_classify_max_pages_parses_only_the_first_pages(self, parser, max_pages, expected):
        store = _capability_store(
            bind_capability_parse_result=AsyncMock(return_value=_binding("unavailable", "parse_result_missing")))
        seen = await _run_capability(store, job=_spec_job(dict(RULES, max_pages=max_pages)))
        assert parser.parse.await_args.args[2]["page_ranges"] == expected
        # 只解析了前 N 页时，结果的页数仍是整份文件的页数
        assert seen.result["page_count"] == (5 if expected else 1)

    @pytest.mark.asyncio
    async def test_a_lost_response_of_the_parse_commit_is_resent(self, parser):
        store = _capability_store(
            bind_capability_parse_result=AsyncMock(return_value=_binding("unavailable", "parse_result_missing")),
            commit_capability_parse_result=AsyncMock(side_effect=[
                RuntimeError("timeout"), {"status": "already_bound", "result_id": "parse-own", "reason": None}]),
        )
        seen = await _run_capability(store, job=_spec_job(RULES))
        assert seen.result == RESULT
        assert store.commit_capability_parse_result.await_count == 2

    @pytest.mark.asyncio
    async def test_claim_lost_during_parsing_cancels_it_and_writes_nothing(self, parser):
        import asyncio

        async def hanging(*args, **kwargs):
            await asyncio.sleep(5)

        parser.parse.side_effect = hanging
        store = _capability_store(
            bind_capability_parse_result=AsyncMock(return_value=_binding("unavailable", "parse_result_missing")),
            renew_job_claim=AsyncMock(return_value=False))
        seen = await asyncio.wait_for(
            _run_capability(store, job=_spec_job(RULES), interval=0.001), timeout=5)
        assert seen.result is None
        seen.run.assert_not_awaited()
        store.commit_capability_parse_result.assert_not_awaited()
        store.commit_capability_job.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_parse_failure_fails_the_job(self, parser):
        parser.parse.side_effect = RuntimeError("解析服务不可用")
        store = _capability_store(
            bind_capability_parse_result=AsyncMock(return_value=_binding("unavailable", "parse_result_missing")),
            commit_capability_job=AsyncMock(return_value="failed"))
        await _run_capability(store, job=_spec_job(RULES))
        assert store.commit_capability_job.await_args.kwargs["error"] == "解析服务不可用"


class TestSortingModelCall:
    @pytest.mark.asyncio
    async def test_invoke_is_deterministic_retried_and_counted_even_when_the_job_fails(self):
        import httpx

        from services.document_sorting import SortingError
        from services.llm_invoke import LLMResult

        reply = LLMResult(content="{}", finish_reason="stop", model="m", input_tokens=11,
                          output_tokens=4, request_id="r")
        model = AsyncMock(side_effect=[httpx.ConnectError("down"), reply])

        async def sort(*, parse_data, rules, invoke):
            assert await invoke([{"role": "user", "content": "x"}], "split:w1") is reply
            raise SortingError("模型两次都没有给出合格的拆分结果")

        store = _capability_store(commit_capability_job=AsyncMock(return_value="failed"))
        with patch("services.llm_invoke.invoke_llm", model), \
             patch("tenacity.nap.time.sleep"), patch("asyncio.sleep", new_callable=AsyncMock):
            await _run_capability(store, kind="split", run=sort)

        assert model.await_count == 2
        kwargs = model.await_args.kwargs
        assert kwargs["logical_call_id"] == "job-1:split:w1"
        assert kwargs["temperature"] == 0 and kwargs["thinking"] == "disabled" and kwargs["json_mode"] is True
        commit = store.commit_capability_job.await_args.kwargs
        assert commit["error"] == "模型两次都没有给出合格的拆分结果"
        assert commit["engine"] == {
            "capability": "split", "usage": {"input_tokens": 11, "output_tokens": 4, "model_requests": 1}}

    @pytest.mark.asyncio
    @pytest.mark.skipif(
        importlib.util.find_spec("ai_center_runtime") is None,
        reason="开放档不安装公司模型 SDK，Relay 模式不可达",
    )
    @pytest.mark.parametrize("kind", ["classify", "split"])
    async def test_behind_the_platform_the_real_engine_reaches_the_relay_with_its_invocation(self, kind):
        """从任务分发到 HTTP 请求都是真的，只换掉网络：地址带调用编号，用量记到任务上。"""
        import json

        import httpx
        from ai_center_runtime import AsyncPlatformModelClient

        from services import document_sorting
        from services.job_runner import JobRunner

        answer = ({"category": 1, "confidence": "high", "reason": "标题写着发票", "pages": [1]} if kind == "classify"
                  else {"pages": [{"page": 1, "first": True, "category": 1, "confidence": "high"}]})
        requests = []

        def relay(request):
            requests.append(request)
            return httpx.Response(200, json={
                "choices": [{"message": {"content": json.dumps(answer, ensure_ascii=False)}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 11, "completion_tokens": 4}})

        def client(config):
            return AsyncPlatformModelClient(
                template="http://relay.test/invocations/{invocation_id}/v1", credential="cred",
                operations=frozenset({"chat.completions"}), transport=httpx.MockTransport(relay))

        page = {"page_no": 1, "blocks": [{"id": "p1-b1", "type": "text", "text": "增值税发票", "reading_order": 1}]}
        store = _capability_store(
            bind_capability_parse_result=AsyncMock(return_value=dict(BOUND, parse_data={"pages": [page]})))
        rules = {"categories": [{"name": "发票", "description": None}], "instructions": None,
                 **({"max_pages": None} if kind == "classify" else {"allow_uncategorized": "include"})}
        job = {**_spec_job(rules, kind), "platform_invocation_id": "inv-1"}
        engine = getattr(document_sorting, f"{kind}_document")
        dispatch = JobRunner()
        with patch("services.platform_model_client.model_access_mode", return_value="relay"), \
             patch("services.platform_model_client._client", client), \
             patch("services.job_runner.handle_classify_job", dispatch.run), \
             patch("services.job_runner.handle_split_job", dispatch.run):
            seen = await _run_capability(store, kind=kind, run=engine, job=job)

        assert seen.result, store.commit_capability_job.await_args
        assert [str(request.url) for request in requests] == [
            "http://relay.test/invocations/inv-1/v1/chat/completions"]
        assert requests[0].headers["x-request-id"].startswith(f"job-1:{kind}")
        body = json.loads(requests[0].content)
        assert body["response_format"] == {"type": "json_object"} and body["max_tokens"] > 0
        assert store.commit_capability_job.await_args.kwargs["engine"]["usage"] == {
            "input_tokens": 11, "output_tokens": 4, "model_requests": 1}


# ---- 审核：多份文档 ----

REVIEW_RULES = {"checks": [{"name": "金额一致", "requirement": None, "severity": "medium"}],
                "instructions": None, "document_labels": ["订单", "发票"]}


def _review_job(document_ids=("doc-a", "doc-b"), labels=("订单", None)):
    job = _spec_job(REVIEW_RULES, "review")
    job["document_ids"] = list(document_ids)
    job["execution_spec"]["documents"] = [
        {"document_id": document_id, "label": label} for document_id, label in zip(document_ids, labels)]
    return job


@pytest.fixture
def engine_stub(monkeypatch):
    """只替掉审核引擎的入口函数。"""
    from services import document_review

    monkeypatch.setattr(document_review, "review_documents", AsyncMock(return_value=SimpleNamespace(
        result={"documents": [], "summary": {}, "checks": []}, usage=dict(USAGE), trace={"windows": []})))
    return document_review


def _review_store(**overrides):
    async def bind(job_id, worker_id, attempts, document_id):
        if document_id == "doc-a":
            return {"status": "bound", "result_id": "parse-a", "parse_data": PARSE_DATA, "reason": "existing_binding"}
        return dict(UNBOUND, status="unavailable", reason="parse_result_missing")

    store = SimpleNamespace(
        update_job_if_owned=AsyncMock(return_value=True),
        update_job=AsyncMock(),
        renew_job_claim=AsyncMock(return_value=True),
        get_job=AsyncMock(return_value={"job_id": "job-1", "status": "processing"}),
        bind_review_parse_result=AsyncMock(side_effect=bind),
        commit_review_parse_result=AsyncMock(
            return_value={"status": "bound", "result_id": "parse-b", "reason": None}),
        commit_review_job=AsyncMock(return_value="completed"),
    )
    vars(store).update(overrides)
    return store


async def _run_review(store, job=None, *, interval=600.0):
    from contextlib import ExitStack

    async def document(document_id):
        return {"id": document_id, "file_path": f"/tmp/{document_id}.pdf",
                "original_file_name": f"{document_id}.pdf"}

    with ExitStack() as stack:
        for name, value in vars(store).items():
            stack.enter_context(patch(f"services.jobs.{name}", value))
        stack.enter_context(patch("services.supabase_service.supabase_service.get_document", document))
        stack.enter_context(patch("services.job_runner._capability_heartbeat_interval", return_value=interval))
        from services.job_runner import handle_review_job

        return await handle_review_job(job=job if job is not None else _review_job())


class TestReviewExecution:
    @pytest.mark.asyncio
    async def test_one_document_is_reused_and_the_other_parsed(self, engine_stub, parser):
        store = _review_store()
        result = await _run_review(store)

        assert result == {"documents": [], "summary": {}, "checks": []}
        assert [call.args[3] for call in store.bind_review_parse_result.await_args_list] == ["doc-a", "doc-b"]
        assert parser.parse.await_count == 1
        assert parser.parse.await_args.args[1] == "/tmp/doc-b.pdf"
        assert store.commit_review_parse_result.await_args.args[3] == "doc-b"
        assert [call.args[3] for call in store.update_job_if_owned.await_args_list] == ["parsing", "llm"]
        documents = engine_stub.review_documents.await_args.kwargs["documents"]
        assert [(d.document_id, d.name, d.label) for d in documents] == [
            ("doc-a", "doc-a.pdf", "订单"), ("doc-b", "doc-b.pdf", None)]
        assert documents[0].parse_data == PARSE_DATA
        assert engine_stub.review_documents.await_args.kwargs["rules"] == REVIEW_RULES
        commit = store.commit_review_job.await_args
        assert commit.args[3] == "ok"
        assert commit.kwargs["parse_result_id"] == "parse-a"
        assert commit.kwargs["engine"] == {
            "capability": "review", "parse_sources": {"doc-a": "reused", "doc-b": "parsed"},
            "usage": USAGE, "trace": {"windows": []}}

    @pytest.mark.asyncio
    async def test_a_failed_parse_fails_the_job_and_names_the_document(self, engine_stub, parser):
        parser.parse.side_effect = RuntimeError("http://parser.internal 500")
        store = _review_store()
        assert await _run_review(store) is None

        engine_stub.review_documents.assert_not_awaited()
        commit = store.commit_review_job.await_args
        assert commit.args[3] == "failed"
        assert "doc-b.pdf" in commit.kwargs["error"] and "parser.internal" not in commit.kwargs["error"]
        assert commit.kwargs["engine"]["usage"] == NO_USAGE

    @pytest.mark.asyncio
    async def test_an_engine_error_is_stored_as_is(self, engine_stub, parser):
        engine_stub.review_documents.side_effect = engine_stub.ReviewError("文件太长，请分开审核")
        store = _review_store()
        await _run_review(store)
        assert store.commit_review_job.await_args.kwargs["error"] == "文件太长，请分开审核"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("overrides", [
        {"bind_review_parse_result": AsyncMock(return_value=dict(UNBOUND, status="stale_token", reason="x"))},
        {"commit_review_parse_result": AsyncMock(return_value={"status": "stale_token"})},
        {"update_job_if_owned": AsyncMock(return_value=False)},
    ])
    async def test_a_lost_claim_writes_nothing(self, engine_stub, parser, overrides):
        store = _review_store(**overrides)
        assert await _run_review(store) is None
        engine_stub.review_documents.assert_not_awaited()
        store.commit_review_job.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_claim_lost_during_the_model_call_cancels_it(self, engine_stub, parser):
        import asyncio

        async def hanging(**kwargs):
            await asyncio.sleep(5)

        engine_stub.review_documents.side_effect = hanging
        store = _review_store(renew_job_claim=AsyncMock(return_value=False))
        assert await asyncio.wait_for(_run_review(store, interval=0.001), timeout=3) is None
        store.commit_review_job.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_too_many_documents_are_refused(self, engine_stub):
        ids = [f"doc-{n}" for n in range(11)]
        store = _review_store()
        await _run_review(store, _review_job(ids, [None] * 11))
        assert store.commit_review_job.await_args.args[3] == "failed"
        store.bind_review_parse_result.assert_not_awaited()


# ---- 比对：与审核同一套多文档绑定，不调用模型 ----

def _compare_job(document_ids=("doc-a", "doc-b")):
    job = _spec_job({}, "compare")
    job["document_ids"] = list(document_ids)
    job["execution_spec"]["documents"] = [{"document_id": item, "label": None} for item in document_ids]
    return job


def _page(text):
    return {"pages": [{"page_no": 1, "width": 100, "height": 100, "blocks": [
        {"id": "p1-b1", "type": "text", "text": text, "reading_order": 1, "bbox": [0, 0, 100, 10]}]}]}


def _compare_store(before, after):
    async def bind(job_id, worker_id, attempts, document_id):
        return {"status": "bound", "result_id": f"parse-{document_id}",
                "parse_data": before if document_id == "doc-a" else after, "reason": "existing_binding"}

    return _review_store(bind_review_parse_result=AsyncMock(side_effect=bind))


async def _run_compare(store, job=None):
    from contextlib import ExitStack

    async def document(document_id):
        return {"id": document_id, "file_path": f"/tmp/{document_id}.pdf",
                "original_file_name": f"{document_id}.pdf"}

    with ExitStack() as stack:
        for name, value in vars(store).items():
            stack.enter_context(patch(f"services.jobs.{name}", value))
        stack.enter_context(patch("services.supabase_service.supabase_service.get_document", document))
        stack.enter_context(patch("services.job_runner._capability_heartbeat_interval", return_value=600.0))
        from services.job_runner import JobRunner

        return await JobRunner().run(job if job is not None else _compare_job())


class TestCompareExecution:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["direct", "relay"])
    async def test_both_documents_are_bound_and_committed_without_a_model(self, mode):
        store = _compare_store(_page("总价 100 元"), _page("总价 200 元"))
        with patch("services.platform_model_client.model_access_mode", return_value=mode):
            result = await _run_compare(store)

        assert [(item["type"], item["before"]["text"], item["after"]["text"]) for item in result["changes"]] == [
            ("changed", "100", "200")]
        assert [item["name"] for item in result["documents"]] == ["doc-a.pdf", "doc-b.pdf"]
        assert [call.args[3] for call in store.bind_review_parse_result.await_args_list] == ["doc-a", "doc-b"]
        commit = store.commit_review_job.await_args
        assert commit.args[3] == "ok"
        assert commit.kwargs["parse_result_id"] == "parse-doc-a"
        assert commit.kwargs["engine"] == {
            "capability": "compare", "parse_sources": {"doc-a": "reused", "doc-b": "reused"},
            "usage": NO_USAGE, "trace": {}}

    @pytest.mark.asyncio
    async def test_a_document_without_text_fails_with_the_engine_message(self):
        store = _compare_store(_page("总价 100 元"), {"pages": []})
        assert await _run_compare(store) is None
        commit = store.commit_review_job.await_args
        assert commit.args[3] == "failed"
        assert commit.kwargs["error"] == "「doc-b.pdf」里没有读到文字，无法比对"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("ids", [["doc-a"], ["doc-a", "doc-b", "doc-c"]])
    async def test_only_two_documents_are_compared(self, ids):
        store = _compare_store({}, {})
        await _run_compare(store, _compare_job(ids))
        assert store.commit_review_job.await_args.args[3] == "failed"
        store.bind_review_parse_result.assert_not_awaited()
