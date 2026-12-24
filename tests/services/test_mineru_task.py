"""Offline task-API replay. Real synthetic artifact shapes, fake HTTP only."""
import asyncio
import copy
import io
import json
import os
import zipfile
from pathlib import Path

import httpx
import pytest

from services.mineru_task_adapter import MinerUTaskApiAdapter, MinerUTaskApiError, extract_task_zip
from services.mineru_task_normalizer import normalize_task_middle, MinerUTaskOutputError

FIXTURES = Path(__file__).parents[1] / "fixtures" / "mineru_task"


@pytest.fixture(autouse=True)
def historical_flash_profile(monkeypatch):
    from config.settings import settings

    monkeypatch.setattr(settings, "MINERU_TASK_TIER", "flash")


def middle(mode="txt"):
    return json.loads((FIXTURES / f"{mode}-middle.json").read_text())


def output_zip(data=None, name="middle_json.json", image=b""):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(name, json.dumps(data or middle()))
        z.writestr("markdown.md", "Project name: ORCHID TEST\nProtocol ID: SYN-2026-001")
        z.writestr("structured_content.json", "{}")
        z.writestr("images/", "")
        if image:
            z.writestr("images/page_0_table_0.jpg", image)
    return buf.getvalue()


@pytest.mark.parametrize("mode,source,confidence", [("txt", "native-text", 1.0), ("ocr", "ocr", None)])
def test_real_synthetic_artifact_provenance_and_coordinates(mode, source, confidence):
    result = normalize_task_middle(middle(mode), native_text_confirmed=mode == "txt")
    p = result.pages[0]
    assert p.page_no == 1 and p.width == pytest.approx(595.2755737304688 * 96 / 72)
    assert p.blocks[0].bbox[0] / p.width == pytest.approx(.101 if mode == "txt" else .096)
    assert all(b.source == source and b.confidence == confidence for b in p.blocks)
    text = " ".join(b.text or "" for b in p.blocks)
    for expected in ["ORCHID TEST", "SYN-2026-001", "68", "15", "42 mg daily"]:
        assert expected in text
    assert result.engine["coverage"]["status"] == "complete"


def test_missing_source_never_fakes_native_confidence():
    data = middle(); data["extensions"]["mineru"].pop("parse_mode")
    b = normalize_task_middle(data).pages[0].blocks[0]
    assert (b.source, b.confidence) == ("unknown", None)


def test_empty_txt_scan_does_not_claim_complete_or_blank():
    data = middle(); data["pages"][0]["blocks"] = []
    result = normalize_task_middle(data)
    assert result.engine["coverage"]["status"] == "incomplete"
    assert result.engine["coverage"]["page_states"] == {"1": "unknown"}


@pytest.mark.parametrize("bad", [[0, 0, 20, 30], [0, float("nan"), 1, 1], [.9, 0, .2, 1]])
def test_refuse_ambiguous_coordinates(bad):
    data = middle(); data["pages"][0]["blocks"][0]["bbox"] = bad
    with pytest.raises(MinerUTaskOutputError, match="bbox"):
        normalize_task_middle(data)


def test_missing_geometry_retains_normalized_space():
    data = middle(); data["extensions"].pop("docvortex_layout")
    result = normalize_task_middle(data)
    assert result.pages[0].coordinate_space == "normalized-1000"
    assert result.pages[0].blocks[0].bbox == pytest.approx([101, 60, 379, 231])


def test_selected_original_pages_preserved_and_rebased_indices_rejected():
    data = middle(); data["pages"][0]["page_idx"] = 4
    data["metadata"]["document"]["page_count"] = 9
    data["is_full_document"] = False
    data["extensions"]["docvortex_layout"]["pages"][0]["page_idx"] = 4
    result = normalize_task_middle(data, requested_pages=[5])
    assert result.pages[0].page_no == 5 and result.pages[0].blocks[0].id == "p5-b1"
    with pytest.raises(MinerUTaskOutputError, match="identity"):
        normalize_task_middle(middle(), requested_pages=[5])


