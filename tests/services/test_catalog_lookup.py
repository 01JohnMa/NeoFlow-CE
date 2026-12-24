"""ADR-0043 目录 lookup 测试：打分与输出、工具提供表、快照往返、长清单跳过、
目录校验与出处、不带 catalog 时提示词与工具和改动前一致。"""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from services import extract_service, long_lists
from services.evidence import catalog_derived_leaves, catalog_derived_paths
from services.extract_provenance import fingerprint
from services.extract_service import (
    ExtractFailure,
    build_execution_spec,
    published_parse_profile_spec,
    resolve_extract_spec,
)
from services.source_tools import (
    AGENT_ANSWER_NOW,
    AGENT_CATALOG_SEEN,
    AGENT_LOOKUP_FIRST,
    AGENT_READ_SOURCE,
    CatalogIndex,
    DUPLICATE_RESULT_TEXT,
    LOOKUP_TOOL,
    SourceToolError,
    SourceWorkspace,
    TOOLS,
)
from tests.services.test_extract_agent_tools import (
    _agent_job,
    _agent_on,
    _grep_rounds,
    _owner_schema,
    _owner_source,
    _small_window,
    _tool_result,
    _two_page_source,
)
from tests.services.test_extract_service import (
    _committed_ok,
    _llm_result,
    _parse_row,
    _patch_env,
)
from tests.services.test_task_extraction_execution import (
    _draft,
    _full_window,
    _proof,
)


@pytest.fixture(autouse=True)
def _catalog_contract_without_agentic_budget(monkeypatch):
    """Keep ADR-0043's original whole-source lookup-only contract under test.

    ADR-0045's default Agentic budget also offers document tools on a whole
    source; the budget + catalog interaction has its own test below.
    """
    monkeypatch.setattr(extract_service.settings, "EXTRACT_AGENTIC_BUDGET_ENABLED", False)


def _hospitals():
    return [
        {"inst_no": "A01", "name": "浙江大学医学院附属第一医院", "region": "浙江"},
        {"inst_no": "A02", "name": "四川大学华西医院", "region": "四川"},
        {"inst_no": "A03", "name": "复旦大学附属中山医院", "region": "上海"},
        {"inst_no": "A04", "name": "北京协和医院", "region": "北京"},
        {"inst_no": "A05", "name": "上海交通大学医学院附属瑞金医院", "region": "上海"},
        {"inst_no": "A06", "name": "华中科技大学同济医学院附属协和医院", "region": "湖北"},
    ]


def _source(text="医院名称：浙大一院", block_id="p1-b1"):
    return {"pages": [{"page_no": 1, "blocks": [
        {"id": block_id, "type": "text", "text": text, "reading_order": 1},
    ]}]}


def _catalog_schema(nullable=True):
    institution = {"type": "string", "x-neoflow-catalog-key": "name"}
    if nullable:
        institution = {"type": ["string", "null"], "x-neoflow-catalog-key": "name"}
    return {"type": "object", "properties": {"institution": institution},
            "additionalProperties": False}


async def _run_task(monkeypatch, spec, parse_data, responses):
    _full_window(monkeypatch)
    monkeypatch.setattr(extract_service, "consume_extract_request",
                        AsyncMock(return_value={"allowed": True, "reason": None, "requests_used": None}))
    responses = list(responses)

    async def fake_invoke(messages, **kwargs):
        return responses.pop(0)

    monkeypatch.setattr(extract_service, "invoke_llm", AsyncMock(side_effect=fake_invoke))
    calls = []
    result = await extract_service.run_task_extraction(
        spec=spec, parse_data=parse_data, job_id="job", worker_id="worker", attempts=1,
        lost=asyncio.Event(), usage={"requests": 0}, deadline=None,
        request_gate=AsyncMock(), calls=calls,
    )
    return result, calls


async def _run_small_task(monkeypatch, schema, parse_data, responses, *, catalog=None):
    _small_window(monkeypatch)
    monkeypatch.setattr(extract_service, "consume_extract_request",
                        AsyncMock(return_value={"allowed": True, "reason": None, "requests_used": None}))
    responses = list(responses)

    async def fake_invoke(messages, **kwargs):
        return responses.pop(0)

    monkeypatch.setattr(extract_service, "invoke_llm", AsyncMock(side_effect=fake_invoke))
    calls = []
    result = await extract_service.run_task_extraction(
        spec=_agentic_spec(schema, catalog), parse_data=parse_data,
        job_id="job", worker_id="worker", attempts=1,
        lost=asyncio.Event(), usage={"requests": 0}, deadline=None,
        request_gate=AsyncMock(), calls=calls,
    )
    return result, calls


def _agentic_spec(schema, catalog=None):
    spec = {
        "target": "per_doc", "data_schema": schema, "schema_source": "data_schema",
        "context_policy": "task-context-v2", "extraction_strategy": "source_page_routed",
    }
    if catalog is not None:
        spec["catalog"] = catalog
    return spec


# ---------------------------------------------------------------- lookup 打分


def test_lookup_finds_the_full_name_for_an_abbreviation():
    index = CatalogIndex(_hospitals())
    text = index.lookup(["浙大一院"])
    lines = text.splitlines()
    assert lines[0] == "【浙大一院】"
    assert json.loads(lines[1]) == _hospitals()[0]


