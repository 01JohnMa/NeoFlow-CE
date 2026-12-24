"""Extract handler 测试：绑定、预算、修复环、状态机、交卷确认与失败路径（假 LLM/RPC）。"""

import asyncio
import httpx
import json
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from tenacity import wait_fixed

from services import extract_service
from services.parser_adapter import parse_with_retry
from services.extract_service import (
    ExtractFailure,
    build_execution_spec,
    build_engine,
    handle_extract_job,
    plan_units,
    render_page_source,
    resolve_extract_spec,
    validate_output,
)
from services.llm_invoke import LLMResult
from services.source_page_index import SourcePageIndexError

JOB_ID = "99999999-9999-4999-8999-999999999999"
DOCUMENT_ID = "11111111-1111-4111-8111-111111111111"
TENANT_ID = "a0000000-0000-0000-0000-000000000001"
RESULT_ID = "22222222-2222-4222-8222-222222222222"


def _deadline_iso(seconds: float = 600) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()

SCHEMA = {
    "type": "object",
    "properties": {
        "report_no": {"type": "string"},
        "conclusion": {"type": ["string", "null"]},
    },
    "required": ["report_no"],
    "additionalProperties": False,
}


def _job(**overrides):
    job = {
        "job_id": JOB_ID,
        "locked_by": "worker-1",
        "attempts": 1,
        "status": "processing",
        "tenant_id": TENANT_ID,
        "document_ids": [DOCUMENT_ID],
        "configuration_revision_id": None,
        "execution_spec": {
            "capability": "extract",
            "spec_version": "1",
            "effective_params": {
                "target": "per_doc", "data_schema": SCHEMA, "context_policy": "task-context-v2",
            },
        },
    }
    if "schema" in overrides:
        job["execution_spec"]["effective_params"]["data_schema"] = overrides.pop("schema")
    job.update(overrides)
    return job


def _document():
    return {
        "id": DOCUMENT_ID,
        "tenant_id": TENANT_ID,
        "file_path": "/tmp/demo.pdf",
    }


def _parse_data(pages: int = 1):
    return {
        "markdown": " ".join(f"page {index + 1}" for index in range(pages)),
        "pages": [
            {"page_no": index + 1, "markdown": f"page {index + 1}", "blocks": [
                {"id": f"p{index + 1}-b1", "type": "text", "text": f"page {index + 1}", "reading_order": 1},
            ]}
            for index in range(pages)
        ],
    }


def _parse_row(data=None):
    return {
        "id": RESULT_ID,
        "job_id": JOB_ID,
        "document_id": DOCUMENT_ID,
        "tenant_id": TENANT_ID,
        "sample_key": "parse",
        "data": data if data is not None else _parse_data(),
    }


def _llm_result(
    content: str,
    finish_reason="stop",
    refusal=None,
    content_invalid=False,
):
    return LLMResult(
        content=content,
        finish_reason=finish_reason,
        model="fake-model",
        input_tokens=10,
        output_tokens=5,
        request_id="req-1",
        refusal=refusal,
        content_invalid=content_invalid,
        reasoning_tokens=3,
        cached_input_tokens=7,
    )


def _task_result(data, *, block_id="p1-b1", **kwargs):
    """A task-context-v2 reply: every non-null top-level value is supported by block_id of the stubbed parse."""
    evidence = {
        f"/{key}": (
            {"state": "supported", "reason": None,
             "supports": [{"block_id": block_id, "quote": str(value)}], "context": []}
            if value is not None
            else {"state": "no_support", "reason": None, "supports": [], "context": []}
        )
        for key, value in data.items()
    }
    return _llm_result(json.dumps({"data": data, "evidence": evidence}, ensure_ascii=False), **kwargs)


def _patch_env(
    monkeypatch,
    *,
    parse_row=None,
    llm_responses=None,
    budget=None,
    renewed=True,
    auto_parse=True,
    commit_status="completed",
):
    monkeypatch.setattr(
        extract_service.supabase_service, "get_document", AsyncMock(return_value=_document())
    )
    monkeypatch.setattr(
        extract_service.result_service, "get_document_parse_result",
        AsyncMock(return_value=parse_row if parse_row is not None else _parse_row()),
    )
    monkeypatch.setattr(
        extract_service.result_service, "get_result",
        AsyncMock(return_value=parse_row if parse_row is not None else _parse_row()),
    )
    parse_result = type("FakeParseResult", (), {"to_dict": lambda self: _parse_data()})()
    created_parse_row = parse_row if parse_row is not None else _parse_row()
    monkeypatch.setattr(
        extract_service,
        "get_parser_adapter",
        lambda params=None: type(
            "FakeParser",
            (),
            {"parse": AsyncMock(return_value=parse_result if auto_parse else None)},
        )(),
    )
    monkeypatch.setattr(extract_service, "apply_parse_postprocess", lambda result, params: None)
    monkeypatch.setattr(extract_service, "annotate_parse_provenance", lambda result, path, params: result)
    monkeypatch.setattr(
        extract_service.result_service,
        "record_parse_result",
        AsyncMock(return_value=created_parse_row if auto_parse else None),
    )
    monkeypatch.setattr(
        extract_service,
        "commit_extract_parse_result",
        AsyncMock(
            return_value={
                "status": "bound",
                "result_id": created_parse_row.get("id"),
                "reason": None,
            }
            if auto_parse
            else {"status": "invalid", "result_id": None, "reason": "parse_data_invalid"}
        ),
    )
    monkeypatch.setattr(
        extract_service, "ensure_extract_budget",
        AsyncMock(
            return_value=budget
            or {"status": "initialized", "requests_used": 0, "max_requests": 200,
                "deadline": _deadline_iso()}
        ),
    )
    monkeypatch.setattr(
        extract_service, "ensure_extract_strategy_profile",
        AsyncMock(side_effect=lambda job_id, worker_id, attempts, profile: {
            "status": "initialized", "profile": profile,
        }),
    )
    monkeypatch.setattr(
        extract_service, "consume_extract_request",
        AsyncMock(return_value={"allowed": True, "reason": None, "requests_used": None}),
    )
    monkeypatch.setattr(
        extract_service, "renew_job_claim", AsyncMock(return_value=renewed)
    )
    monkeypatch.setattr(
        extract_service, "commit_extract_job", AsyncMock(return_value=commit_status)
    )
    monkeypatch.setattr(extract_service, "get_job", AsyncMock(return_value=None))
    # No real source file: the source plan cannot estimate and sends the parse whole.
    monkeypatch.setattr(
        extract_service, "read_source_pages",
        AsyncMock(side_effect=SourcePageIndexError("source_file_unavailable")),
    )
    # Existing tests assert deterministic FIFO responses; keep them on the
    # sequential path.  Concurrency has its own dedicated test.
    monkeypatch.setattr(extract_service.settings, "EXTRACT_UNIT_CONCURRENCY", 1)

    responses = list(llm_responses or [])

    async def fake_invoke(messages, **kwargs):
        item = responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(
        extract_service, "invoke_llm", AsyncMock(side_effect=fake_invoke)
    )
    return responses


def _committed_ok():
    call = extract_service.commit_extract_job.await_args
    assert call.args[3] == "ok"
    return call.kwargs["extract_data"], call.kwargs["engine"]


def _committed_failure():
    call = extract_service.commit_extract_job.await_args
    assert call.args[3] == "failed"
    return call.kwargs["error"]