@pytest.mark.parametrize("change", ["schema", "duplicate_page"])
def test_unsupported_structure_fails_visibly(change):
    data = middle()
    if change == "schema": data["schema_version"] = "3.0"
    else: data["pages"].append(copy.deepcopy(data["pages"][0]))
    with pytest.raises(MinerUTaskOutputError): normalize_task_middle(data)


@pytest.mark.parametrize("change,named", [("unknown_block", "block type 'new-type'"), ("unknown_span", "content kind 'new-span'")])
def test_unrecognized_type_keeps_text_warns_and_blocks_parsed_state(change, named):
    data = middle()
    block = data["pages"][0]["blocks"][0]
    original = normalize_task_middle(copy.deepcopy(data))
    if change == "unknown_block": block["type"] = "new-type"
    else: block["content"][0]["type"] = "new-span"
    result = normalize_task_middle(data)
    kept = result.pages[0].blocks[0]
    assert kept.type == ("new-type" if change == "unknown_block" else original.pages[0].blocks[0].type)
    assert kept.text == original.pages[0].blocks[0].text  # 文字原样保留，没有丢
    assert any(named in warning for warning in result.warnings)
    assert result.engine["coverage"]["page_states"] == {"1": "unknown"}
    assert result.engine["coverage"]["status"] == "incomplete"


def test_zip_traversal_rejected(tmp_path):
    with pytest.raises(MinerUTaskApiError, match="Unsafe"):
        extract_task_zip(output_zip(name="../middle_json.json"), tmp_path)


class Scenario:
    def __init__(self, *, cached=False, disconnect=False, terminal="completed", bad_url=False, create_disconnect=False, image=b""):
        self.calls = []
        self.cached, self.disconnect, self.terminal = cached, disconnect, terminal
        self.bad_url, self.create_disconnect = bad_url, create_disconnect
        self.uploaded = cached
        self.image = image

    def handle(self, req):
        self.calls.append((req.method, req.url.path))
        assert req.headers["authorization"] == "Bearer synthetic-test-secret"
        path = req.url.path
        if req.method == "POST" and path.endswith("/cancel"):
            return httpx.Response(200, json={"status": "canceled"})
        if req.method == "POST":
            body = json.loads(req.content)
            assert body["tier"] == "flash" and body["ocr_mode"] == "auto"
            assert "model_version" not in body
            if self.create_disconnect: raise httpx.ReadError("lost create response")
            entry = {"file_id": "file_1", "status": "pending" if self.cached else "waiting-file"}
            if not self.cached:
                entry["upload"] = {"url": "http://task.test/mineru/v1/tasks/job_1/uploads/file_1", "headers": {}, "expires_at": 9999999999}
            return httpx.Response(202, json={"task_id": "job_1", "status": entry["status"], "files": [entry]})
        if req.method == "PUT":
            assert req.content.startswith(b"%PDF")
            self.uploaded = True
            if self.disconnect: raise httpx.ReadError("upload response lost")
            return httpx.Response(200, json={"status": "pending"})
        if path.endswith("/content"):
            return httpx.Response(200, content=output_zip(image=self.image))
        assert self.uploaded
        return httpx.Response(200, json={"task_id": "job_1", "status": self.terminal,
            "files": [{"file_id": "file_1", "status": self.terminal,
                "parse": {"tier": "flash", "duration_ms": 8, "parser_version": "4.1.3"},
                "result_url": "http://other.test/content" if self.bad_url else "http://task.test/mineru/v1/files/out_1/content"}]})


async def run_scenario(tmp_path, scenario, params=None):
    p = tmp_path / "synthetic.pdf"; p.write_bytes(b"%PDF-1.7 synthetic fixture")
    adapter = MinerUTaskApiAdapter(api_key="synthetic-test-secret", base_url="http://task.test/mineru", transport=httpx.MockTransport(scenario.handle))
    return await adapter.parse(str(p), {"poll_interval_seconds": 0, **(params or {})})


