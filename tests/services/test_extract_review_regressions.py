"""Review regressions: real extraction orchestration, synthetic provider/storage boundaries."""
import asyncio
import json
import os
import socket
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from services import extract_service as ex
from tests.services.test_extract_service import (
    _patch_env, _job, _parse_row, _llm_result, _task_result,
    JOB_ID, DOCUMENT_ID, TENANT_ID,
)


@pytest.fixture(autouse=True)
def no_external_network(monkeypatch):
    def reject(*args, **kwargs):
        raise AssertionError("verification attempted a real network connection")
    monkeypatch.setattr(socket.socket, "connect", reject)
    monkeypatch.setattr(socket.socket, "connect_ex", reject)


@pytest.fixture
def record(request):
    def save(value):
        if os.environ.get("NEOFLOW_VERIFY_EVIDENCE"):
            out = Path(os.environ["NEOFLOW_VERIFY_EVIDENCE"])
            out.mkdir(parents=True, exist_ok=True)
            (out / (request.node.name + ".json")).write_text(json.dumps(value, ensure_ascii=False, indent=2))
    return save


def test_normalized_field_and_explicit_verbatim(record):
    original = "研究药物组患者每次给药剂量为10毫克，每日两次口服使用"
    normalized = original.replace("毫克", "mg")
    schema = {"type":"object", "properties":{
        "dose":{"type":"string","description":"单位统一写为mg"},
        "quote":{"type":"string","x-neoflow-verbatim":True}}}
    data = {"pages":[{"page_no":1,"markdown":original,"blocks":[{"id":"p1-b1","type":"text","text":original}]}]}
    result, stats = ex.apply_verbatim_fields(schema, {"dose":normalized,"quote":normalized}, data)
    record({"source":original,"model_value":normalized,"result":result,"stats":stats})
    assert result == {"dose":normalized, "quote":original}


async def run_per_page(schema, data):
    spec = {"target":"per_page","data_schema":schema,"context_policy":"task-context-v2","thinking":None,"parse":{}}
    lost, usage, calls = asyncio.Event(), {"requests":0}, []
    deadline = datetime.now(timezone.utc) + timedelta(seconds=600)
    return await ex.run_per_page_task_extraction(spec=spec, parse_data=data, job_id=JOB_ID, worker_id="worker",
        attempts=1, lost=lost, usage=usage, deadline=deadline,
        request_gate=ex.RequestGate(JOB_ID, "worker", 1, lost, deadline, usage), calls=calls)


@pytest.mark.parametrize("concurrency", [1,2])
@pytest.mark.asyncio
async def test_per_page_evidence_preserves_each_row(monkeypatch, record, concurrency):
    _patch_env(monkeypatch)
    monkeypatch.setattr(ex.settings, "EXTRACT_UNIT_CONCURRENCY", concurrency)
    async def invoke(messages, **kw):
        n = 1 if "PAGE-ONE" in messages[-1]["content"] else 2
        return _task_result({"name":f"p{n}"}, block_id=f"p{n}-b1")
    monkeypatch.setattr(ex, "invoke_llm", invoke)
    schema = {"type":"object","properties":{"name":{"type":"string"}}}
    marks = {1:"PAGE-ONE p1", 2:"PAGE-TWO p2"}
    data = {"pages":[{"page_no":n,"blocks":[{"id":f"p{n}-b1","text":marks[n],"type":"text","reading_order":1}]} for n in [1,2]]}
    result = await run_per_page(schema, data)
    record({"data":result["payload"],"evidence":result["evidence"]})
    assert result["payload"] == [{"name":"p1"},{"name":"p2"}]
    assert result["evidence"]["/0/name"]["supports"][0]["block_id"] == "p1-b1"
    assert result["evidence"]["/1/name"]["supports"][0]["block_id"] == "p2-b1"


@pytest.mark.asyncio
async def test_evidence_json_pointer_escapes_field_names(monkeypatch):
    _patch_env(monkeypatch, llm_responses=[_llm_result(json.dumps({"data":{"a/b~c":"v"},"evidence":{"/a~1b~0c":{
        "state":"supported","reason":None,"context":[],"supports":[{"block_id":"p1-b1","quote":"v"}]}}}))])
    schema = {"type":"object","properties":{"a/b~c":{"type":"string"}}}
    data = {"pages":[{"page_no":1,"blocks":[{"id":"p1-b1","text":"v","type":"text","reading_order":1}]}]}
    result = await run_per_page(schema, data)
    assert result["payload"] == [{"a/b~c":"v"}]
    assert result["evidence"]["/0/a~1b~0c"]["supports"][0]["block_id"] == "p1-b1"