class TestResolveSpec:
    def test_snapshot_and_revision(self):
        spec = resolve_extract_spec(_job())
        assert spec["target"] == "per_doc"
        assert spec["schema_source"] == "data_schema"
        assert spec["extraction_strategy"] == "full_document"

        revision = {"definition": {"target": "per_page", "data_schema": SCHEMA}}
        spec = resolve_extract_spec({"execution_spec": None}, revision=revision)
        assert spec["target"] == "per_page"
        assert spec["extraction_strategy"] == "full_document"

    def test_page_routed_is_retired(self):
        job = _job(execution_spec={
            "capability": "extract",
            "spec_version": "1",
            "effective_params": {
                "target": "per_doc",
                "data_schema": SCHEMA,
                "extraction_strategy": "page_routed",
            },
        })
        with pytest.raises(ExtractFailure) as exc:
            resolve_extract_spec(job)
        assert exc.value.reason == "strategy_invalid"

    def test_page_routed_per_page_is_rejected(self):
        job = _job(execution_spec={
            "capability": "extract",
            "spec_version": "1",
            "effective_params": {
                "target": "per_page",
                "data_schema": SCHEMA,
                "extraction_strategy": "page_routed",
            },
        })
        with pytest.raises(ExtractFailure) as exc:
            resolve_extract_spec(job)
        assert exc.value.reason == "strategy_invalid"

    def test_fields_only_is_rejected_without_conversion(self):
        job = _job(execution_spec={
            "capability": "extract", "spec_version": "1",
            "effective_params": {"fields": [{"field_key": "old", "field_type": "text"}]},
        })
        with pytest.raises(ExtractFailure) as exc:
            resolve_extract_spec(job)
        assert exc.value.reason == "schema_missing"

    def test_per_table_row_rejected(self):
        job = _job(
            execution_spec={
                "capability": "extract",
                "spec_version": "1",
                "effective_params": {"target": "per_table_row", "data_schema": SCHEMA},
            }
        )
        with pytest.raises(ExtractFailure) as exc:
            resolve_extract_spec(job)
        assert exc.value.reason == "target_not_supported"

    def test_schema_missing_rejected(self):
        job = _job(
            execution_spec={
                "capability": "extract",
                "spec_version": "1",
                "effective_params": {"target": "per_doc"},
            }
        )
        with pytest.raises(ExtractFailure) as exc:
            resolve_extract_spec(job)
        assert exc.value.reason == "schema_missing"


class TestPlanUnits:
    def test_per_doc_renders_blocks(self):
        data = _parse_data(pages=2)
        data["pages"][0]["blocks"] = [
            {"id": "p1-b1", "type": "text", "text": "page 1", "reading_order": 1}
        ]
        doc_units = plan_units(data)
        assert len(doc_units) == 1 and "[页 1]" in doc_units[0]["source"]
        assert "[p1-b1] page 1" in doc_units[0]["source"]
        assert doc_units[0]["source"].startswith("原文说明")

    def test_page_source_renders_supported_blocks_in_order_with_ids(self):
        data = {
            "markdown": "",
            "pages": [
                {
                    "page_no": 1,
                    "markdown": "",
                    "blocks": [
                        {"type": "text", "text": "正文"},
                        {"type": "table", "table_html": "<table>表格</table>"},
                        {"type": "equation", "latex": "x^2"},
                    ],
                },
                {"page_no": 2, "markdown": "", "blocks": []},
            ],
        }

        assert render_page_source(data["pages"][0]) == "[p1-b1] 正文\n[p1-b2|table] 表格\n[p1-b3] x^2"
        assert render_page_source(data["pages"][1]) == ""

    def test_page_source_keeps_table_body_when_markdown_has_caption_only(self):
        data = {
            "markdown": "",
            "pages": [{
                "page_no": 1,
                "markdown": "Table caption",
                "blocks": [{
                    "type": "table",
                    "text": "Table caption",
                    "table_html": "<table><tr><td>Phone</td><td>13800138000</td></tr></table>",
                    "reading_order": 1,
                }],
            }],
        }
        source = render_page_source(data["pages"][0])
        assert "13800138000" in source and "Table caption" in source
        assert "Phone\t13800138000" in source

    def test_document_source_dedupes_headers_footers_centralized(self):
        data = {
            "markdown": "",
            "pages": [
                {"page_no": 1, "blocks": [
                    {"id": "p1-b1", "type": "header", "text": "机密", "reading_order": 1},
                    {"id": "p1-b2", "type": "text", "text": "正文一", "reading_order": 2},
                ]},
                {"page_no": 2, "blocks": [
                    {"id": "p2-b1", "type": "header", "text": "机密", "reading_order": 1},
                    {"id": "p2-b2", "type": "footer", "text": "第 2 页 共 89 页", "reading_order": 2},
                    {"id": "p2-b3", "type": "text", "text": "正文二", "reading_order": 3},
                ]},
            ],
        }
        source = plan_units(data)[0]["source"]
        assert source.count("机密") == 1
        assert "[页 1]\n[p1-b2] 正文一" in source
        assert "[p2-b2|页脚] 第 2 页 共 89 页" in source
        assert "## 页眉与页脚（全文去重）" in source
        assert source.index("正文二") < source.index("页眉与页脚")


class TestValidateOutput:
    def test_per_page_reports_item_path(self):
        issues = validate_output("per_page", SCHEMA, [{"report_no": "ok"}, {"conclusion": None}])
        assert issues and issues[0]["json_path"] == "$[1]"



