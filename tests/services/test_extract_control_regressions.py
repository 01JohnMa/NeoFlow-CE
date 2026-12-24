"""Closeout of independently reproduced extraction control regressions."""
import asyncio
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from tenacity import wait_fixed
from services import extract_service as ex
from services.parser_adapter import parse_with_retry
from services.parse_result import Page, ParseResult
from tests.services.test_extract_service import _parse_row, _patch_env, _job, _task_result, JOB_ID, RESULT_ID
from tests.services.test_extract_review_regressions import record, no_external_network
from tests.services.test_task_extraction_execution import (
    _draft, _full_window, _owner_schema, _owner_source, _proof,
)


def short_deadline(monkeypatch, seconds=.01):
    monkeypatch.setattr(ex, "ensure_extract_budget", AsyncMock(return_value={
        "status":"initialized", "requests_used":0, "max_requests":200,
        "deadline":(datetime.now(timezone.utc)+timedelta(seconds=seconds)).isoformat()}))


def committed():
    call = ex.commit_extract_job.await_args
    return {"status":call.args[3], "error":call.kwargs.get("error"),
            "data":call.kwargs.get("extract_data"), "engine":call.kwargs.get("engine")}


def parse_fixture(monkeypatch):
    """A job whose parser fails transiently twice before succeeding; returns the call counters."""
    _patch_env(monkeypatch, llm_responses=[_task_result({"report_no":"R","conclusion":None})])
    monkeypatch.setattr(ex,"parse_with_retry",parse_with_retry.retry_with(wait=wait_fixed(0)))
    count={"parse":0,"gate":0}
    async def parse(path,params):
        count["parse"]+=1
        if count["parse"]<3: raise OSError("synthetic transient")
        return ParseResult(pages=[Page(1,10,10,markdown="page 1")])
    monkeypatch.setattr(ex,"get_parser_adapter",lambda params=None:NS(parse=parse))
    return count


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["ocr","binding","binding_recovery"])
async def test_initial_plan_deadline_cancels_pending_work(monkeypatch,record,phase):
    _patch_env(monkeypatch, llm_responses=[])
    store = {}
    state = {"started":False,"cancelled":False,"finished":False}
    async def slow():
        state["started"] = True
        # Stay pending until the production deadline wrapper cancels us.
        # The previous 10 ms job budget could expire during CI traceback
        # rendering, before this phase started at all.
        try: await asyncio.wait_for(asyncio.Event().wait(), timeout=10)
        except asyncio.CancelledError:
            state["cancelled"] = True
            raise
        state["finished"] = True
    async def commit(*args):
        store.update(_parse_row())
        return {"status":"bound","result_id":RESULT_ID}
    monkeypatch.setattr(ex,"commit_extract_parse_result",commit)
    if phase == "ocr":
        async def parse(path,params):
            await slow()
            return ParseResult(pages=[Page(n,10,10) for n in [1,2,3]])
        monkeypatch.setattr(ex,"get_parser_adapter",lambda params=None:NS(parse=parse))
    elif phase == "binding":
        async def slow_commit(*args):
            await slow()
            return await commit(*args)
        monkeypatch.setattr(ex,"commit_extract_parse_result",slow_commit)
    else:
        monkeypatch.setattr(ex,"commit_extract_parse_result",AsyncMock(side_effect=ConnectionError("synthetic lost response")))
        async def get(*args):
            await slow()
            return None
        monkeypatch.setattr(ex,"get_job",get)
    short_deadline(monkeypatch, seconds=1.0)
    start=time.monotonic();result=await ex.handle_extract_job(_job());elapsed=time.monotonic()-start
    saved=committed()
    record({"deadline_seconds":1.0,"elapsed_seconds":round(elapsed,4),**state,"result":result,"commit":saved,"binding_present":bool(store)})
    assert state["started"] and state["cancelled"] and not state["finished"]
    assert result is None and saved["status"] == "failed" and "deadline_exceeded" in saved["error"]
    assert not store


@pytest.mark.asyncio
async def test_every_parse_retry_rechecks_budget(monkeypatch,record):
    count=parse_fixture(monkeypatch)
    async def gate(stage): count["gate"]+=1
    await ex._parse_for_extract("unused",{},gate,None,"full_document_parse")
    record(count)
    assert count == {"parse":3,"gate":3}


@pytest.mark.asyncio
@pytest.mark.parametrize("denial", ["requests_exhausted","stale_token","deadline_exceeded","budget_uninitialized"])
async def test_parse_retry_denial_stops_further_parser_calls(monkeypatch,record,denial):
    count=parse_fixture(monkeypatch)
    async def gate(stage):
        count["gate"]+=1
        if count["gate"]==2: raise ex.ExtractFailure("budget_"+denial)
    caught=None
    try: await ex._parse_for_extract("unused",{},gate,None,"full_document_parse")
    except ex.ExtractFailure as error: caught=error.reason
    record({**count,"error":caught})
    assert count == {"parse":1,"gate":2} and caught == "budget_"+denial