def test_lookup_finds_the_hospital_for_a_typo():
    index = CatalogIndex(_hospitals())
    text = index.lookup(["华西医阮"])
    lines = text.splitlines()
    assert lines[0] == "【华西医阮】"
    assert json.loads(lines[1]) == _hospitals()[1]


def test_lookup_returns_one_section_per_query_and_a_no_result_line():
    index = CatalogIndex(_hospitals())
    text = index.lookup(["浙大一院", "zzz"])
    sections = text.split("\n【")
    assert sections[0].startswith("【浙大一院】\n{")
    assert sections[1] == "zzz】目录里没有相近的记录"


def test_lookup_records_are_compact_json_with_all_fields():
    index = CatalogIndex(_hospitals())
    line = index.lookup(["北京协和医院"]).splitlines()[1]
    assert line == json.dumps(_hospitals()[3], ensure_ascii=False, separators=(",", ":"))


def test_lookup_ties_prefer_the_shorter_search_text_then_catalog_order():
    # 「华西」在 BM25 上排第一、「华西医院」在字符覆盖上排第一：融合同分，
    # 检索文本更短的「华西」在前，与目录顺序无关。
    records = [{"name": "华西医院"}, {"name": "华西"}]
    text = CatalogIndex(records).lookup(["华西院"])
    assert json.loads(text.splitlines()[1]) == {"name": "华西"}
    # 两条记录完全一样时按目录原顺序返回。
    same = [{"id": "1", "name": "同名机构"}, {"id": "2", "name": "同名机构"}]
    text = CatalogIndex(same).lookup(["同名机构"])
    assert [json.loads(line)["id"] for line in text.splitlines()[1:]] == ["1", "2"]
    # 结果确定：重复查询输出逐字相同。
    index = CatalogIndex(_hospitals())
    assert index.lookup(["华西医阮"]) == index.lookup(["华西医阮"])


def test_lookup_top_clamps_and_orders_by_fusion():
    index = CatalogIndex(_hospitals())
    text = index.lookup(["医院"], top=20)
    assert len(text.splitlines()) - 1 == len(_hospitals())
    text = index.lookup(["医院"], top=1)
    assert len(text.splitlines()) - 1 == 1


def test_lookup_rejects_bad_arguments():
    index = CatalogIndex(_hospitals())
    with pytest.raises(SourceToolError):
        index.lookup("浙大一院")
    with pytest.raises(SourceToolError):
        index.lookup([])
    with pytest.raises(SourceToolError):
        index.lookup(["q"] * 51)
    with pytest.raises(SourceToolError):
        index.lookup(["ok", "  "])
    with pytest.raises(SourceToolError):
        index.lookup(["ok"], top="8")


# ------------------------------------------------------ workspace 与工具提供表


def _workspace(catalog=None, *, sent_all=True):
    parse_data = _source()
    _, visible = extract_service.render_document_source_with_blocks(parse_data["pages"])
    sent = list(visible) if sent_all else []
    return SourceWorkspace(parse_data, visible, sent=sent, catalog=catalog)


def test_agent_tools_follow_the_adr_offer_table():
    assert _workspace(sent_all=True).agent_tools() == []
    assert _workspace(sent_all=False).agent_tools() == TOOLS
    assert _workspace(_hospitals(), sent_all=True).agent_tools() == [LOOKUP_TOOL]
    assert _workspace(_hospitals(), sent_all=False).agent_tools() == TOOLS + [LOOKUP_TOOL]


def test_lookup_call_needs_a_catalog_and_deduplicates():
    without = _workspace(sent_all=True)
    assert without.call("lookup", '{"queries": ["浙大一院"]}') == "参数有误：本任务没有目录，不能 lookup"
    with_catalog = _workspace(_hospitals(), sent_all=True)
    first = with_catalog.call("lookup", '{"queries": ["浙大一院"]}')
    assert first.startswith("【浙大一院】")
    assert with_catalog.call("lookup", '{"queries": ["浙大一院"]}') == DUPLICATE_RESULT_TEXT
    assert with_catalog.call("lookup", '{"queries": ["华西医阮"], "top": 3}').startswith("【华西医阮】")
    assert with_catalog.call("lookup", '{"queries": "浙大一院"}').startswith("参数有误：")


# ------------------------------------------------------------- 快照往返


def test_catalog_freezes_into_the_spec_and_survives_the_round_trip():
    definition = {
        "target": "per_doc", "extraction_strategy": "source_page_routed",
        "root_instruction": "整体抽取说明",
        "data_schema": {"type": "object", "properties": {}},
    }
    spec = build_execution_spec(definition, catalog=_hospitals())
    assert spec["effective_params"]["catalog"] == _hospitals()
    resolved = resolve_extract_spec({"execution_spec": spec})
    assert resolved["catalog"] == _hospitals()

    without = build_execution_spec(definition)
    assert "catalog" not in without["effective_params"]
    assert "catalog" not in resolve_extract_spec({"execution_spec": without})


def test_catalog_survives_the_revision_parse_profile_envelope():
    definition = {
        "target": "per_doc", "extraction_strategy": "agentic_source_page_routed",
        "root_instruction": "整体抽取说明",
        "data_schema": {"type": "object", "properties": {}},
    }
    spec = build_execution_spec(definition, catalog=_hospitals())
    envelope = published_parse_profile_spec("rev-1", spec)
    assert envelope["catalog"] == _hospitals()
    resolved = resolve_extract_spec(
        {"execution_spec": envelope, "configuration_revision_id": "rev-1"},
        revision={"id": "rev-1", "definition": definition},
    )
    assert resolved["catalog"] == _hospitals()