class TestHandleExtract:
    @pytest.mark.asyncio
    async def test_heartbeat_error_marks_claim_lost_without_bubbling(self, monkeypatch):
        monkeypatch.setattr(extract_service.settings, "DOC_WORKER_STALE_LOCK_SECONDS", 0.01)
        stop = extract_service.asyncio.Event()
        lost = extract_service.asyncio.Event()
        monkeypatch.setattr(
            extract_service,
            "renew_job_claim",
            AsyncMock(side_effect=RuntimeError("database unavailable")),
        )

        await asyncio.wait_for(
            extract_service._heartbeat_until(
                stop,
                lost,
                job_id=JOB_ID,
                worker_id="worker-1",
                attempts=1,
                interval=0.001,
            ),
            timeout=1,
        )

        assert lost.is_set()

    @pytest.mark.asyncio
    async def test_engine_records_configured_thinking(self, monkeypatch):
        captured = _patch_env(
            monkeypatch,
            llm_responses=[_task_result({"report_no": "WT-1", "conclusion": None})],
        )
        monkeypatch.setattr(extract_service.settings, "EXTRACT_THINKING", "disabled")

        await handle_extract_job(_job())

        _, engine = _committed_ok()
        assert engine["thinking"] == "disabled"
        assert captured == []

    @pytest.mark.asyncio
    async def test_per_doc_happy_path(self, monkeypatch):
        captured = _patch_env(
            monkeypatch,
            llm_responses=[_task_result({"report_no": "WT-1", "conclusion": None})],
        )
        monkeypatch.setattr(extract_service.settings, "EXTRACT_THINKING", "")

        payload = await handle_extract_job(_job())

        assert payload == {"report_no": "WT-1", "conclusion": None}
        data, engine = _committed_ok()
        assert data == payload
        assert engine["target"] == "per_doc"
        assert engine["prompt_version"] == "v10+task-evidence-v3"
        assert engine["thinking"] is None  # 未配置 EXTRACT_THINKING=供应商默认
        assert engine["extraction_strategy"] == "full_document"
        assert engine["usage"]["requests"] == 2
        assert engine["usage"]["input_tokens"] == 10
        assert engine["usage"]["output_tokens"] == 5
        assert engine["usage"]["total_tokens"] == 15
        assert engine["usage"]["model_requests"] == 1
        assert engine["usage"]["calls"][0]["reasoning_tokens"] == 3
        assert engine["usage"]["calls"][0]["cached_input_tokens"] == 7
        assert captured == []

    @pytest.mark.asyncio
    async def test_window_below_floor_is_refused(self, monkeypatch):
        _patch_env(monkeypatch, llm_responses=[])
        monkeypatch.setattr(extract_service.settings, "EXTRACT_THINKING", "enabled")
        monkeypatch.setattr(extract_service.settings, "LLM_CONTEXT_WINDOW_TOKENS", 32000)

        assert await handle_extract_job(_job()) is None
        assert "context_window_too_small" in _committed_failure()
        assert extract_service.invoke_llm.await_count == 0

    @pytest.mark.asyncio
    async def test_new_extract_job_does_not_read_document_latest_parse(self, monkeypatch):
        _patch_env(
            monkeypatch,
            llm_responses=[_task_result({"report_no": "PRIVATE"})],
        )
        monkeypatch.setattr(
            extract_service.result_service,
            "get_document_parse_result",
            AsyncMock(side_effect=AssertionError("document latest ParseResult must not be read")),
        )

        assert await handle_extract_job(_job()) == {"report_no": "PRIVATE"}

    @pytest.mark.asyncio
    async def test_extract_retry_reuses_only_its_bound_parse(self, monkeypatch):
        bound_job = _job(parse_result_id=RESULT_ID)
        _patch_env(
            monkeypatch,
            parse_row=_parse_row(),
            llm_responses=[_task_result({"report_no": "RETRY"})],
        )
        parser = extract_service.get_parser_adapter()
        monkeypatch.setattr(parser, "parse", AsyncMock(side_effect=AssertionError("retry reparsed")))
        monkeypatch.setattr(extract_service, "get_parser_adapter", lambda params=None: parser)

        assert await handle_extract_job(bound_job) == {"report_no": "RETRY"}

    @pytest.mark.asyncio
    async def test_per_page_units_in_order(self, monkeypatch):
        page_job = _job(
            execution_spec={
                "capability": "extract",
                "spec_version": "1",
                "effective_params": {"target": "per_page", "data_schema": SCHEMA,
                                     "context_policy": "task-context-v2"},
            }
        )
        _patch_env(
            monkeypatch,
            parse_row=_parse_row(_parse_data(pages=2)),
            llm_responses=[
                _task_result({"report_no": "P1"}),
                _task_result({"report_no": "P2"}, block_id="p2-b1"),
            ],
        )

        payload = await handle_extract_job(page_job)

        assert payload == [{"report_no": "P1"}, {"report_no": "P2"}]
        data, engine = _committed_ok()
        assert data == payload
        assert engine["usage"]["requests"] == 3

    @pytest.mark.asyncio
    async def test_second_page_failure_commits_failed_without_partial_result(self, monkeypatch):
        page_job = _job(
            execution_spec={
                "capability": "extract",
                "spec_version": "1",
                "effective_params": {"target": "per_page", "data_schema": SCHEMA,
                                     "context_policy": "task-context-v2"},
            }
        )
        _patch_env(
            monkeypatch,
            parse_row=_parse_row(_parse_data(pages=2)),
            llm_responses=[
                _task_result({"report_no": "P1"}),
                _llm_result("", finish_reason="content_filter"),
            ],
        )

        result = await handle_extract_job(page_job)

        assert result is None
        assert extract_service.invoke_llm.await_count == 2
        assert extract_service.commit_extract_job.await_args.args[3] == "failed"

    @pytest.mark.asyncio
    async def test_failure_commit_preserves_received_response_usage(self, monkeypatch):
        _patch_env(
            monkeypatch,
            parse_row=_parse_row(_parse_data(pages=1)),
            llm_responses=[_llm_result("not-json"), _llm_result("", finish_reason="content_filter")],
        )
        job = _job(execution_spec={
            "capability": "extract", "spec_version": "1",
            "effective_params": {"target": "per_page", "data_schema": SCHEMA, "context_policy": "task-context-v2"},
        })
        assert await handle_extract_job(job) is None
        commit = extract_service.commit_extract_job.await_args
        assert commit.args[3] == "failed"
        assert commit.kwargs["engine"]["usage"] == {
            "input_tokens": 20, "output_tokens": 10, "total_tokens": 30, "model_requests": 2,
        }

    @pytest.mark.asyncio
    async def test_binding_invalid_runs_zero_llm(self, monkeypatch):
        bad_row = _parse_row()
        bad_row["document_id"] = "33333333-3333-4333-8333-333333333333"
        _patch_env(monkeypatch, parse_row=bad_row, llm_responses=[])

        result = await handle_extract_job(_job())

        assert result is None
        assert "input_binding_invalid" in _committed_failure()
        extract_service.invoke_llm.assert_not_called()

    @pytest.mark.asyncio
    async def test_parse_result_unavailable(self, monkeypatch):
        _patch_env(monkeypatch, auto_parse=False, llm_responses=[])
        monkeypatch.setattr(
            extract_service.result_service,
            "get_document_parse_result",
            AsyncMock(return_value=None),
        )

        result = await handle_extract_job(_job())

        assert result is None
        assert "parse_result_unavailable" in _committed_failure()
        extract_service.invoke_llm.assert_not_called()

    @pytest.mark.asyncio
    async def test_parse_error_without_message_keeps_exception_type(self, monkeypatch):
        _patch_env(monkeypatch, auto_parse=False, llm_responses=[])
        monkeypatch.setattr(
            extract_service, "parse_with_retry",
            parse_with_retry.retry_with(wait=wait_fixed(0)),
        )

        async def raise_bare_timeout(path, params=None):
            raise TimeoutError()

        monkeypatch.setattr(
            extract_service, "get_parser_adapter",
            lambda params=None: type("FlakyParser", (), {"parse": staticmethod(raise_bare_timeout)})(),
        )

        result = await handle_extract_job(_job())

        assert result is None
        assert "parse_result_unavailable: TimeoutError" in _committed_failure()
        extract_service.invoke_llm.assert_not_called()

    @pytest.mark.asyncio
    async def test_repair_then_success(self, monkeypatch):
        _patch_env(
            monkeypatch,
            llm_responses=[
                _task_result({"conclusion": None}),
                _task_result({"report_no": "WT-2"}),
            ],
        )

        payload = await handle_extract_job(_job())

        assert payload == {"report_no": "WT-2", "conclusion": None}
        _, engine = _committed_ok()
        assert engine["usage"]["requests"] == 3

    @pytest.mark.asyncio
    async def test_repair_exhausted_fails(self, monkeypatch):
        _patch_env(
            monkeypatch,
            llm_responses=[
                _task_result({"conclusion": None}),
                _task_result({"conclusion": "x"}),
            ],
        )

        result = await handle_extract_job(_job())

        assert result is None
        assert "schema_validation_failed" in _committed_failure()
        assert extract_service.invoke_llm.await_count == 2

    @pytest.mark.asyncio
    async def test_truncated_response_fails_even_if_valid_json(self, monkeypatch):
        _patch_env(
            monkeypatch,
            llm_responses=[_task_result({"report_no": "WT-3"}, finish_reason="length")],
        )

        result = await handle_extract_job(_job())

        assert result is None
        assert "response_truncated" in _committed_failure()
        assert extract_service.invoke_llm.await_count == 1

    @pytest.mark.asyncio
    async def test_unknown_finish_reason_retries_once_then_fails(self, monkeypatch):
        _patch_env(
            monkeypatch,
            llm_responses=[
                _task_result({"report_no": "WT-4"}, finish_reason=None),
                _task_result({"report_no": "WT-4"}, finish_reason=None),
                _task_result({"report_no": "WT-4"}, finish_reason=None),
            ],
        )

        result = await handle_extract_job(_job())

        assert result is None
        assert "completion_unknown" in _committed_failure()
        assert extract_service.invoke_llm.await_count == 2

    @pytest.mark.asyncio
    async def test_unknown_finish_reason_recovers_after_one_protocol_retry(self, monkeypatch):
        _patch_env(
            monkeypatch,
            llm_responses=[
                _task_result({"report_no": "WT-4"}, finish_reason=None),
                _task_result({"report_no": "WT-4"}),
            ],
        )

        payload = await handle_extract_job(_job())

        assert payload == {"report_no": "WT-4"}
        _, engine = _committed_ok()
        assert engine["usage"]["requests"] == 3

    @pytest.mark.asyncio
    async def test_transport_error_retries_within_budget(self, monkeypatch):
        _patch_env(
            monkeypatch,
            llm_responses=[
                httpx.ConnectError("connection reset"),
                _task_result({"report_no": "WT-5"}),
            ],
        )

        payload = await handle_extract_job(_job())

        assert payload == {"report_no": "WT-5"}
        _, engine = _committed_ok()
        assert engine["usage"]["requests"] == 3

    @pytest.mark.asyncio
    async def test_non_transport_error_does_not_retry(self, monkeypatch):
        _patch_env(
            monkeypatch,
            llm_responses=[
                ValueError("bad client configuration"),
                _task_result({"report_no": "WT-5b"}),
            ],
        )

        result = await handle_extract_job(_job())

        assert result is None
        assert "request_failed" in _committed_failure()
        assert extract_service.invoke_llm.await_count == 1

    @pytest.mark.asyncio
    async def test_transport_error_after_repair_does_not_resend(self, monkeypatch):
        _patch_env(
            monkeypatch,
            llm_responses=[
                _task_result({"conclusion": None}),
                RuntimeError("connection reset"),
            ],
        )

        result = await handle_extract_job(_job())

        assert result is None
        assert "request_failed" in _committed_failure()
        assert extract_service.invoke_llm.await_count == 2

    @pytest.mark.asyncio
    async def test_unknown_on_repair_does_not_resend(self, monkeypatch):
        _patch_env(
            monkeypatch,
            llm_responses=[
                _task_result({"conclusion": None}),
                _task_result({"report_no": "WT-6"}, finish_reason=None),
            ],
        )

        result = await handle_extract_job(_job())

        assert result is None
        assert "completion_unknown" in _committed_failure()
        assert extract_service.invoke_llm.await_count == 2

    @pytest.mark.asyncio
    async def test_refusal_fails_without_repair(self, monkeypatch):
        _patch_env(
            monkeypatch,
            llm_responses=[_llm_result("", refusal="I cannot help with that")],
        )

        result = await handle_extract_job(_job())

        assert result is None
        assert "response_refused" in _committed_failure()
        assert extract_service.invoke_llm.await_count == 1

    @pytest.mark.asyncio
    async def test_invalid_content_type_fails_without_repair(self, monkeypatch):
        _patch_env(
            monkeypatch,
            llm_responses=[_llm_result("", content_invalid=True)],
        )

        result = await handle_extract_job(_job())

        assert result is None
        assert "response_content_invalid" in _committed_failure()
        assert extract_service.invoke_llm.await_count == 1

    @pytest.mark.asyncio
    async def test_deadline_expired_before_request(self, monkeypatch):
        _patch_env(
            monkeypatch,
            llm_responses=[],
            budget={"status": "existing", "requests_used": 0, "max_requests": 200,
                    "deadline": _deadline_iso(-5)},
        )

        result = await handle_extract_job(_job())

        assert result is None
        assert "deadline_exceeded" in _committed_failure()
        extract_service.invoke_llm.assert_not_called()

    @pytest.mark.asyncio
    async def test_deadline_expired_after_response_not_accepted(self, monkeypatch):
        async def slow_invoke(messages, **kwargs):
            await asyncio.sleep(0.15)
            return _task_result({"report_no": "WT-7"})

        _patch_env(monkeypatch, llm_responses=[])
        monkeypatch.setattr(extract_service, "invoke_llm", AsyncMock(side_effect=slow_invoke))
        monkeypatch.setattr(
            extract_service, "ensure_extract_budget",
            AsyncMock(return_value={"status": "initialized", "requests_used": 0,
                                    "max_requests": 200, "deadline": _deadline_iso(0.05)}),
        )

        result = await handle_extract_job(_job())

        assert result is None
        assert "deadline_exceeded" in _committed_failure()

    @pytest.mark.asyncio
    async def test_commit_response_lost_recovers_committed_result(self, monkeypatch):
        payload = {"report_no": "WT-8"}
        _patch_env(
            monkeypatch,
            llm_responses=[_task_result({"report_no": "WT-8"})],
        )
        monkeypatch.setattr(
            extract_service, "commit_extract_job",
            AsyncMock(side_effect=[RuntimeError("timeout"), "completed"]),
        )
        monkeypatch.setattr(
            extract_service, "get_job",
            AsyncMock(return_value={"job_id": JOB_ID, "status": "completed"}),
        )
        monkeypatch.setattr(
            extract_service.result_service, "list_results",
            AsyncMock(return_value=[{"id": "res-1", "job_id": JOB_ID, "data": payload}]),
        )

        result = await handle_extract_job(_job())

        assert result == payload
        assert extract_service.commit_extract_job.await_count == 1

    @pytest.mark.asyncio
    async def test_commit_unconfirmed_retries_and_never_marks_failed(self, monkeypatch):
        _patch_env(
            monkeypatch,
            llm_responses=[_task_result({"report_no": "WT-9"})],
        )
        monkeypatch.setattr(
            extract_service, "commit_extract_job",
            AsyncMock(side_effect=RuntimeError("timeout")),
        )
        monkeypatch.setattr(
            extract_service, "get_job",
            AsyncMock(return_value={"job_id": JOB_ID, "status": "processing"}),
        )
        monkeypatch.setattr(
            extract_service.result_service, "list_results", AsyncMock(return_value=[])
        )

        result = await handle_extract_job(_job())

        assert result is None
        assert extract_service.commit_extract_job.await_count == 2
        for call in extract_service.commit_extract_job.await_args_list:
            assert call.args[3] == "ok"

    @pytest.mark.asyncio
    async def test_commit_confirmation_job_read_error_never_marks_failed(self, monkeypatch):
        _patch_env(
            monkeypatch,
            llm_responses=[_task_result({"report_no": "WT-9b"})],
        )
        monkeypatch.setattr(
            extract_service, "commit_extract_job", AsyncMock(side_effect=RuntimeError("timeout"))
        )
        monkeypatch.setattr(
            extract_service, "get_job", AsyncMock(side_effect=RuntimeError("read failed"))
        )

        result = await handle_extract_job(_job())

        assert result is None
        assert extract_service.invoke_llm.await_count == 1
        assert extract_service.commit_extract_job.await_count == 1
        assert all(call.args[3] == "ok" for call in extract_service.commit_extract_job.await_args_list)

    @pytest.mark.asyncio
    async def test_commit_confirmation_result_read_error_never_marks_failed(self, monkeypatch):
        _patch_env(
            monkeypatch,
            llm_responses=[_task_result({"report_no": "WT-9c"})],
        )
        monkeypatch.setattr(
            extract_service,
            "commit_extract_job",
            AsyncMock(side_effect=RuntimeError("timeout")),
        )
        monkeypatch.setattr(
            extract_service,
            "get_job",
            AsyncMock(return_value={"job_id": JOB_ID, "status": "processing"}),
        )
        monkeypatch.setattr(
            extract_service.result_service,
            "list_results",
            AsyncMock(side_effect=RuntimeError("result read failed")),
        )

        result = await handle_extract_job(_job())

        assert result is None
        assert extract_service.invoke_llm.await_count == 1
        assert extract_service.commit_extract_job.await_count == 1
        assert all(call.args[3] == "ok" for call in extract_service.commit_extract_job.await_args_list)

    @pytest.mark.asyncio
    async def test_binding_rpc_error_recovered_by_reread(self, monkeypatch):
        parse_row = _parse_row()
        fresh = {
            "job_id": JOB_ID,
            "status": "processing",
            "locked_by": "worker-1",
            "attempts": 1,
            "document_ids": [DOCUMENT_ID],
            "parse_result_id": RESULT_ID,
        }
        _patch_env(
            monkeypatch,
            parse_row=parse_row,
            llm_responses=[_task_result({"report_no": "WT-10"})],
        )
        monkeypatch.setattr(
            extract_service, "commit_extract_parse_result",
            AsyncMock(side_effect=RuntimeError("timeout")),
        )
        monkeypatch.setattr(extract_service, "get_job", AsyncMock(return_value=fresh))

        payload = await handle_extract_job(_job())

        assert payload == {"report_no": "WT-10"}
        assert extract_service.commit_extract_parse_result.await_count == 1

    @pytest.mark.asyncio
    async def test_budget_wrapper_status_not_found(self, monkeypatch):
        _patch_env(monkeypatch, llm_responses=[])
        monkeypatch.setattr(
            extract_service, "ensure_extract_budget",
            AsyncMock(return_value={"status": "stale_token"}),
        )

        result = await handle_extract_job(_job())

        assert result is None
        assert "budget_stale_token" in _committed_failure()

    @pytest.mark.asyncio
    async def test_budget_denied_before_llm(self, monkeypatch):
        _patch_env(
            monkeypatch,
            llm_responses=[],
        )
        monkeypatch.setattr(
            extract_service,
            "consume_extract_request",
            AsyncMock(return_value={"allowed": False, "reason": "deadline_exceeded"}),
        )

        result = await handle_extract_job(_job())

        assert result is None
        assert "budget_deadline_exceeded" in _committed_failure()
        assert extract_service.invoke_llm.await_count == 0

    @pytest.mark.asyncio
    async def test_context_exceeded_before_llm(self, monkeypatch):
        huge = _parse_data()
        huge["pages"][0]["blocks"] = [
            {"id": "p1-b1", "type": "text", "text": "中" * 10_000_000, "reading_order": 1}
        ]
        _patch_env(monkeypatch, parse_row=_parse_row(huge), llm_responses=[])

        result = await handle_extract_job(_job())

        assert result is None
        assert "context_selection_failed" in _committed_failure()
        # The context-plan call may run first; the oversized source never reaches the model.
        assert all(len(message["content"]) < 100_000
                   for call in extract_service.invoke_llm.await_args_list for message in call.args[0])

    @pytest.mark.asyncio
    @pytest.mark.parametrize("policy", [None, "task-context-v1"])
    async def test_retired_context_policy_fails_without_model_call(self, monkeypatch, policy):
        _patch_env(monkeypatch, llm_responses=[])
        job = _job()
        params = job["execution_spec"]["effective_params"]
        if policy is None:
            params.pop("context_policy")
        else:
            params["context_policy"] = policy

        assert await handle_extract_job(job) is None

        assert _committed_failure().startswith("context_policy_retired")
        assert extract_service.invoke_llm.await_count == 0

    @staticmethod
    def _per_page_run(pages, *, lost=None, usage=None):
        spec = {"target": "per_page", "data_schema": SCHEMA, "context_policy": "task-context-v2",
                "thinking": None, "parse": {}}
        deadline = datetime.now(timezone.utc) + timedelta(seconds=600)
        lost = lost if lost is not None else extract_service.asyncio.Event()
        usage = usage if usage is not None else {"requests": 0}
        calls = []
        coroutine = extract_service.run_per_page_task_extraction(
            spec=spec, parse_data=_parse_data(pages=pages), job_id=JOB_ID, worker_id="worker-1",
            attempts=1, lost=lost, usage=usage, deadline=deadline,
            request_gate=extract_service.RequestGate(JOB_ID, "worker-1", 1, lost, deadline, usage),
            calls=calls,
        )
        return coroutine, calls

    @pytest.mark.asyncio
    async def test_claim_lost_stops_before_next_unit(self, monkeypatch):
        _patch_env(monkeypatch, llm_responses=[])
        lost = extract_service.asyncio.Event()
        lost.set()
        coroutine, _ = self._per_page_run(2, lost=lost)

        with pytest.raises(ExtractFailure) as exc:
            await coroutine

        assert exc.value.reason == "claim_lost"
        assert extract_service.invoke_llm.await_count == 0

    @pytest.mark.asyncio
    async def test_concurrent_units_preserve_output_and_call_order(self, monkeypatch):
        _patch_env(monkeypatch, llm_responses=[])
        monkeypatch.setattr(extract_service.settings, "EXTRACT_UNIT_CONCURRENCY", 4)
        marker_values = {"page 1": "C1", "page 2": "C2", "page 3": "C3"}

        async def routed_invoke(messages, **kwargs):
            content = messages[1]["content"]
            for marker, value in marker_values.items():
                if marker in content:
                    # The first unit finishes last; outputs must still come
                    # back in unit order, not completion order.
                    await asyncio.sleep(0.05 if marker == "page 1" else 0.0)
                    return _task_result({"report_no": value}, block_id=f"p{marker[-1]}-b1")
            raise AssertionError("unit source marker missing")

        monkeypatch.setattr(extract_service, "invoke_llm", AsyncMock(side_effect=routed_invoke))
        coroutine, calls = self._per_page_run(3)

        result = await coroutine

        assert result["payload"] == [{"report_no": "C1"}, {"report_no": "C2"}, {"report_no": "C3"}]
        assert [call["unit"] for call in calls] == ["p1-doc", "p2-doc", "p3-doc"]
        assert extract_service.invoke_llm.await_count == 3

    @pytest.mark.asyncio
    async def test_concurrent_unit_failure_surfaces_single_failure(self, monkeypatch):
        _patch_env(monkeypatch, llm_responses=[])
        monkeypatch.setattr(extract_service.settings, "EXTRACT_UNIT_CONCURRENCY", 4)

        async def routed_invoke(messages, **kwargs):
            content = messages[1]["content"]
            if "page 2" in content:
                return _llm_result("", finish_reason="content_filter")
            return _task_result({"report_no": "OK"})

        monkeypatch.setattr(extract_service, "invoke_llm", AsyncMock(side_effect=routed_invoke))
        coroutine, _ = self._per_page_run(2)

        with pytest.raises(ExtractFailure) as exc:
            await coroutine

        assert exc.value.reason == "response_filtered"

    @pytest.mark.asyncio
    async def test_claim_lost_detected_after_llm_return(self, monkeypatch):
        _patch_env(monkeypatch, llm_responses=[])
        lost = extract_service.asyncio.Event()

        async def invoke_then_lose(messages, **kwargs):
            lost.set()
            return _llm_result('{"report_no": "WT-11"}')

        monkeypatch.setattr(
            extract_service, "invoke_llm", AsyncMock(side_effect=invoke_then_lose)
        )

        with pytest.raises(ExtractFailure) as exc:
            await extract_service._run_unit(
                unit={"id": "doc", "label": "整份文档", "source": "s"},
                target="per_doc",
                schema=SCHEMA,
                job_id=JOB_ID,
                worker_id="worker-1",
                attempts=1,
                lost=lost,
                calls=[],
                usage={"requests": 0},
                deadline=datetime.now(timezone.utc) + timedelta(seconds=600),
            )

        assert exc.value.reason == "claim_lost"

    @pytest.mark.asyncio
    async def test_claim_lost_after_consume_does_not_invoke_llm(self, monkeypatch):
        _patch_env(monkeypatch, llm_responses=[])
        lost = extract_service.asyncio.Event()

        async def consume_then_lose(*args):
            lost.set()
            return {"allowed": True, "requests_used": 1}

        monkeypatch.setattr(
            extract_service, "consume_extract_request", AsyncMock(side_effect=consume_then_lose)
        )

        with pytest.raises(ExtractFailure) as exc:
            await extract_service._run_unit(
                unit={"id": "doc", "label": "整份文档", "source": "s"},
                target="per_doc",
                schema=SCHEMA,
                job_id=JOB_ID,
                worker_id="worker-1",
                attempts=1,
                lost=lost,
                calls=[],
                usage={"requests": 0},
                deadline=datetime.now(timezone.utc) + timedelta(seconds=600),
            )

        assert exc.value.reason == "claim_lost"
        assert extract_service.invoke_llm.await_count == 0

    @pytest.mark.asyncio
    async def test_deadline_during_consume_does_not_invoke_llm(self, monkeypatch):
        _patch_env(monkeypatch, llm_responses=[])
        lost = extract_service.asyncio.Event()

        async def slow_consume(*args):
            await asyncio.sleep(0.05)
            return {"allowed": True, "requests_used": 1}

        monkeypatch.setattr(
            extract_service, "consume_extract_request", AsyncMock(side_effect=slow_consume)
        )

        with pytest.raises(ExtractFailure) as exc:
            await extract_service._run_unit(
                unit={"id": "doc", "label": "整份文档", "source": "s"},
                target="per_doc",
                schema=SCHEMA,
                job_id=JOB_ID,
                worker_id="worker-1",
                attempts=1,
                lost=lost,
                calls=[],
                usage={"requests": 0},
                deadline=datetime.now(timezone.utc) + timedelta(seconds=0.01),
            )

        assert exc.value.reason == "deadline_exceeded"
        assert extract_service.invoke_llm.await_count == 0

    @pytest.mark.asyncio
    async def test_deadline_before_success_commit_does_not_commit_ok(self, monkeypatch):
        _patch_env(
            monkeypatch,
            llm_responses=[_task_result({"report_no": "WT-12"})],
            budget={
                "status": "initialized",
                "requests_used": 0,
                "max_requests": 200,
                "deadline": _deadline_iso(1.0),
            },
        )

        real_validate = extract_service.validate_output
        slow = [True]

        def slow_validation(*args):
            if slow:
                slow.clear()
                time.sleep(1.1)
            return real_validate(*args)

        monkeypatch.setattr(extract_service, "validate_output", slow_validation)

        result = await handle_extract_job(_job())

        assert result is None
        assert extract_service.invoke_llm.await_count == 1
        assert extract_service.commit_extract_job.await_args.args[3] == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["claim_lost", "deadline_exceeded"])