@pytest.mark.asyncio
async def test_budget_check_transport_failure_is_not_a_parser_retry(monkeypatch,record):
    count=parse_fixture(monkeypatch)
    async def gate(stage):
        count["gate"]+=1
        raise OSError("synthetic budget RPC unavailable")
    caught=None
    try: await ex._parse_for_extract("unused",{},gate,None,"full_document_parse")
    except ex.ExtractFailure as error: caught=error.reason
    record({**count,"error":caught})
    assert count == {"parse":0,"gate":1} and caught == "budget_check_failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("denial", ["requests_exhausted","stale_token","deadline_exceeded","budget_uninitialized"])
async def test_parse_retry_job_denial_never_commits_success(monkeypatch,record,denial):
    count=parse_fixture(monkeypatch)
    async def consume(*args):
        count["gate"]+=1
        return {"allowed":count["gate"]<=2,"reason":denial,"requests_used":min(count["gate"],2)}
    monkeypatch.setattr(ex,"consume_extract_request",consume)
    result=await ex.handle_extract_job(_job());saved=committed()
    record({**count,"result":result,"commit":saved})
    assert count == {"parse":2,"gate":3}
    assert result is None and saved["status"]=="failed" and "budget_"+denial in saved["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("denial", ["requests_exhausted","stale_token","deadline_exceeded","budget_uninitialized"])
async def test_reread_denial_distinguishes_quota_from_control_loss(monkeypatch,record,denial):
    _full_window(monkeypatch)
    source=_owner_source()
    source["pages"][0]["blocks"][0]["text"] += " unverified 未注明"
    _patch_env(monkeypatch, parse_row=_parse_row(source), llm_responses=[_draft(
        {"owner":"Alice","unverified":"invented"},
        {"/owner":_proof("p1-b1","Alice"),"/unverified":_proof("p9-b9","invented")})])
    async def consume(*args):
        # The first draft is allowed; every later request (the reread) is denied.
        return {"allowed":ex.invoke_llm.await_count<1,"reason":denial,"requests_used":None}
    monkeypatch.setattr(ex,"consume_extract_request",consume)
    job=_job(schema=_owner_schema(["string","null"]))
    result=await ex.handle_extract_job(job);saved=committed()
    record({"result":result,"commit":saved})
    assert ex.invoke_llm.await_count == 1
    if denial=="requests_exhausted":
        assert result=={"owner":"Alice","unverified":None} and saved["status"]=="ok"
        reread=saved["engine"]["routing"]["context"]["reread"]
        assert reread["stop_reason"]=="budget_requests_exhausted" and reread["review_status"]=="not_completed"
    else:
        assert result is None and saved["status"]=="failed" and "budget_"+denial in saved["error"]


@pytest.mark.asyncio
async def test_claim_lost_before_binding_never_writes_parse_result(monkeypatch,record):
    _patch_env(monkeypatch, llm_responses=[])
    job=_job()
    lost=asyncio.Event();lost.set()
    called=AsyncMock()
    monkeypatch.setattr(ex,"commit_extract_parse_result",called)
    error=None
    try:
        await ex._commit_parse_result_with_recovery(job=job,document={},tenant_id="synthetic",
            parse_data={},parse_engine={},worker_id="worker",attempts=1,deadline=None,lost=lost)
    except ex.ExtractFailure as exc:error=exc.reason
    record({"error":error,"binding_rpc_calls":called.await_count})
    assert error=="claim_lost" and called.await_count==0


@pytest.mark.asyncio
async def test_local_claim_loss_stops_parse_retry(monkeypatch,record):
    count=parse_fixture(monkeypatch)
    lost=asyncio.Event()
    async def consume(*args):
        count["gate"]+=1
        return {"allowed":True,"requests_used":count["gate"]}
    async def parse(path,params):
        count["parse"]+=1
        lost.set()
        raise OSError("synthetic transient after claim lost")
    monkeypatch.setattr(ex,"consume_extract_request",consume)
    monkeypatch.setattr(ex,"get_parser_adapter",lambda params=None:NS(parse=parse))
    gate=ex.RequestGate(JOB_ID,"worker",1,lost,None,{"requests":0})
    error=None
    try: await ex._parse_for_extract("unused",{},gate,None,"full_document_parse")
    except ex.ExtractFailure as exc:error=exc.reason
    record({**count,"error":error})
    assert count=={"parse":1,"gate":1} and error=="claim_lost"


@pytest.mark.asyncio
async def test_claim_lost_during_parse_skips_binding(monkeypatch,record):
    _patch_env(monkeypatch, llm_responses=[])
    job=_job()
    lost=asyncio.Event()
    async def parse(path,params):
        lost.set()
        return ParseResult(pages=[Page(n,10,10) for n in [1,2]])
    monkeypatch.setattr(ex,"get_parser_adapter",lambda params=None:NS(parse=parse))
    rpc=AsyncMock(return_value={"status":"bound","result_id":RESULT_ID})
    monkeypatch.setattr(ex,"commit_extract_parse_result",rpc)
    document=await ex.supabase_service.get_document(job["document_ids"][0])
    error=None
    try:
        await ex.ensure_parse_binding(job,document,worker_id="worker",attempts=1,
                                      tenant_id=job["tenant_id"],lost=lost,deadline=None)
    except ex.ExtractFailure as exc:error=exc.reason
    record({"error":error,"binding_rpc_calls":rpc.await_count})
    assert error=="claim_lost" and rpc.await_count==0