def test_catalog_snapshot_validation_rejects_bad_records():
    for bad in ([], [{"a": 1}], "not-a-list", [{1: "x"}]):
        with pytest.raises(ExtractFailure) as exc:
            resolve_extract_spec({"execution_spec": build_execution_spec(
                {"target": "per_doc", "data_schema": {"type": "object", "properties": {}}},
                catalog=bad,
            )})
        assert exc.value.reason == "catalog_invalid"


# ------------------------------------------------- 长清单跳过与第一遍工具循环


@pytest.mark.asyncio
async def test_catalog_skips_the_long_list_plan(monkeypatch):
    _full_window(monkeypatch)
    planner = AsyncMock(return_value=(None, {"status": "none"}))
    monkeypatch.setattr(long_lists, "plan_long_lists", planner)
    schema = {"type": "object", "properties": {"owner": {"type": "string"}},
              "additionalProperties": False}
    draft = _draft({"owner": "Alice"}, {"/owner": _proof("p1-b1", "owner Alice")})
    result, _ = await _run_task(monkeypatch, _agentic_spec(schema, _hospitals()), _source(), [draft])

    planner.assert_not_awaited()
    assert result["context_trace"]["long_lists"] == {"status": "skipped_catalog"}
    assert result["routing"]["context"]["long_lists"]["status"] == "skipped_catalog"


@pytest.mark.asyncio
async def test_without_catalog_the_long_list_plan_still_runs(monkeypatch):
    _full_window(monkeypatch)
    planner = AsyncMock(return_value=(None, {"status": "none"}))
    monkeypatch.setattr(long_lists, "plan_long_lists", planner)
    schema = {"type": "object", "properties": {"owner": {"type": "string"}},
              "additionalProperties": False}
    draft = _draft({"owner": "Alice"}, {"/owner": _proof("p1-b1", "owner Alice")})
    await _run_task(monkeypatch, _agentic_spec(schema), _source(), [draft])
    planner.assert_awaited_once()


@pytest.mark.asyncio
async def test_partial_source_with_catalog_offers_document_tools_plus_lookup(monkeypatch):
    # 小窗口把第 2 页挤出首轮（_run_task 的 _full_window 会把窗口放大，这里自己搭）。
    _small_window(monkeypatch)
    monkeypatch.setattr(extract_service, "consume_extract_request",
                        AsyncMock(return_value={"allowed": True, "reason": None, "requests_used": None}))
    responses = [
        _tool_result("call-lookup", "lookup", '{"queries": ["浙大一院"]}'),
        _draft({"institution": "浙江大学医学院附属第一医院"},
               {"/institution": _proof("p1-b1", "owner Alice")}),
    ]

    async def fake_invoke(messages, **kwargs):
        return responses.pop(0)

    monkeypatch.setattr(extract_service, "invoke_llm", AsyncMock(side_effect=fake_invoke))
    result = await extract_service.run_task_extraction(
        spec=_agentic_spec(_catalog_schema(), _hospitals()),
        parse_data=_two_page_source(), job_id="job", worker_id="worker", attempts=1,
        lost=asyncio.Event(), usage={"requests": 0}, deadline=None,
        request_gate=AsyncMock(), calls=[])

    first = extract_service.invoke_llm.await_args_list[0].kwargs
    assert first["tools"] == TOOLS + [LOOKUP_TOOL]
    prompt = extract_service.invoke_llm.await_args_list[0].args[0][1]["content"]
    assert "目录不是原文" in prompt
    assert "- /institution：目录列「name」" in prompt
    assert result["payload"]["institution"] == "浙江大学医学院附属第一医院"
    assert result["evidence"]["/institution"]["state"] == "supported"


@pytest.mark.asyncio
async def test_whole_source_with_catalog_offers_only_lookup(monkeypatch):
    _full_window(monkeypatch)
    draft = _draft({"institution": "浙江大学医学院附属第一医院"},
                   {"/institution": _proof("p1-b1", "浙大一院")})
    responses = [
        _tool_result("call-lookup", "lookup", '{"queries": ["浙大一院"]}'),
        draft,
    ]
    result, _ = await _run_task(
        monkeypatch, _agentic_spec(_catalog_schema(), _hospitals()), _source(), responses)

    first = extract_service.invoke_llm.await_args_list[0].kwargs
    assert first["tools"] == [LOOKUP_TOOL]
    assert first["json_mode"] is False
    assert result["context_trace"]["catalog"]["lookup_calls"] == 1
    assert result["routing"]["context"]["catalog"]["lookup_calls"] == 1