async def test_request_gate_rechecks_window_after_budget_rpc(monkeypatch, failure):
    lost = asyncio.Event()
    usage = {"requests": 0}
    consumed = False

    async def consume_then_invalidate(*args):
        nonlocal consumed
        consumed = True
        if failure == "claim_lost":
            lost.set()
        return {"allowed": True, "requests_used": 1}

    def remaining_seconds(deadline):
        if consumed and failure == "deadline_exceeded":
            return 0.0
        return 600.0

    monkeypatch.setattr(extract_service, "consume_extract_request", consume_then_invalidate)
    monkeypatch.setattr(extract_service, "_remaining_seconds", remaining_seconds)
    invoke = AsyncMock()
    gate = extract_service.RequestGate(
        JOB_ID, "worker-1", 1, lost,
        datetime.now(timezone.utc) + timedelta(seconds=600), usage,
    )

    with pytest.raises(ExtractFailure) as error:
        await gate("context_query_plan")
        await invoke()

    assert error.value.reason == failure
    assert usage["requests"] == 1
    invoke.assert_not_awaited()


class TestResolveSpecGuards:
    def test_snapshot_omits_missing_optional_keys(self):
        assert set(build_execution_spec({})["effective_params"]) == {"context_policy", "parse", "thinking"}

    def test_invalid_schema_type_not_masked_by_legacy_fields(self):
        fields = [{"field_key": "report_no", "field_label": "报告编号", "field_type": "text"}]
        job = _job(
            execution_spec={
                "capability": "extract",
                "spec_version": "1",
                "effective_params": {
                    "target": "per_doc",
                    "data_schema": [],
                    "fields": fields,
                },
            }
        )
        with pytest.raises(ExtractFailure) as exc:
            resolve_extract_spec(job)
        assert exc.value.reason == "schema_invalid"

    def test_explicit_invalid_target_is_not_defaulted(self):
        for bad_target in ("", False, "per_table_row"):
            job = _job(
                execution_spec={
                    "capability": "extract",
                    "spec_version": "1",
                    "effective_params": {"target": bad_target, "data_schema": SCHEMA},
                }
            )
            with pytest.raises(ExtractFailure) as exc:
                resolve_extract_spec(job)
            assert exc.value.reason == "target_not_supported"

    def test_explicit_null_schema_does_not_fall_back_to_legacy_fields(self):
        fields = [{"field_key": "report_no", "field_label": "报告编号", "field_type": "text"}]
        job = _job(
            execution_spec={
                "capability": "extract",
                "spec_version": "1",
                "effective_params": {
                    "target": "per_doc",
                    "data_schema": None,
                    "fields": fields,
                },
            }
        )
        with pytest.raises(ExtractFailure) as exc:
            resolve_extract_spec(job)
        assert exc.value.reason == "schema_invalid"