@pytest.mark.asyncio
@pytest.mark.parametrize("cached,disconnect", [(False, False), (True, False), (False, True)])
async def test_task_lifecycle_and_uncertain_upload_no_duplicate_task(tmp_path, cached, disconnect):
    scenario = Scenario(cached=cached, disconnect=disconnect)
    result = await run_scenario(tmp_path, scenario)
    # pdf + flash + auto 走原生文本确认路径（此前 fixture 无 %PDF- 前缀、内容不被识别为 pdf）。
    assert result.pages[0].blocks[0].source == "native-text"
    assert result.pages[0].blocks[0].confidence == 1.0
    assert result.engine["provider_task_id"] == "job_1"
    assert result.engine["http_requests"]["create"] == 1
    assert result.engine["upload_requests"] == (0 if cached else 1)
    assert result.engine["source_upload_required"] is not cached
    assert "synthetic-test-secret" not in json.dumps(result.to_dict())


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["partial", "failed", "canceled"])
async def test_non_success_terminal_is_not_success(tmp_path, terminal):
    with pytest.raises(MinerUTaskApiError, match=terminal):
        await run_scenario(tmp_path, Scenario(terminal=terminal))


@pytest.mark.asyncio
async def test_cross_origin_result_refused_before_download(tmp_path):
    scenario = Scenario(bad_url=True)
    with pytest.raises(MinerUTaskApiError, match="origin"):
        await run_scenario(tmp_path, scenario)
    assert not any(path.endswith("/content") for _, path in scenario.calls)


@pytest.mark.asyncio
async def test_result_of_a_long_document_with_many_page_crops_is_accepted(tmp_path):
    # A real 422-page PDF returned a 39 MiB ZIP, 98% of it JPEG crops.
    result = await run_scenario(tmp_path, Scenario(image=os.urandom(40 * 1024 * 1024)))
    assert result.pages[0].blocks


@pytest.mark.asyncio
async def test_result_over_the_download_limit_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr("services.mineru_task_adapter.MAX_ZIP_BYTES", 1024 * 1024)
    with pytest.raises(MinerUTaskApiError, match="download exceeds limits"):
        await run_scenario(tmp_path, Scenario(image=os.urandom(2 * 1024 * 1024)))


@pytest.mark.asyncio
async def test_uncertain_creation_never_outer_retried(tmp_path):
    from services.parser_adapter import parse_with_retry, is_retryable_parse_error
    scenario = Scenario(create_disconnect=True)
    with pytest.raises(MinerUTaskApiError) as error:
        await run_scenario(tmp_path, scenario)
    assert not is_retryable_parse_error(error.value)
    assert len(scenario.calls) == 1


@pytest.mark.asyncio
async def test_auth_rejection_no_retry_or_secret_in_error(tmp_path):
    def fail(req): return httpx.Response(401, json={"message": "synthetic-test-secret"})
    adapter = MinerUTaskApiAdapter(api_key="synthetic-test-secret", base_url="http://task.test", transport=httpx.MockTransport(fail))
    p = tmp_path / "x.pdf"; p.write_bytes(b"%PDF-1.7")
    with pytest.raises(MinerUTaskApiError, match="401") as error:
        await adapter.parse(str(p))
    assert "synthetic-test-secret" not in str(error.value)


def test_registry_and_effective_params_freeze(monkeypatch):
    from services.parser_adapter import get_parser_adapter
    from services.parse_service import build_parse_params
    from services.parse_request_service import build_execution_spec
    from services.configuration_service import PARSE_DEFAULTS
    from config.settings import settings
    monkeypatch.setattr(settings, "MINERU_TASK_BASE_URL", "http://task.test")
    assert get_parser_adapter().name == "mineru-task-api"
    assert get_parser_adapter({"backend": "mineru-task-api"}).name == "mineru-task-api"
    params = build_parse_params(configuration={"draft_definition": {"parse": {"backend": "mineru-task-api"}}})
    assert params["tier"] == "flash" and params["method"] == "auto"
    monkeypatch.setitem(PARSE_DEFAULTS, "backend", "mineru-task-api")
    spec = build_execution_spec(parse_mode="pipeline", target_pages=None)
    assert spec["effective_params"]["tier"] == "flash"