@pytest.mark.asyncio
async def test_agentic_budget_with_catalog_offers_document_tools_plus_lookup(monkeypatch):
    # ADR-0045 Agentic budget opens the shared document tool loop on a whole source.
    monkeypatch.setattr(extract_service.settings, "EXTRACT_AGENTIC_BUDGET_ENABLED", True)
    _full_window(monkeypatch)
    draft = _draft({"institution": "浙江大学医学院附属第一医院"},
                   {"/institution": _proof("p1-b1", "浙大一院")})
    responses = [
        _tool_result("call-lookup", "lookup", '{"queries": ["浙大一院"]}'),
        draft,
    ]
    result, _ = await _run_task(
        monkeypatch, _agentic_spec(_catalog_schema(), _hospitals()), _source(), responses)

    first = extract_service.invoke_llm.await_args_list[0].kwargs
    assert first["tools"] == TOOLS + [LOOKUP_TOOL]
    assert first["thinking"] == "disabled"
    prompt = extract_service.invoke_llm.await_args_list[0].args[0][1]["content"]
    assert "目录不是原文" in prompt
    assert result["routing"]["context"]["agentic_budget"]["strategy"] == "source_page_routed"
    agent = result["context_trace"]["agent"]
    assert agent["status"] == "answered"
    assert agent["tools"] == {"lookup": 1}


# ------------------------------------------------- 没查目录就作答的兜底


@pytest.mark.asyncio
async def test_answer_without_lookup_is_bounced_once(monkeypatch):
    first = _draft({"institution": None}, {"/institution": _no_support()})
    first.reasoning_content = "先按原文判断"
    responses = [
        first,
        _tool_result("call-lookup", "lookup", '{"queries": ["浙大一院"]}'),
        _draft({"institution": "浙江大学医学院附属第一医院"},
               {"/institution": _proof("p1-b1", "浙大一院")}),
    ]
    result, _ = await _run_task(
        monkeypatch, _agentic_spec(_catalog_schema(), _hospitals()), _source(), responses)

    requests = extract_service.invoke_llm.await_args_list
    assert len(requests) == 3
    second_messages = requests[1].args[0]
    assert second_messages[-2] == {
        "role": "assistant", "content": first.content, "reasoning_content": "先按原文判断"}
    assert second_messages[-1] == {"role": "user", "content": AGENT_LOOKUP_FIRST}
    assert requests[1].kwargs["tools"] == [LOOKUP_TOOL]
    assert result["payload"] == {"institution": "浙江大学医学院附属第一医院"}
    agent = result["context_trace"]["agent"]
    assert agent["lookup_first"] is True
    assert agent["tools"] == {"lookup": 1}
    assert result["call_trace"][0]["outcome"] == "answered_without_lookup"


@pytest.mark.asyncio
async def test_second_answer_without_lookup_is_accepted(monkeypatch):
    first = _draft({"institution": None}, {"/institution": _no_support()})
    second = _draft({"institution": "浙江大学医学院附属第一医院"},
                    {"/institution": _proof("p1-b1", "浙大一院")})
    result, _ = await _run_task(
        monkeypatch, _agentic_spec(_catalog_schema(), _hospitals()), _source(), [first, second])

    requests = extract_service.invoke_llm.await_args_list
    assert len(requests) == 2
    assert requests[1].args[0][-1] == {"role": "user", "content": AGENT_LOOKUP_FIRST}
    assert result["payload"] == {"institution": "浙江大学医学院附属第一医院"}
    agent = result["context_trace"]["agent"]
    assert agent["lookup_first"] is True
    assert agent["tools"] == {}
    assert result["call_trace"][0]["outcome"] == "answered_without_lookup"


@pytest.mark.asyncio
async def test_lookup_before_answer_does_not_bounce(monkeypatch):
    responses = [
        _tool_result("call-lookup", "lookup", '{"queries": ["浙大一院"]}'),
        _draft({"institution": "浙江大学医学院附属第一医院"},
               {"/institution": _proof("p1-b1", "浙大一院")}),
    ]
    result, _ = await _run_task(
        monkeypatch, _agentic_spec(_catalog_schema(), _hospitals()), _source(), responses)

    requests = extract_service.invoke_llm.await_args_list
    assert len(requests) == 2
    messages = requests[1].args[0]
    assert all(AGENT_LOOKUP_FIRST not in (message.get("content") or "") for message in messages)
    assert messages[-1]["role"] == "tool"
    assert result["payload"] == {"institution": "浙江大学医学院附属第一医院"}
    agent = result["context_trace"]["agent"]
    assert agent["lookup_first"] is False
    assert agent["tools"] == {"lookup": 1}


@pytest.mark.asyncio
async def test_catalog_without_catalog_fields_is_not_bounced(monkeypatch):
    schema = {"type": "object", "properties": {"owner": {"type": "string"}},
              "required": ["owner"], "additionalProperties": False}
    draft = _draft({"owner": "Alice"}, {"/owner": _proof("p1-b1", "owner Alice")})
    result, _ = await _run_task(
        monkeypatch, _agentic_spec(schema, _hospitals()), _source("owner Alice"), [draft])

    assert extract_service.invoke_llm.await_count == 1
    assert result["payload"] == {"owner": "Alice"}
    assert "lookup_first" not in result["context_trace"]["agent"]


@pytest.mark.asyncio
async def test_turn_limit_answer_without_lookup_is_not_bounced(monkeypatch):
    turns = extract_service.AGENT_MAX_TOOL_TURNS
    responses = [
        *_grep_rounds(turns),
        _draft({"institution": "浙江大学医学院附属第一医院"},
               {"/institution": _proof("p1-b1", "owner Alice")}),
    ]
    result, _ = await _run_small_task(
        monkeypatch, _catalog_schema(), _two_page_source(), responses, catalog=_hospitals())

    requests = extract_service.invoke_llm.await_args_list
    assert len(requests) == turns + 1
    messages = requests[turns].args[0]
    assert messages[-1] == {"role": "user", "content": AGENT_ANSWER_NOW}
    assert all(AGENT_LOOKUP_FIRST not in (message.get("content") or "") for message in messages)
    agent = result["context_trace"]["agent"]
    assert agent["status"] == "turn_limit"
    assert agent["lookup_first"] is False
    assert "lookup" not in agent["tools"]