class TestEngineBounds:
    def test_engine_bytes_limit_keeps_calls_structure(self):
        calls = [
            {
                "unit": "p1",
                "model": "fake-model",
                "finish_reason": "stop",
                "input_tokens": 1,
                "output_tokens": 1,
                "request_id": "x" * 1200,
            }
            for _ in range(20)
        ]
        spec = {"target": "per_doc", "data_schema": SCHEMA, "schema_source": "data_schema"}
        engine = build_engine(spec, calls, 1, requests=20)

        assert isinstance(engine["usage"]["calls"], list)
        assert len(engine["usage"]["calls"]) < 20
        assert len(engine["usage"]["calls"]) <= extract_service.ENGINE_MAX_CALLS
        assert engine["usage"]["requests"] == 20
        encoded = extract_service.json.dumps(engine, ensure_ascii=False).encode("utf-8")
        assert len(encoded) <= extract_service.ENGINE_MAX_BYTES

    def test_engine_bytes_limit_counts_utf8_bytes(self):
        calls = [
            {
                "unit": "doc",
                "model": "fake-model",
                "finish_reason": "stop",
                "input_tokens": 1,
                "output_tokens": 1,
                "request_id": "请求" * 6000,
            }
        ]
        spec = {"target": "per_doc", "data_schema": SCHEMA, "schema_source": "data_schema"}

        engine = build_engine(spec, calls, 1, requests=1)

        encoded = extract_service.json.dumps(engine, ensure_ascii=False).encode("utf-8")
        assert len(encoded) <= extract_service.ENGINE_MAX_BYTES

    def test_sum_tokens_zero_is_not_missing(self):
        assert extract_service._sum_tokens([{"input_tokens": 0}], "input_tokens") == 0
        assert extract_service._sum_tokens(
            [{"input_tokens": 0}, {"input_tokens": None}], "input_tokens"
        ) == 0
        assert extract_service._sum_tokens([], "input_tokens") == 0

    def test_unreported_requests_keep_top_level_tokens_unknown(self):
        calls = [{"unit": "doc", "input_tokens": 10, "output_tokens": 5}]
        spec = {"target": "per_doc", "data_schema": SCHEMA, "schema_source": "data_schema"}

        engine = build_engine(spec, calls, 1, requests=2)

        assert engine["usage"]["input_tokens"] == 10
        assert engine["usage"]["output_tokens"] == 5
        assert engine["usage"]["total_tokens"] == 15
        assert engine["usage"]["model_requests"] == 1