def test_task_profile_hash_distinguishes_tier_mode_origin_and_legacy_is_stable(tmp_path):
    from services.parse_service import annotate_parse_provenance
    import hashlib
    p = tmp_path / "x.bin"; p.write_bytes(b"source")
    def hash_for(params, origin="http://task.test"):
        result = normalize_task_middle(middle()); result.engine["service_origin"] = origin
        return annotate_parse_provenance(result, str(p), params).engine["parse_profile_hash"]
    params = {"backend": "mineru-task-api", "tier": "flash", "method": "auto"}
    baseline = hash_for(params)
    assert baseline == hash_for(dict(params))
    assert len({baseline, hash_for({**params, "tier": "standard"}), hash_for({**params, "method": "ocr"}), hash_for(params, "http://other.test")}) == 4
    legacy = {"parser": "mineru", "normalizer": "mineru-normalizer-v2", "params": {},
        "watermark": {"enabled": False, "threshold": 3}}
    expected = hashlib.sha256(json.dumps(legacy, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    assert hash_for({}) == expected


@pytest.mark.asyncio
async def test_pending_poll_and_transient_read_failure_resume_same_task(tmp_path):
    scenario = Scenario(cached=True)
    reads = 0
    def handle(req):
        nonlocal reads
        if req.method == "GET" and req.url.path.endswith("/job_1"):
            reads += 1
            if reads == 1: raise httpx.ReadError("temporary poll disconnect")
            if reads == 2:
                return httpx.Response(200, json={"task_id":"job_1", "status":"running", "files":[{"file_id":"file_1","status":"running"}]})
        return scenario.handle(req)
    p=tmp_path/'x.pdf'; p.write_bytes(b'%PDF-1.7')
    adapter=MinerUTaskApiAdapter(api_key="synthetic-test-secret",base_url="http://task.test/mineru",transport=httpx.MockTransport(handle))
    result=await adapter.parse(str(p),{"poll_interval_seconds":0})
    assert result.engine['http_requests']['create']==1 and reads==3


@pytest.mark.asyncio
async def test_deadline_cancels_owned_task_without_whole_parse_retry(tmp_path):
    calls=[]
    def handle(req):
        calls.append((req.method,req.url.path))
        if req.url.path.endswith('/cancel'):return httpx.Response(200,json={})
        return httpx.Response(200,json={"task_id":"job_1","status":"pending","files":[{"file_id":"file_1","status":"pending"}]})
    p=tmp_path/'x.pdf';p.write_bytes(b'%PDF-1.7')
    adapter=MinerUTaskApiAdapter(api_key='synthetic-test-secret',base_url='http://task.test',transport=httpx.MockTransport(handle))
    from services.parser_adapter import parse_with_retry
    with pytest.raises(MinerUTaskApiError,match='deadline'):
        await parse_with_retry(adapter,str(p),{"timeout_seconds":.01,"poll_interval_seconds":1})
    assert len([c for c in calls if c==('POST','/v1/tasks')])==1
    assert ('POST','/v1/tasks/job_1/cancel') in calls


@pytest.mark.asyncio
async def test_cancelled_error_is_not_swallowed(tmp_path):
    ready=asyncio.Event();calls=[]
    async def handle(req):
        calls.append(req.url.path)
        if req.url.path.endswith('/cancel'):return httpx.Response(200,json={})
        if req.method=='GET':
            ready.set();await asyncio.sleep(10)
        return httpx.Response(200,json={"task_id":"job_1","status":"pending","files":[{"file_id":"file_1","status":"pending"}]})
    p=tmp_path/'x.pdf';p.write_bytes(b'%PDF-1.7')
    adapter=MinerUTaskApiAdapter(api_key='synthetic-test-secret',base_url='http://task.test',transport=httpx.MockTransport(handle))
    task=asyncio.create_task(adapter.parse(str(p)))
    await ready.wait();task.cancel()
    with pytest.raises(asyncio.CancelledError):await task
    assert calls.count('/v1/tasks')==1 and '/v1/tasks/job_1/cancel' in calls


@pytest.mark.parametrize('params', [{'model_version':'hybrid'}, {'method':'bad'}, {'tier':'bad'}, {'page_ranges':'r1'}])
@pytest.mark.asyncio
async def test_unsupported_parameters_fail_before_network(tmp_path,params):
    def unexpected(req):raise AssertionError('network must not run')
    p=tmp_path/'x.pdf';p.write_bytes(b'%PDF-1.7')
    adapter=MinerUTaskApiAdapter(api_key='test',base_url='http://task.test',transport=httpx.MockTransport(unexpected))
    with pytest.raises(MinerUTaskApiError):await adapter.parse(str(p),params)


def test_vlm_mode_maps_to_explicit_standard_tier(monkeypatch):
    from config.settings import settings
    from services.mineru_task_adapter import effective_task_params
    monkeypatch.setattr(settings, "MINERU_TASK_TIER", "flash")
    vlm = effective_task_params({"model_version": "vlm"})
    assert vlm["tier"] == "standard" and vlm["method"] == "auto"
    assert "source_policy" not in vlm
    assert effective_task_params(vlm) == vlm
    assert effective_task_params({"model_version": "vlm", "tier": "basic"})["tier"] == "basic"
    assert effective_task_params({"model_version": "pipeline"})["tier"] == "flash"


@pytest.mark.asyncio
async def test_frozen_service_change_refused_before_network(tmp_path):
    adapter=MinerUTaskApiAdapter(api_key='test',base_url='http://task.test')
    with pytest.raises(MinerUTaskApiError,match='Frozen'):
        await adapter.parse(str(tmp_path/'x.pdf'),{'task_service_origin':'http://old.test'})


def test_unknown_confidence_cannot_be_fabricated():
    from services.parse_result import Block
    b=Block(id='p1-b1',type='text',bbox=[0,0,1,1],reading_order=1,source='unknown',confidence=1)
    assert b.confidence is None


def test_direct_extract_snapshot_freezes_task_profile(monkeypatch):
    from services.configuration_service import PARSE_DEFAULTS
    from services.extract_service import build_execution_spec, resolve_extract_spec
    from config.settings import settings
    monkeypatch.setitem(PARSE_DEFAULTS,'backend','mineru-task-api')
    monkeypatch.setattr(settings,'MINERU_TASK_BASE_URL','http://task.test/mineru')
    definition={'target':'per_doc','data_schema':{'type':'object','properties':{'name':{'type':'string'}}}}
    snapshot=build_execution_spec(definition)
    frozen=snapshot['effective_params']['parse']
    assert frozen['tier']=='flash' and frozen['task_service_origin']=='http://task.test/mineru'
    monkeypatch.setattr(settings,'MINERU_TASK_TIER','standard')
    monkeypatch.setattr(settings,'MINERU_TASK_BASE_URL','http://changed.test')
    assert resolve_extract_spec({'execution_spec':snapshot})['parse']==frozen


@pytest.mark.parametrize('default_backend',['mineru-task-api','mineru-api'])
def test_old_revision_and_snapshot_resolve_to_task_backend(monkeypatch,default_backend):
    # mineru-api 已退役：旧 Revision / 快照里缺省的或写着它的 backend 一律走 task 路径（含部署环境仍把默认值设成 mineru-api）。
    from services.configuration_service import PARSE_DEFAULTS
    from services.extract_service import resolve_extract_spec,execution_parse_params
    monkeypatch.setitem(PARSE_DEFAULTS,'backend',default_backend)
    definition={'target':'per_doc','data_schema':{'type':'object','properties':{'name':{'type':'string'}}}}
    for legacy_parse in [None,{}, {'model_version':'vlm'}, {'backend':'mineru-api'}]:
        revision={'id':'r-old','definition':{**definition,**({'parse':legacy_parse} if legacy_parse is not None else {})}}
        normalized=resolve_extract_spec({'configuration_revision_id':'r-old'},revision)
        params=execution_parse_params(normalized,revision)
        assert params['backend']=='mineru-task-api'
        if legacy_parse and legacy_parse.get('model_version')=='vlm':
            assert params['model_version']=='vlm' and params['tier']=='standard'
    snapshot={'capability':'extract','spec_version':'1','effective_params':definition}
    assert execution_parse_params(resolve_extract_spec({'execution_spec':snapshot}))['backend']=='mineru-task-api'


@pytest.mark.parametrize('frozen_parse',[{'backend':'mineru-api','model_version':'vlm'},{'model_version':'vlm'}])
def test_frozen_extract_snapshot_naming_retired_backend_runs_on_task_path(monkeypatch,frozen_parse):
    # 旧代码下默认后端是 mineru-api 时，抽取快照会把 parse:{backend:'mineru-api',...} 连同 context_policy 一起冻结。
    from config.settings import settings
    from services.extract_service import TASK_CONTEXT_POLICY,resolve_extract_spec,execution_parse_params
    from services.parser_adapter import get_parser_adapter
    monkeypatch.setattr(settings,'MINERU_TASK_BASE_URL','http://task.test/mineru')
    definition={'target':'per_doc','data_schema':{'type':'object','properties':{'name':{'type':'string'}}}}
    snapshot={'capability':'extract','spec_version':'1','effective_params':{**definition,'context_policy':TASK_CONTEXT_POLICY,'parse':frozen_parse}}
    params=execution_parse_params(resolve_extract_spec({'execution_spec':snapshot}))
    assert params['backend']=='mineru-task-api' and params['model_version']=='vlm' and params['tier']=='standard'
    assert get_parser_adapter(params).name=='mineru-task-api'


@pytest.mark.asyncio
async def test_published_profile_dispatch_and_result_keep_revision_authority(monkeypatch):
    from services.configuration_service import PARSE_DEFAULTS
    from services.extract_service import build_execution_spec,published_parse_profile_spec,resolve_extract_spec,execution_parse_params
    from services.job_runner import JobRunner
    from services.extract_result_view import resolve_result_view
    from config.settings import settings
    from unittest.mock import AsyncMock
    monkeypatch.setitem(PARSE_DEFAULTS,'backend','mineru-task-api')
    monkeypatch.setattr(settings,'MINERU_TASK_BASE_URL','http://task.test')
    definition={'target':'per_doc','data_schema':{'type':'object','properties':{'name':{'type':'string'}}}}
    revision={'id':'r-fixed','configuration_id':'c','definition':definition}
    meta=published_parse_profile_spec('r-fixed',build_execution_spec(definition))
    assert 'effective_params' not in meta and 'data_schema' not in meta
    job={'job_id':'j','tenant_id':'t','configuration_revision_id':'r-fixed','execution_spec':meta}
    monkeypatch.setattr('services.job_runner.configuration_service.get_revision',AsyncMock(return_value=revision))
    monkeypatch.setattr('services.job_runner.configuration_service.get_configuration',AsyncMock(return_value={'id':'c','type':'extract'}))
    kind,loaded,_=await JobRunner(handlers={})._resolve_dispatch(job)
    assert kind=='extract' and loaded==revision
    monkeypatch.setattr(settings,'MINERU_TASK_TIER','standard')
    monkeypatch.setattr(settings,'MINERU_TASK_BASE_URL','http://changed.test')
    profile=execution_parse_params(resolve_extract_spec(job,revision))
    assert profile['tier']=='flash' and profile['task_service_origin']=='http://task.test'
    view=await resolve_result_view(job,{'job_id':'j','tenant_id':'t','config_revision_id':'r-fixed'},AsyncMock(return_value=revision))
    assert view['status']=='available' and view['origin']=='revision'
    bad={**job,'configuration_revision_id':'other'}
    with pytest.raises(Exception,match='parse_profile_revision_mismatch'):resolve_extract_spec(bad,revision)
    assert (await resolve_result_view(bad,{'job_id':'j','tenant_id':'t','config_revision_id':'r-fixed'},AsyncMock(return_value=revision)))['status']=='unavailable'


@pytest.mark.asyncio
async def test_post_submission_local_io_never_retries_whole_task(tmp_path,monkeypatch):
    from services.parser_adapter import parse_with_retry
    scenario=Scenario()
    path=tmp_path/'x.pdf';path.write_bytes(b'%PDF-1.7')
    original=Path.read_bytes;reads=0
    def read(p):
        nonlocal reads
        if p==path:
            reads+=1
            if reads>1:raise OSError('local read failed')
        return original(p)
    monkeypatch.setattr(Path,'read_bytes',read)
    adapter=MinerUTaskApiAdapter(api_key='synthetic-test-secret',base_url='http://task.test/mineru',transport=httpx.MockTransport(scenario.handle))
    with pytest.raises(MinerUTaskApiError,match='Local IO'):
        await parse_with_retry(adapter,str(path),{'poll_interval_seconds':0})
    assert scenario.calls.count(('POST','/mineru/v1/tasks'))==1


def rich_middle():
    """Synthetic values in the richer structural shapes observed in the real ZIP."""
    data=middle();blocks=[]
    examples=[
        ('header',[{'type':'text','content':'Header synthetic'}]),
        ('image',[{'type':'image_body','index':1,'bbox':[0,0,.1,.1],'image_path':'images/synthetic.png','content':''}]),
        ('doc_title',[{'type':'text','content':'Document synthetic'}]),
        ('paragraph_title',[{'type':'text','content':'Section synthetic'}]),
        ('index',[{'type':'text','content':[{'type':'text','content':'Section A '},{'type':'text','content':'3'}]}]),
        ('table',[{'type':'table_body','content':'<table><tr><td>68</td></tr></table>','image_path':'images/table.png'},
                  {'type':'table_caption','content':[{'type':'text','content':'Table synthetic '},{'type':'text','content':'Units mg'}]}]),
        ('text',[{'type':'text','content':[{'type':'text','content':'Nested first '}, {'type':'text','content':[{'type':'text','content':'Nested second'}]}]}]),
        ('footer',[{'type':'text','content':'Footer synthetic'}]),
    ]
    for i,(kind,content) in enumerate(examples):
        blocks.append({'index':i,'type':kind,'bbox':[.1,.1,.9,.2],'content':content,
                       **({'level':1 if kind=='doc_title' else 2} if kind in ('doc_title','paragraph_title') else {})})
    data['pages'][0]['blocks']=blocks
    return data


def test_rich_docvortex_preserves_nested_text_tables_titles_and_image_placeholders():
    result=normalize_task_middle(rich_middle());blocks=result.pages[0].blocks
    assert len(blocks)==8
    assert [b.type for b in blocks]==['header','image','doc_title','paragraph_title','index','table','text','footer']
    assert blocks[4].text=='Section A 3'
    assert blocks[5].table_html=='<table><tr><td>68</td></tr></table>'
    assert blocks[5].text=='Table synthetic Units mg'
    assert blocks[6].text=='Nested first Nested second'
    assert blocks[1].image_path=='images/synthetic.png'
    assert (blocks[1].source,blocks[1].confidence)==('unknown',None)
    assert 'visual content has not been interpreted' in blocks[1].text
    assert result.engine['artifact_image_refs']=={'p1-b2':['images/synthetic.png'],'p1-b6':['images/table.png']}
    assert result.engine['image_assets_persisted'] is False
    assert result.engine['normalizer']=='docvortex-middle-2.0-v12'
    assert result.engine['provider_heading_levels']=={'p1-b3':1,'p1-b4':2}


@pytest.mark.parametrize('path',['../outside.png','/absolute.png','https://other.test/image.png','images\\outside.png'])
def test_unsafe_artifact_image_path_is_rejected(path):
    data=rich_middle();data['pages'][0]['blocks'][1]['content'][0]['image_path']=path
    with pytest.raises(MinerUTaskOutputError,match='Unsafe'):
        normalize_task_middle(data)


def test_unknown_nested_content_and_excessive_nesting_are_not_silently_dropped():
    data=rich_middle();data['pages'][0]['blocks'][6]['content'][0]['content'][0]['type']='new-unknown'
    result=normalize_task_middle(data)
    assert 'Nested first' in result.pages[0].blocks[6].text  # 未识别节点的文字没有丢
    assert any("content kind 'new-unknown'" in warning for warning in result.warnings)
    assert result.engine['coverage']['page_states']=={'1':'unknown'}
    leaf={'type':'text','content':'deep'}
    for _ in range(40):leaf={'type':'text','content':[leaf]}
    data=middle();data['pages'][0]['blocks'][0]['content']=[leaf]
    with pytest.raises(MinerUTaskOutputError,match='nesting'):normalize_task_middle(data)


def test_image_only_page_does_not_claim_text_coverage():
    data=rich_middle();data['pages'][0]['blocks']=data['pages'][0]['blocks'][1:2]
    result=normalize_task_middle(data)
    assert result.engine['coverage']['status']=='incomplete'
    assert result.engine['coverage']['page_states']=={'1':'unknown'}


def test_header_or_text_cannot_certify_uninterpreted_image_coverage(tmp_path):
    from services.parse_service import annotate_parse_provenance
    data=rich_middle();data['pages'][0]['blocks']=data['pages'][0]['blocks'][:2]
    result=normalize_task_middle(data)
    assert result.engine['coverage']['status']=='incomplete'
    assert result.engine['coverage']['page_inventory_complete'] is True
    assert result.engine['coverage']['uninterpreted_image_pages']==[1]
    assert result.engine['coverage']['reason']=='uninterpreted_visual_content'
    path=tmp_path/'source.bin';path.write_bytes(b'synthetic')
    annotate_parse_provenance(result,str(path),{'backend':'mineru-task-api','tier':'flash','method':'auto'})
    assert result.engine['coverage']['status']=='incomplete'
    assert result.engine['coverage']['reason']=='uninterpreted_visual_content'


def test_inline_caption_identifier_is_not_split():
    data=rich_middle();caption=data['pages'][0]['blocks'][5]['content'][1]
    caption['content']=[{'type':'text','content':'SYN-'},{'type':'text','content':'2026-001'}]
    assert normalize_task_middle(data).pages[0].blocks[5].text=='SYN-2026-001'


def test_footnotes_page_numbers_and_image_equation_are_preserved():
    formula_kind, formula_content = "equation", ""
    data=rich_middle();blocks=data['pages'][0]['blocks']
    blocks[1]['content'].append({'type':'image_footnote','content':[{'type':'text','content':'Image note exact'}]})
    blocks[5]['content'].append({'type':'table_footnote','content':[{'type':'text','content':'Table note exact'}]})
    blocks.extend([
        {'index':8,'type':'page_footnote','bbox':[0,.8,1,.9],'content':[{'type':'text','content':'Exception footnote exact'}]},
        {'index':9,'type':'page_number','bbox':[0,.9,1,1],'content':[{'type':'text','content':'9'}]},
        {'index':10,'type':formula_kind,'bbox':[0,.5,1,.6],'image_path':'images/formula.png','content':formula_content},
    ])
    result=normalize_task_middle(data);out=result.pages[0].blocks
    assert len(out)==11
    assert out[8].type=='page_footnote' and out[8].text=='Exception footnote exact'
    assert out[9].type=='page_number' and out[9].text=='9'
    assert out[10].type=='equation' and out[10].latex is None
    assert out[10].source=='unknown' and out[10].confidence is None
    assert 'mathematical content has not been interpreted' in out[10].text
    assert result.engine['artifact_image_refs']['p1-b11']==['images/formula.png']
    assert 'Image note exact' in out[1].text and 'Table note exact' in out[5].text
    assert result.engine['coverage']['status']=='incomplete'


def test_page_with_omitted_blocks_retains_unknown_physical_page():
    data=rich_middle()
    data['pages'][0].pop('blocks')
    result=normalize_task_middle(data)
    assert len(result.pages)==1 and result.pages[0].page_no==1
    assert result.pages[0].blocks==[]
    assert result.engine['coverage']['status']=='incomplete'
    data['pages'][0]['blocks']=None
    with pytest.raises(MinerUTaskOutputError, match='blocks must be an array'):
        normalize_task_middle(data)