# ------------------------------------------------- 目录校验与出处


@pytest.mark.asyncio
async def test_catalog_value_passes_with_catalog_backed_evidence(monkeypatch):
    draft = _draft({"institution": "浙江大学医学院附属第一医院"},
                   {"/institution": _proof("p1-b1", "浙大一院")})
    result, _ = await _run_task(
        monkeypatch, _agentic_spec(_catalog_schema(), _hospitals()), _source(),
        [_tool_result("call-lookup", "lookup", '{"queries": ["浙大一院"]}'), draft])

    assert result["payload"] == {"institution": "浙江大学医学院附属第一医院"}
    proof = result["evidence"]["/institution"]
    assert proof["state"] == "supported"
    assert proof["reason"] == "catalog:name"
    assert proof["supports"] == []
    catalog_trace = result["context_trace"]["catalog"]
    assert catalog_trace["records"] == len(_hospitals())
    assert catalog_trace["key_cleared"] == []


@pytest.mark.asyncio
async def test_catalog_value_not_in_the_column_is_cleared(monkeypatch):
    draft = _draft({"institution": "华西医院（不是目录里的写法）"},
                   {"/institution": _proof("p1-b1", "华西医院")})
    result, _ = await _run_task(
        monkeypatch, _agentic_spec(_catalog_schema(), _hospitals()), _source(),
        [_tool_result("call-lookup", "lookup", '{"queries": ["华西医院"]}'), draft])

    assert result["payload"]["institution"] is None
    assert result["evidence"]["/institution"]["state"] == "no_support"
    assert result["context_trace"]["catalog"]["key_cleared"] == ["/institution"]
    assert result["routing"]["context"]["catalog"]["key_cleared"] == ["/institution"]


@pytest.mark.asyncio
async def test_request_without_catalog_clears_every_catalog_key_field(monkeypatch):
    draft = _draft({"institution": "浙江大学医学院附属第一医院"},
                   {"/institution": _proof("p1-b1", "浙大一院")})
    result, _ = await _run_task(monkeypatch, _agentic_spec(_catalog_schema()), _source(), [draft])

    assert result["payload"]["institution"] is None
    assert result["context_trace"]["catalog"] == {
        "records": 0, "lookup_calls": 0, "key_cleared": ["/institution"]}


@pytest.mark.asyncio
async def test_catalog_value_in_a_member_keeps_the_member_source_blocks(monkeypatch):
    schema = {"type": "object", "required": ["centers"], "additionalProperties": False,
              "properties": {"centers": {"type": "array", "items": {
                  "type": "object", "required": ["inst_no"], "additionalProperties": False,
                  "properties": {"inst_no": {"type": "string", "x-neoflow-catalog-key": "inst_no"}}}}}}
    draft = _draft({"centers": [{"__from__": ["p1-b1"], "inst_no": "A01"}]}, {})
    result, _ = await _run_task(
        monkeypatch, _agentic_spec(schema, _hospitals()), _source(),
        [_tool_result("call-lookup", "lookup", '{"queries": ["浙大一院"]}'), draft])

    assert result["payload"] == {"centers": [{"inst_no": "A01"}]}
    proof = result["evidence"]["/centers/0/inst_no"]
    assert proof["state"] == "supported"
    assert proof["reason"] == "catalog:inst_no"
    assert [ref["block_id"] for ref in proof["supports"]] == ["p1-b1"]
    assert all(ref.get("page_no") == 1 for ref in proof["supports"])


# ------------------------------------- 不带 catalog 时提示词与工具逐字节不变


@pytest.mark.asyncio
async def test_no_catalog_whole_source_prompt_and_request_are_unchanged(monkeypatch):
    _full_window(monkeypatch)
    _agent_on(monkeypatch)
    _patch_env(monkeypatch, parse_row=_parse_row(_owner_source()), llm_responses=[
        _draft({"owner": "Alice"}, {"/owner": _proof("p1-b1", "owner Alice")})])
    await extract_service.handle_extract_job(_agent_job(_owner_schema("string")))
    payload, _engine = _committed_ok()

    assert payload == {"owner": "Alice"}
    call = extract_service.invoke_llm.await_args_list[0]
    # 与改动前同输入的实际请求逐字节一致（改动前基线里录下的指纹）。
    assert fingerprint(call.args[0]) == (
        "f10f2f8d5cb548a7b1579e65c1496cdca79182fd392f78bd06745bda6fd19bbb")
    assert "tools" not in call.kwargs
    assert call.kwargs["json_mode"] is True