class TestVerbatimFields:
    """2c 逐字切片:坐标值替换为原文切片,失败省略不判死。"""

    SCHEMA_V = {
        "type": "object",
        "properties": {
            "criteria": {"type": "string", "x-neoflow-verbatim": True},
            "note": {"type": "string"},
        },
        "additionalProperties": False,
    }

    def _parse_data(self):
        return {"pages": [{
            "page_no": 3,
            "markdown": "",
            "blocks": [
                {"id": "p3-b1", "type": "text", "text": "第一条内容", "reading_order": 1},
                {"id": "p3-b2", "type": "text", "text": "第二条内容", "reading_order": 2},
            ],
        }]}

    def test_coordinate_value_replaced_by_slice(self):
        from services.extract_service import apply_verbatim_fields
        payload = {"criteria": {"start": "p3-b1", "end": "p3-b2"}, "note": "x"}
        result, stats = apply_verbatim_fields(self.SCHEMA_V, payload, self._parse_data())
        assert result["criteria"] == "第一条内容\n第二条内容"
        assert stats == {
            "verbatim_fields": 1, "sliced": 1, "failed": [], "snapped": 0, "coverage": {},
            "spans": {"criteria": ["p3-b1", "p3-b2"]}, "span_blocks": {"criteria": ["p3-b1", "p3-b2"]},
        }

    def test_span_blocks_skip_headers_and_follow_a_label_line_trim(self):
        from services.extract_service import apply_verbatim_fields
        parse_data = {"pages": [{
            "page_no": 3, "markdown": "",
            "blocks": [
                {"id": "p3-b1", "type": "text", "text": "排除标准：", "reading_order": 1},
                {"id": "p3-b2", "type": "text", "text": "第一条内容", "reading_order": 2},
                {"id": "p3-b3", "type": "header", "text": "方案编号 ABC-1210", "reading_order": 3},
                {"id": "p3-b4", "type": "text", "text": "第二条内容", "reading_order": 4},
            ],
        }]}
        payload = {"criteria": {"start": "p3-b1", "end": "p3-b4"}, "note": "x"}
        result, stats = apply_verbatim_fields(self.SCHEMA_V, payload, parse_data)
        assert result["criteria"] == "第一条内容\n第二条内容"
        assert stats["spans"] == {"criteria": ["p3-b2", "p3-b4"]}
        assert stats["span_blocks"] == {"criteria": ["p3-b2", "p3-b4"]}

    def test_text_value_with_evidence_blocks_records_the_derived_span(self):
        from services.extract_service import apply_verbatim_fields
        result, stats = apply_verbatim_fields(
            self.SCHEMA_V, {"criteria": "默写", "note": "x"}, self._parse_data(),
            evidence_blocks={"criteria": ["p3-b1", "p3-b2"]},
        )
        assert result["criteria"] == "第一条内容\n第二条内容"
        assert stats["spans"] == {"criteria": ["p3-b1", "p3-b2"]}

    def test_slice_failure_omits_field_not_raise(self):
        from services.extract_service import apply_verbatim_fields
        payload = {"criteria": {"start": "p9-b9", "end": "p3-b2"}, "note": "x"}
        result, stats = apply_verbatim_fields(self.SCHEMA_V, payload, self._parse_data())
        assert "criteria" not in result
        assert stats["failed"][0]["reason"] == "unknown_block"

    def test_non_coordinate_value_untouched(self):
        from services.extract_service import apply_verbatim_fields
        payload = {"criteria": None, "note": "直出值"}
        result, stats = apply_verbatim_fields(self.SCHEMA_V, payload, self._parse_data())
        assert result["note"] == "直出值" and result["criteria"] is None
        assert stats["sliced"] == 0
        result2, stats2 = apply_verbatim_fields(
            self.SCHEMA_V, {"criteria": "默写", "note": "x"}, self._parse_data(),
            evidence_blocks={"criteria": ["p3-b2"]},
        )
        assert result2["criteria"] == "第二条内容"
        assert stats2["sliced"] == 1

    def _sliced(self, payload, evidence):
        from services.extract_service import apply_verbatim_fields, _keep_verbatim_proof
        result, stats = apply_verbatim_fields(self.SCHEMA_V, payload, self._parse_data())
        proof, kept = _keep_verbatim_proof(payload, result, evidence, stats)
        return result, stats, proof, kept

    def test_range_answer_keeps_its_source_through_the_value_change(self):
        # project_task_evidence drops proof of changed values; the sliced field is presented as unchanged.
        from services.evidence import project_task_evidence
        raw = {"criteria": {"start": "p3-b1", "end": "p3-b2"}, "note": "x"}
        model_record = {"state": "supported", "reason": None, "supports": [{"block_id": "p3-b1"}], "context": []}
        result, stats, proof, kept = self._sliced(raw, {"/criteria": model_record, "/note": {"state": "no_support"}})
        assert result["criteria"] == "第一条内容\n第二条内容"
        assert proof["criteria"] == result["criteria"] and proof["note"] == "x"
        # The range's blocks are the record: they are where the platform took the text from.
        assert [ref["block_id"] for ref in kept["/criteria"]["supports"]] == ["p3-b1", "p3-b2"]
        assert kept["/note"] == {"state": "no_support"}
        projected = project_task_evidence(proof, result, kept)
        assert projected["/criteria"]["supports"] == [{"block_id": "p3-b1"}, {"block_id": "p3-b2"}]
        assert raw["criteria"] == {"start": "p3-b1", "end": "p3-b2"}

    def test_range_answer_without_a_model_record_gets_the_span_as_its_record(self):
        from services.evidence import project_task_evidence
        raw = {"criteria": {"start": "p3-b1", "end": "p3-b2"}, "note": "x"}
        result, stats, proof, kept = self._sliced(raw, {})
        assert kept["/criteria"]["state"] == "supported"
        assert project_task_evidence(proof, result, kept)["/criteria"]["supports"][1] == {"block_id": "p3-b2"}

    def test_start_and_end_records_fold_back_into_the_field(self):
        raw = {"criteria": {"start": "p3-b1", "end": "p3-b2"}, "note": "x"}
        _, _, _, kept = self._sliced(raw, {"/criteria/start": {"state": "supported", "supports": [{"block_id": "p3-b1"}]},
                                          "/criteria/end": {"state": "supported", "supports": [{"block_id": "p3-b2"}]}})
        assert set(kept) == {"/criteria"}
        assert [ref["block_id"] for ref in kept["/criteria"]["supports"]] == ["p3-b1", "p3-b2"]

    def test_without_sliced_fields_proof_is_untouched(self):
        from services.extract_service import _keep_verbatim_proof
        raw = {"criteria": None, "note": "x"}
        evidence = {"/note": {"state": "supported"}}
        proof, kept = _keep_verbatim_proof(raw, {"criteria": None, "note": "x"}, evidence, {"spans": {}})
        assert proof is raw and kept is evidence

    def test_unmarked_schema_noop(self):
        from services.extract_service import apply_verbatim_fields
        schema = {"type": "object", "properties": {"note": {"type": "string"}}}
        result, stats = apply_verbatim_fields(schema, {"note": "x"}, self._parse_data())
        assert result == {"note": "x"} and stats["verbatim_fields"] == 0