@pytest.mark.parametrize("target", ["per_doc", "per_page"])
def test_api_admission_worker_result_roundtrip(client,monkeypatch,record,target):
    from api.routes import extract as route
    from tests.conftest import USER_ID
    from api.main import app
    from api.dependencies.auth import CurrentUser
    async def identity(authorization=None):
        return CurrentUser(user_id=USER_ID, tenant_id=TENANT_ID, role="user", token="synthetic")
    for dependency in list(app.dependency_overrides):
        app.dependency_overrides[dependency] = identity
    monkeypatch.setattr("api.dependencies.auth.get_current_user", identity)
    value = "给药剂量为10mg，每日两次口服使用"
    count = 2 if target == "per_page" else 1
    data = {"pages":[{"page_no":n,"blocks":[{"id":f"p{n}-b1","type":"text","text":value.replace("mg","毫克")}]} for n in range(1,count+1)]}
    responses = [_llm_result(json.dumps({"data":{"dose":value},"evidence":{"/dose":{
        "state":"supported","reason":None,"context":[],
        "supports":[{"block_id":f"p{n}-b1","quote":value.replace("mg","毫克")}]}}},ensure_ascii=False))
        for n in range(1,count+1)]
    _patch_env(monkeypatch, parse_row=_parse_row(data), llm_responses=responses)
    schema = {"type":"object","properties":{"dose":{"type":"string","description":"单位统一写为mg"}}}
    document = {"id":DOCUMENT_ID,"tenant_id":TENANT_ID,"user_id":USER_ID,"file_path":"synthetic.pdf"}
    config = {"id":"verify-config","code":"VERIFY_EXTRACT","tenant_id":TENANT_ID,"type":"extract",
              "status":"draft","draft_definition":{"target":target,"data_schema":schema}}
    monkeypatch.setattr(route.configuration_service,"get_published_extract_configuration_by_code",AsyncMock(return_value=config))
    monkeypatch.setattr(ex.supabase_service,"get_document",AsyncMock(return_value=document))
    jobs, rows = {}, []
    async def create(**kw):
        jobs[JOB_ID] = {"job_id":JOB_ID,"created_by":kw["created_by"],"tenant_id":kw["tenant_id"],
            "document_ids":kw["related_document_ids"],"execution_spec":kw["execution_spec"],
            "locked_by":"verify-worker","attempts":1,"status":"processing"}
        return JOB_ID
    async def commit(job_id,worker,attempts,status,**kw):
        assert worker == "verify-worker" and attempts == 1
        jobs[job_id]["status"] = "completed" if status == "ok" else "failed"
        if status == "ok":
            rows.append({"id":"verify-result","job_id":job_id,"tenant_id":TENANT_ID,
                "data":kw["extract_data"],"engine":kw["engine"]})
        return jobs[job_id]["status"]
    monkeypatch.setattr(route,"create_job",create)
    monkeypatch.setattr(ex,"commit_extract_job",commit)
    monkeypatch.setattr(route,"get_job",AsyncMock(side_effect=lambda job_id: jobs.get(job_id)))
    monkeypatch.setattr(route.result_service,"list_results",AsyncMock(side_effect=lambda **kw: rows))
    admit = client.post("/api/extract/jobs",json={"template_code":"VERIFY_EXTRACT","document_ids":[DOCUMENT_ID]})
    assert admit.status_code == 201
    asyncio.run(ex.handle_extract_job(jobs[JOB_ID]))
    result = client.get(f"/api/jobs/{JOB_ID}/extract-result")
    record({"request":{"method":"POST","path":"/api/extract/jobs","template_code":"VERIFY_EXTRACT"},
        "admission_status":admit.status_code,"admission":admit.json(),"job_status":jobs[JOB_ID]["status"],
        "stored_result_count":len(rows),"result_status":result.status_code,"result":result.json()})
    assert result.status_code == 200 and jobs[JOB_ID]["status"] == "completed"
    assert result.json()["data"] == ([{"dose":value}]*2 if target == "per_page" else {"dose":value})
    policy = jobs[JOB_ID]["execution_spec"]["effective_params"].get("context_policy")
    assert policy == "task-context-v2"
    if target == "per_page":
        engine = result.json()["engine"]
        assert engine["evidence_by_path_format"] == "json_pointer_task_v1" and "evidence" not in engine
        assert engine["evidence_by_path"]["/0/dose"]["supports"][0]["block_id"] == "p1-b1"
        assert engine["evidence_by_path"]["/1/dose"]["supports"][0]["block_id"] == "p2-b1"
        assert engine["routing"]["mode"] == "per_page" and engine["routing"]["selected_pages"] == [1, 2]
    assert rows[0]["data"] == result.json()["data"] and len(rows) == 1


def test_large_per_page_evidence_is_dropped_together(monkeypatch):
    monkeypatch.setattr(ex, "EVIDENCE_MAX_BYTES", 1024)
    spec = ex.resolve_extract_spec(_job())
    spec["target"] = "per_page"
    proof = {"state":"supported","reason":None,"context":[],
             "supports":[{"block_id":f"p1-b{n}","page_no":1,"start":0,"end":2} for n in range(1000)]}
    engine = ex.build_engine(spec, [], 1, evidence={"/0/name":proof})
    assert engine["evidence_dropped"] is True
    assert "evidence" not in engine and "evidence_by_path" not in engine
    assert engine["evidence_by_path_format"] == "json_pointer_task_v1"