@pytest.mark.asyncio
async def test_no_catalog_selected_pages_prompt_and_tools_are_unchanged(monkeypatch):
    _small_window(monkeypatch)
    _agent_on(monkeypatch)
    responses = [
        _tool_result("call-grep", "grep", '{"pattern": "Beta"}'),
        _draft(
            {"owner": "Alice", "later": "The value is Beta"},
            {"/owner": _proof("p1-b1", "Alice"), "/later": _proof("p2-b1", "The value is Beta")},
        ),
    ]
    _patch_env(monkeypatch, parse_row=_parse_row(_two_page_source()), llm_responses=responses)
    schema = {"type": "object", "properties": {
        "owner": {"type": "string"}, "later": {"type": "string", "x-neoflow-verbatim": True},
    }, "required": ["owner", "later"], "additionalProperties": False}
    await extract_service.handle_extract_job(_agent_job(schema))
    _committed_ok()

    # 改动前基线里录下的指纹：第一遍与带工具的作答请求都逐字节一致，tools 就是 TOOLS。
    # 逐字字段改成块范围（later 带 x-neoflow-verbatim）后重录；tools 和调用次序不变。
    assert fingerprint(extract_service.invoke_llm.await_args_list[0].args[0]) == (
        "7c1e034a7d66d4a75609320de2fad94da093555e274280754355e5e52f8dbae3")
    assert fingerprint(extract_service.invoke_llm.await_args_list[1].args[0]) == (
        "ef3b2c339268673b03fd49eebf95f847abd7bceb5732af621d71ce00faa0f32c")
    for call in extract_service.invoke_llm.await_args_list:
        assert call.kwargs["tools"] == TOOLS


# ------------------------------------------------- 目录派生字段（ADR-0043 5a）


def _center_schema():
    return {
        "type": "object", "required": ["centers"], "additionalProperties": False,
        "properties": {"centers": {"type": "array", "items": {
            "type": "object", "required": ["inst_no", "match_status"], "additionalProperties": False,
            "properties": {
                "inst_no": {"type": "string", "x-neoflow-catalog-key": "inst_no"},
                "match_status": {
                    "type": "string", "enum": ["确定匹配", "模糊匹配", "未匹配"],
                    "x-neoflow-catalog-derived": True,
                },
            },
        }}},
    }


def _no_support():
    return {"state": "no_support", "reason": None, "supports": [], "context": []}