class TestVerbatimSnap:
    """显式逐字文本字段对齐回原文;普通字段保留配置语义。"""

    SCHEMA_V = {
        "type": "object",
        "properties": {
            "criteria": {"type": "string", "x-neoflow-verbatim": True},
            "objective": {"type": "string", "x-neoflow-verbatim": True},
            "note": {"type": "string"},
            "phase": {"type": "string", "enum": ["1. 年龄≥18周岁的患者，并且自愿签署知情同意书"]},
            "start_date": {"type": "string", "format": "date"},
        },
    }

    def _parse_data(self):
        return {"pages": [
            {"page_no": 2, "blocks": [
                {"id": "p2-b1", "type": "header", "text": "马来酸示例替辛片", "reading_order": 1},
                {"id": "p2-b2", "type": "text", "reading_order": 2,
                 "text": "2. 中性粒细胞计数$\\mathrm { A N C } { \\geq } 1 0 0 0 / \\mu \\mathrm { L }$，血小板正常"},
            ]},
            {"page_no": 1, "blocks": [
                {"id": "p1-b1", "type": "text", "reading_order": 1,
                 "text": "1. 年龄≥18周岁的患者，并目自愿签署知情同意书"},
            ]},
        ]}

    def test_text_value_snapped_and_coverage_recorded(self):
        from services.extract_service import apply_verbatim_fields
        payload = {
            "criteria": "1. 年龄≥18周岁的患者，并且自愿签署知情同意书；\n"
                        "2. 中性粒细胞计数ANC≥1000/μL，血小板正常。",
            "objective": "评估本品治疗鼻炎的疗效",
            "note": "1. 年龄≥18周岁的患者，并且自愿签署知情同意书",
            "phase": "1. 年龄≥18周岁的患者，并且自愿签署知情同意书",
            "start_date": "2026-01-01",
        }
        result, stats = apply_verbatim_fields(self.SCHEMA_V, payload, self._parse_data())
        assert result["criteria"] == (
            "1. 年龄≥18周岁的患者，并目自愿签署知情同意书\n"
            "2. 中性粒细胞计数ANC≥1000/μL，血小板正常"
        )
        assert result["objective"] == "评估本品治疗鼻炎的疗效"
        assert result["note"] == payload["note"]
        assert result["phase"] == payload["phase"] and result["start_date"] == "2026-01-01"
        assert stats["snapped"] == 1 and stats["sliced"] == 0
        assert set(stats["coverage"]) == {"criteria", "objective"}
        assert stats["coverage"]["criteria"] >= 0.85
        assert stats["coverage"]["objective"] < 0.85


class TestDetexInline:
    """MinerU 行内 LaTeX 转普通字符;非 LaTeX 的 $ 与行间公式不动。"""

    def _body(self, text, block_type="text"):
        from services.extract_service import _block_body
        return _block_body({"type": block_type, "text": text})

    def test_inline_tex_converted(self):
        assert self._body(
            "中性粒细胞计数$( \\mathrm { A N C } ) \\geq 1 0 0 0 / \\mathrm { u L }$（或"
            "$1 \\mathrm { x } 1 0 ^ { 9 } / \\mathrm { L } )$"
        ) == "中性粒细胞计数(ANC)≥1000/uL（或1x10^9/L)"

    def test_duplicated_close_paren_at_formula_boundary_dropped(self):
        assert self._body(
            "（或 $1 \\mathrm { x } 1 0 ^ { 9 } / \\mathrm { L } )$ ），血小板计数"
            "（或 $1 0 0 \\times 1 0 ^ { 9 } / \\mathrm { L } )$ （筛选时）"
        ) == "（或 1x10^9/L ），血小板计数（或 100×10^9/L) （筛选时）"
        assert self._body("（$( \\mathrm { A N C } )$）") == "（(ANC)）"

    def test_dollar_amounts_untouched(self):
        assert self._body("费用 $5 和 $10 不等") == "费用 $5 和 $10 不等"
        blanks = "not less than $____ per month for the Hosting Services and $____ per month"
        assert self._body(blanks) == blanks
        assert self._body("含量 $H_2O$") == "含量 H_2O"

    def test_display_math_untouched(self):
        text = "$$\n\\mathrm { G F R } = 1 4 0\n$$"
        assert self._body(text, "formula") == text