def test_catalog_derived_paths_and_leaves_expand_arrays_and_skip_missing_slots():
    schema = _center_schema()
    assert catalog_derived_paths(schema) == ["/centers/*/match_status"]
    data = {"centers": [{"match_status": "确定匹配"}, {}, {"match_status": None}]}
    assert list(catalog_derived_leaves(schema, data)) == [
        ("/centers/0/match_status", "确定匹配"),
        ("/centers/2/match_status", None),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("evidence", [
    {"/centers/0/match_status": _no_support()},
    {},
], ids=["marked_no_support", "without_evidence"])
async def test_catalog_derived_member_field_is_backed_by_the_catalog(monkeypatch, evidence):
    draft = _draft(
        {"centers": [{"__from__": ["p1-b1"], "inst_no": "A01", "match_status": "确定匹配"}]},
        evidence,
    )
    result, _ = await _run_task(
        monkeypatch, _agentic_spec(_center_schema(), _hospitals()), _source(),
        [_tool_result("call-lookup", "lookup", '{"queries": ["浙大一院"]}'), draft])

    assert result["payload"] == {"centers": [{"inst_no": "A01", "match_status": "确定匹配"}]}
    proof = result["evidence"]["/centers/0/match_status"]
    assert proof["state"] == "supported"
    assert proof["reason"] == "catalog"
    assert proof["context"] == []
    if evidence:
        assert proof["supports"] == []
    else:
        # 没有单独出处时，成员 __from__ 给出的来源块沿用为派生字段的 supports。
        assert [ref["block_id"] for ref in proof["supports"]] == ["p1-b1"]
        assert all(ref.get("page_no") == 1 for ref in proof["supports"])
    assert result["context_trace"]["catalog"]["key_cleared"] == []


@pytest.mark.asyncio
async def test_without_catalog_catalog_derived_member_field_drops_the_member_as_before(monkeypatch):
    draft = _draft(
        {"centers": [{"__from__": ["p1-b1"], "inst_no": "A01", "match_status": "确定匹配"}]},
        {"/centers/0/match_status": _no_support()},
    )
    result, _ = await _run_task(monkeypatch, _agentic_spec(_center_schema()), _source(), [draft])

    assert result["payload"]["centers"] == []
    assert "/centers/0/match_status" not in result["evidence"]


def test_null_catalog_derived_field_keeps_its_evidence_untouched():
    schema = {"type": "object", "properties": {
        "region": {"type": ["string", "null"], "x-neoflow-catalog-derived": True},
    }, "additionalProperties": False}
    spec = _agentic_spec(schema, _hospitals())
    payload = {"region": None}
    evidence = {"/region": _no_support()}
    cleared = extract_service._apply_catalog_check(spec, payload, evidence, _hospitals())

    assert cleared == set()
    assert payload == {"region": None}
    assert evidence == {"/region": _no_support()}


def test_catalog_rules_without_derived_fields_are_unchanged():
    assert extract_service._catalog_rules(_catalog_schema()) == (
        "本次附带调用方的目录（catalog），可以用 lookup 工具按名称查。目录不是原文："
        "除下面指定的字段外，其余字段的值和出处仍只能来自原文。\n"
        "下列字段只能填 lookup 返回记录里对应列的值（数组下标用 * 表示）：\n"
        "- /institution：目录列「name」\n"
        "目录里有没有、能不能锁定，要用 lookup 查过才能下结论；没查过的名称不能当作查不到。"
        "查过仍查不到或锁定不了时，按字段说明处理（原文和目录都没有依据时填 null）。"
    )


@pytest.mark.asyncio
async def test_derived_only_schema_with_catalog_lists_derived_fields_in_prompt(monkeypatch):
    schema = {"type": "object", "required": ["match_status"], "additionalProperties": False,
              "properties": {"match_status": {
                  "type": "string", "enum": ["确定匹配", "模糊匹配", "未匹配"],
                  "x-neoflow-catalog-derived": True}}}
    draft = _draft({"match_status": "未匹配"}, {"/match_status": _no_support()})
    result, _ = await _run_task(
        monkeypatch, _agentic_spec(schema, _hospitals()), _source(),
        [_tool_result("call-lookup", "lookup", '{"queries": ["浙大一院"]}'), draft])

    call = extract_service.invoke_llm.await_args_list[0]
    prompt = call.args[0][1]["content"]
    assert "- /match_status" in prompt
    assert "不需要原文出处" in prompt
    assert call.kwargs["tools"] == [LOOKUP_TOOL]
    assert result["payload"] == {"match_status": "未匹配"}
    proof = result["evidence"]["/match_status"]
    assert proof["state"] == "supported"
    assert proof["reason"] == "catalog"


# ------------------------------------- 收尾和修复带上 lookup 查到的目录记录


@pytest.mark.asyncio
async def test_catalog_records_are_carried_into_final_request_after_turn_limit(monkeypatch):
    turns = extract_service.AGENT_MAX_TOOL_TURNS
    hospitals = _hospitals()
    responses = [
        *(_tool_result(f"call-lookup-{index}", "lookup",
                       json.dumps({"queries": [record["name"]], "top": 1}))
          for index, record in enumerate(hospitals[:turns])),
        # 对话内作答请求里模型仍调用工具：不执行，改发收尾请求。
        _tool_result("call-rejected", "lookup", '{"queries": ["上海"]}'),
        _draft({"institution": hospitals[0]["name"]},
               {"/institution": _proof("p1-b1", "浙大一院")}),
    ]
    result, _ = await _run_task(
        monkeypatch, _agentic_spec(_catalog_schema(), hospitals), _source(), responses)

    final_messages = extract_service.invoke_llm.await_args_list[turns + 1].args[0]
    last = final_messages[-1]
    assert last["role"] == "user"
    record_lines = [json.dumps(record, ensure_ascii=False, separators=(",", ":"))
                    for record in hospitals[:turns]]
    assert last["content"] == (
        AGENT_CATALOG_SEEN + "\n" + "\n".join(record_lines) + "\n\n" + AGENT_ANSWER_NOW)
    agent = result["context_trace"]["agent"]
    assert agent["status"] == "turn_limit"
    assert agent["final"] == "catalog_only"
    assert agent["fallback"] == "tool_calls"


@pytest.mark.asyncio
async def test_final_request_carries_read_blocks_then_catalog_records(monkeypatch):
    turns = extract_service.AGENT_MAX_TOOL_TURNS
    hospitals = _hospitals()
    responses = [
        _tool_result("call-read", "read", '{"blocks": ["p2-b1"]}'),
        _tool_result("call-lookup", "lookup", '{"queries": ["浙大一院"]}'),
        *_grep_rounds(turns - 2),
        _tool_result("call-rejected", "grep", '{"pattern": "zzz-rejected"}'),
        _draft({"institution": hospitals[0]["name"]},
               {"/institution": _proof("p1-b1", "浙大一院")}),
    ]
    result, _ = await _run_small_task(
        monkeypatch, _catalog_schema(), _two_page_source(), responses, catalog=hospitals)

    final_messages = extract_service.invoke_llm.await_args_list[turns + 1].args[0]
    last = final_messages[-1]
    assert last["role"] == "user"
    content = last["content"]
    assert content.index(AGENT_READ_SOURCE) < content.index(AGENT_CATALOG_SEEN)
    assert content.endswith("\n\n" + AGENT_ANSWER_NOW)
    source_segment, rest = content.split("\n\n" + AGENT_CATALOG_SEEN + "\n", 1)
    assert source_segment.startswith(AGENT_READ_SOURCE + "\n")
    assert "The value is Beta" in source_segment
    record_line = json.dumps(hospitals[0], ensure_ascii=False, separators=(",", ":"))
    assert record_line in rest.removesuffix("\n\n" + AGENT_ANSWER_NOW).splitlines()
    agent = result["context_trace"]["agent"]
    assert agent["status"] == "turn_limit"
    assert agent["final"] == "with_read"


@pytest.mark.asyncio
async def test_restart_repair_carries_catalog_records(monkeypatch):
    hospitals = _hospitals()
    responses = [
        _tool_result("call-read", "read", '{"blocks": ["p2-b1"]}'),
        _tool_result("call-lookup", "lookup", '{"queries": ["浙大一院"]}'),
        _llm_result("not json"),
        # 带工具的修复请求里模型仍调用工具：不执行，改发从首轮重来的修复。
        _tool_result("call-repair", "grep", '{"pattern": "zzz-repair"}'),
        _draft({"institution": hospitals[0]["name"]},
               {"/institution": _proof("p1-b1", "浙大一院")}),
    ]
    result, _ = await _run_small_task(
        monkeypatch, _catalog_schema(), _two_page_source(), responses, catalog=hospitals)

    restart_messages = extract_service.invoke_llm.await_args_list[4].args[0]
    contents = [message.get("content") or "" for message in restart_messages]
    record_line = json.dumps(hospitals[0], ensure_ascii=False, separators=(",", ":"))
    assert any(AGENT_CATALOG_SEEN in content and record_line in content for content in contents)
    assert any(AGENT_READ_SOURCE in content and "The value is Beta" in content
               for content in contents)
    agent = result["context_trace"]["agent"]
    assert agent["repair"] == "with_read"
    assert agent["repair_fallback"] == "tool_calls"


@pytest.mark.asyncio
async def test_context_full_lookup_records_are_not_carried_to_final_request(monkeypatch):
    hospitals = _hospitals()
    unseen = hospitals[1]["name"]
    real_fits = extract_service.fits_context

    def fits(text, *, context_window, max_output_tokens, margin_ratio=0.1):
        # 这一轮 lookup 的结果放不下：没交给模型。
        if unseen in text:
            return False
        return real_fits(text, context_window=context_window,
                         max_output_tokens=max_output_tokens, margin_ratio=margin_ratio)

    monkeypatch.setattr(extract_service, "fits_context", fits)
    responses = [
        _tool_result("call-lookup", "lookup", '{"queries": ["华西医阮"], "top": 1}'),
        _tool_result("call-rejected", "lookup", '{"queries": ["协和"]}'),
        _draft({"institution": hospitals[0]["name"]},
               {"/institution": _proof("p1-b1", "浙大一院")}),
    ]
    result, _ = await _run_task(
        monkeypatch, _agentic_spec(_catalog_schema(), hospitals), _source(), responses)

    final_messages = extract_service.invoke_llm.await_args_list[2].args[0]
    contents = [message.get("content") or "" for message in final_messages]
    assert all(unseen not in content for content in contents)
    assert all(AGENT_CATALOG_SEEN not in content for content in contents)
    assert final_messages[-1] == {"role": "user", "content": AGENT_ANSWER_NOW}
    agent = result["context_trace"]["agent"]
    assert agent["status"] == "context_full"
    assert agent["final"] == "nothing_read"
    assert agent["fallback"] == "tool_calls"


def test_looked_up_dedupes_in_first_seen_order_and_renders_compact_lines():
    hospitals = _hospitals()
    assert CatalogIndex(hospitals).lookup_with_indices(["浙大一院"], top=1)[1] == [0]
    workspace = _workspace(hospitals, sent_all=True)
    assert workspace.render_looked_up() == ""
    workspace.call("lookup", json.dumps(
        {"queries": ["四川大学华西医院", "北京协和医院"], "top": 1}))
    workspace.call("lookup", json.dumps(
        {"queries": ["北京协和医院", "浙江大学医学院附属第一医院", "四川大学华西医院"], "top": 1}))
    assert workspace.looked_up == [1, 3, 0]
    expected = [hospitals[1], hospitals[3], hospitals[0]]
    assert workspace.render_looked_up() == "\n".join(
        json.dumps(record, ensure_ascii=False, separators=(",", ":")) for record in expected)
    assert _workspace(None, sent_all=True).render_looked_up() == ""


@pytest.mark.asyncio
async def test_no_catalog_turn_limit_final_request_messages_are_unchanged(monkeypatch):
    _small_window(monkeypatch)
    _agent_on(monkeypatch)
    turns = extract_service.AGENT_MAX_TOOL_TURNS
    responses = [
        _tool_result("call-read", "read", '{"blocks": ["p2-b1"]}'),
        *_grep_rounds(turns - 1),
        _tool_result("call-rejected", "grep", '{"pattern": "zzz-rejected"}'),
        _draft(
            {"owner": "Alice", "later": "The value is Beta"},
            {"/owner": _proof("p1-b1", "Alice"), "/later": _proof("p2-b1", "The value is Beta")},
        ),
    ]
    _patch_env(monkeypatch, parse_row=_parse_row(_two_page_source()), llm_responses=responses)
    schema = {"type": "object", "properties": {
        "owner": {"type": "string"}, "later": {"type": "string", "x-neoflow-verbatim": True},
    }, "required": ["owner", "later"], "additionalProperties": False}
    await extract_service.handle_extract_job(_agent_job(schema))
    payload, engine = _committed_ok()

    assert payload == {"owner": "Alice", "later": "The value is Beta"}
    final_messages = extract_service.invoke_llm.await_args_list[turns + 1].args[0]
    # 改动前基线里录下的指纹：turn_limit 后的收尾请求逐字节一致。
    # 逐字字段改成块范围（later 带 x-neoflow-verbatim）后重录。
    assert fingerprint(final_messages) == (
        "267c932fd33a6ecb720048ea8b0d3f6ecebe13f9b2643532b3d7dde355c7e9d5")
    assert not any(AGENT_CATALOG_SEEN in (message.get("content") or "")
                   for message in final_messages)
    agent = engine["routing"]["context"]["agent"]
    assert agent["status"] == "turn_limit"
    assert agent["final"] == "with_read"
    assert agent["fallback"] == "tool_calls"