class TestVerbatimBlocksDerivation:
    """2c 兜底:模型未按坐标形态回时,从证据 blocks 首末派生切片区间。"""

    def _run(self, payload, evidence_blocks):
        from services.extract_service import apply_verbatim_fields
        schema = {"type": "object", "properties": {
            "criteria": {"type": "string", "x-neoflow-verbatim": True}}}
        parse_data = {"pages": [{"page_no": 1, "blocks": [
            {"id": "p1-b1", "type": "text", "text": "甲", "reading_order": 1},
            {"id": "p1-b2", "type": "text", "text": "乙", "reading_order": 2},
            {"id": "p1-b3", "type": "text", "text": "丙", "reading_order": 3},
        ]}]}
        return apply_verbatim_fields(schema, payload, parse_data, evidence_blocks=evidence_blocks)

    def test_span_from_evidence_blocks(self):
        result, stats = self._run({"criteria": "模型默写的整段"}, {"criteria": ["p1-b2", "p1-b3"]})
        assert result["criteria"] == "乙\n丙"
        assert stats["sliced"] == 1

    def test_no_blocks_no_slice(self):
        result, stats = self._run({"criteria": "默写值"}, {})
        assert result["criteria"] == "默写值"
        assert stats["sliced"] == 0

    def test_coordinate_form_still_wins(self):
        result, stats = self._run(
            {"criteria": {"start": "p1-b1", "end": "p1-b1"}}, {"criteria": ["p1-b3"]})
        assert result["criteria"] == "甲"


class TestVerbatimLabelTrim:
    """2c:切片首行是短标签行(「排除标准：」)时剥除重切。"""

    def test_label_line_trimmed(self):
        from services.extract_service import apply_verbatim_fields
        schema = {"type": "object", "properties": {
            "criteria": {"type": "string", "x-neoflow-verbatim": True}}}
        parse_data = {"pages": [{"page_no": 1, "blocks": [
            {"id": "p1-b1", "type": "text", "text": "排除标准：", "reading_order": 1},
            {"id": "p1-b2", "type": "text", "text": "1. 第一条", "reading_order": 2},
            {"id": "p1-b3", "type": "text", "text": "2. 第二条", "reading_order": 3},
        ]}]}
        result, stats = apply_verbatim_fields(
            schema, {"criteria": {"start": "p1-b1", "end": "p1-b3"}}, parse_data)
        assert result["criteria"] == "1. 第一条\n2. 第二条"
        assert stats["sliced"] == 1

    def test_no_label_kept_intact(self):
        from services.extract_service import apply_verbatim_fields
        schema = {"type": "object", "properties": {
            "criteria": {"type": "string", "x-neoflow-verbatim": True}}}
        parse_data = {"pages": [{"page_no": 1, "blocks": [
            {"id": "p1-b1", "type": "text", "text": "这是第一行内容不是标签", "reading_order": 1},
            {"id": "p1-b2", "type": "text", "text": "第二行", "reading_order": 2},
        ]}]}
        result, _ = apply_verbatim_fields(
            schema, {"criteria": {"start": "p1-b1", "end": "p1-b2"}}, parse_data)
        assert result["criteria"] == "这是第一行内容不是标签\n第二行"


class TestFoldEnumValues:
    """字形折叠:原文 Ⅲ(U+2162)折到 ASCII 候选「III期」。"""

    def test_roman_numeral_folded(self):
        from services.extract_service import fold_enum_values
        schema = {"type": "object", "properties": {
            "trial_phase": {"type": "string", "enum": ["I期", "II期", "III期"]}}}
        out = fold_enum_values(schema, {"trial_phase": "Ⅲ期"})
        assert out["trial_phase"] == "III期"

    def test_fullwidth_and_spaces_folded(self):
        from services.extract_service import fold_enum_values
        schema = {"type": "object", "properties": {
            "scope": {"type": "string", "enum": ["国内", "国际"]}}}
        assert fold_enum_values(schema, {"scope": "国 内"})["scope"] == "国内"

    def test_no_match_left_alone(self):
        from services.extract_service import fold_enum_values
        schema = {"type": "object", "properties": {
            "scope": {"type": "string", "enum": ["国内", "国际"]}}}
        assert fold_enum_values(schema, {"scope": "区域"})["scope"] == "区域"

    def test_exact_match_untouched(self):
        from services.extract_service import fold_enum_values
        schema = {"type": "object", "properties": {
            "scope": {"type": "string", "enum": ["国内", "国际"]}}}
        assert fold_enum_values(schema, {"scope": "国际"})["scope"] == "国际"


@pytest.mark.asyncio
async def test_execution_profile_and_repair_prompt_fingerprints(monkeypatch):
    from services.extract_provenance import fingerprint
    _patch_env(monkeypatch, llm_responses=[_llm_result("invalid json"),
        _task_result({"report_no": "WT-1", "conclusion": None})])
    result = await handle_extract_job(_job())
    assert result == {"report_no":"WT-1", "conclusion":None}
    _, engine = _committed_ok()
    profile = engine["execution_profile"]
    assert profile["sha256"] == fingerprint({k:v for k,v in profile.items() if k != "sha256"})
    calls = engine["usage"]["calls"]
    assert len(calls) == 2
    assert calls[0]["prompt_sha256"] != calls[1]["prompt_sha256"]
    assert all(len(c["prompt_sha256"]) == 64 for c in calls)


def test_profile_fingerprint_settings_drift_and_secret_exclusion(monkeypatch):
    from services.extract_provenance import execution_profile
    first = execution_profile(extract_service.settings)
    monkeypatch.setattr(extract_service.settings, "LLM_API_KEY", "secret-not-for-records")
    assert execution_profile(extract_service.settings) == first
    monkeypatch.setattr(extract_service.settings, "EXTRACT_TEMPERATURE", 0.77)
    assert execution_profile(extract_service.settings)["sha256"] != first["sha256"]
    assert "secret-not-for-records" not in json.dumps(execution_profile(extract_service.settings))


def test_optional_provenance_does_not_evict_legacy_metadata(monkeypatch):
    from services.extract_provenance import fingerprint
    spec = resolve_extract_spec(_job())
    calls = [{"unit":"doc", "model":"test", "prompt_sha256":fingerprint("test")}]
    proof = {"/report_no": {"state": "supported", "reason": None, "context": [],
                            "supports": [{"block_id": "p1-b1", "page_no": 1, "start": 0, "end": 2}]}}
    engine = build_engine(spec, calls, 1, evidence=proof)
    legacy = {k:v for k,v in engine.items() if k not in ("execution_profile", "evidence_by_path")}
    legacy["usage"] = {**legacy["usage"], "calls":[{"unit":"doc", "model":"test"}]}
    monkeypatch.setattr(extract_service, "ENGINE_MAX_BYTES", len(json.dumps(legacy, ensure_ascii=False).encode()))
    small = build_engine(spec, calls, 1, evidence=proof)
    assert {k:v for k,v in small.items() if k != "evidence_by_path"} == legacy
    assert small["evidence_by_path"] == engine["evidence_by_path"]
    assert "prompt_sha256" in calls[0]

@pytest.mark.asyncio
async def test_strategy_profile_rpc_unconfirmed_fails_closed(monkeypatch):
    _patch_env(monkeypatch)
    monkeypatch.setattr(
        extract_service, "ensure_extract_strategy_profile",
        AsyncMock(return_value={"status": "mystery", "profile": None}),
    )

    assert await handle_extract_job(_job()) is None

    commit = extract_service.commit_extract_job.await_args
    assert commit.args[3] == "failed"
    assert "strategy_profile_mystery" in commit.kwargs["error"]
    assert extract_service.invoke_llm.await_count == 0


@pytest.mark.asyncio
async def test_strategy_profile_rpc_invalid_envelope_fails_closed(monkeypatch):
    _patch_env(monkeypatch)
    monkeypatch.setattr(
        extract_service, "ensure_extract_strategy_profile",
        AsyncMock(return_value={"status": "existing", "profile": {
            "version": "strategy-profile-v1", "policy": {},
        }}),
    )

    assert await handle_extract_job(_job()) is None

    commit = extract_service.commit_extract_job.await_args
    assert commit.args[3] == "failed"
    assert commit.kwargs["error"].startswith("strategy_profile_invalid")

