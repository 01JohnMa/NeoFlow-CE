"""逐字字段核对：提名的字段要在真实结果里每次都照抄原文、且够长，才建议标记。"""

import pytest

from services import verbatim_evidence as evidence
from services.verbatim_range import RangeBlock, RangeSource

SENTENCES = [f"{number}. 受试者须满足第{number}项要求，并由研究者在筛选期内完成评估和记录。" for number in range(1, 13)]
CRITERIA = "\n".join(SENTENCES)
SUMMARY = "受试者须满足十二项要求，由研究者评估。" * 15
NOW = {"type": "string", "description": "入选标准；逐条保留"}


def _source(*bodies):
    return RangeSource([RangeBlock(id=f"p1-b{n}", page_no=1, body=body) for n, body in enumerate(bodies, 1)])


def test_a_copy_across_blocks_is_recognised_despite_spacing_and_one_wrong_character():
    source = _source("5.1 入选标准", *SENTENCES, "5.2 排除标准")
    assert source.has_copy(CRITERIA)
    assert source.has_copy(CRITERIA.replace("，", ", ").replace("第7项", "第七项"))


def test_skipped_items_and_summaries_are_not_copies():
    source = _source("5.1 入选标准", *SENTENCES, "5.2 排除标准")
    assert not source.has_copy("\n".join(SENTENCES[:4] + SENTENCES[8:]))
    assert not source.has_copy(SUMMARY)
    assert not source.has_copy("  ")


COPY, OTHER = (400, True), (400, False)


@pytest.mark.parametrize("uses, expected", [
    ({"a": [COPY] * 2, "b": [COPY] * 2, "c": [COPY] * 2}, "confirmed"),
    ({"a": [COPY] * 3, "b": [COPY] * 3}, "insufficient"),  # 同一份文件跑再多次也只算一份
    ({"a": [COPY], "b": [COPY], "c": [COPY]}, "insufficient"),  # 每份只跑一次，容易碰巧全过
    ({"a": [COPY] * 3, "b": [COPY] * 3, "c": [COPY, COPY, OTHER]}, "rejected"),  # 有一次是归纳的
    ({"a": [OTHER]}, "rejected"),  # 已经见到不照抄的，不必等文档凑够
    ({"a": [(30, True)] * 2, "b": [(30, True)] * 2, "c": [(30, True)] * 2}, "rejected"),  # 太短
    ({}, "insufficient"),
])
def test_only_long_values_copied_every_time_are_confirmed(uses, expected):
    assert evidence.judge(uses)[0] == expected


def test_runs_with_another_description_or_already_marked_do_not_count():
    schema = lambda **node: {"properties": {"criteria": {**NOW, **node}}}  # noqa: E731
    assert evidence._comparable_keys({"criteria": NOW}, schema(), {}) == {"criteria": "criteria"}
    assert evidence._comparable_keys({"criteria": NOW}, schema(description="概括入选标准"), {}) == {}
    assert evidence._comparable_keys({"criteria": NOW}, schema(**{"x-neoflow-verbatim": True}), {}) == {}


def test_a_callers_own_field_name_is_mapped_back_to_the_template_field():
    schema = {"properties": {"ruxuan": dict(NOW), "extra": dict(NOW)}}
    matched = {"/properties/ruxuan": {"standard_key": "criteria"}, "/properties/extra": {"standard_key": None}}
    assert evidence._comparable_keys({"criteria": NOW}, schema, matched) == {"criteria": "ruxuan"}


def test_repeated_uploads_of_one_file_share_the_quota():
    jobs = [{"job_id": n, "document_ids": [f"d{n}"]} for n in range(5)] + [{"job_id": 9, "document_ids": ["other"]}]
    chosen = evidence._choose(jobs, {f"d{n}": "same-hash" for n in range(5)})
    assert [job["job_id"] for job in chosen] == [0, 1, 2, 9]
    assert {job["content"] for job in chosen} == {"same-hash", "other"}


def _parse_row(tenant_id="t"):
    blocks = [{"id": f"p1-b{n}", "type": "text", "text": body, "reading_order": n}
              for n, body in enumerate(["5.1 入选标准", *SENTENCES], 1)]
    return {"sample_key": "parse", "tenant_id": tenant_id, "data": {"pages": [{"page_no": 1, "blocks": blocks}]}}


@pytest.fixture
def history(monkeypatch):
    """三份文档各跑两次；criteria 每次照抄，summary 每次归纳。"""
    schema = {"properties": {"criteria": dict(NOW), "summary": dict(NOW)}}
    state = {"parse": _parse_row(), "loaded": []}

    async def revisions(_):
        return [{"id": "r1", "definition": {"data_schema": schema}}]

    async def jobs(tenant_id, configuration_id, revision_ids):
        assert (tenant_id, configuration_id, revision_ids) == ("t", "c", ["r1"])
        return [{"job_id": f"j{doc}{run}", "document_ids": [f"d{doc}"], "configuration_revision_id": "r1",
                 "parse_result_id": f"p{doc}", "data_schema": None, "matched": None}
                for doc in range(3) for run in range(2)]

    async def contents(tenant_id, document_ids):
        return {}

    async def data(tenant_id, job_ids):
        return {job_id: {"criteria": CRITERIA, "summary": SUMMARY} for job_id in job_ids}

    async def get_result(result_id):
        state["loaded"].append(result_id)
        return state["parse"]

    monkeypatch.setattr(evidence.configuration_service, "list_revisions", revisions)
    monkeypatch.setattr(evidence, "_completed_jobs", jobs)
    monkeypatch.setattr(evidence, "_contents", contents)
    monkeypatch.setattr(evidence, "_result_data", data)
    monkeypatch.setattr(evidence.result_service, "get_result", get_result)
    return state


def _result(*nominated):
    return {"model": "ok", "model_error": None, "fields": [
        {"key": key, "propose": key in nominated, "by": "both", "reason": "提名原因"}
        for key in ("criteria", "summary", "code")
    ]}


DEFINITION = {"data_schema": {"properties": {"criteria": NOW, "summary": NOW, "code": NOW}}}


@pytest.mark.asyncio
async def test_a_nomination_the_results_do_not_bear_out_is_withdrawn(history):
    result = await evidence.check_proposals(_result("criteria", "summary"), DEFINITION, {"id": "c", "tenant_id": "t"})
    rows = {row["key"]: row for row in result["fields"]}
    assert (rows["criteria"]["propose"], rows["criteria"]["check"]) == (True, "confirmed")
    assert (rows["summary"]["propose"], rows["summary"]["check"]) == (False, "rejected")
    assert rows["code"] == {"key": "code", "propose": False, "by": "both", "reason": "提名原因"}
    assert history["loaded"] == ["p0", "p1", "p2"]  # 同一份解析只读一次


@pytest.mark.asyncio
async def test_a_parse_result_of_another_tenant_is_not_read(history):
    history["parse"] = _parse_row(tenant_id="someone-else")
    result = await evidence.check_proposals(_result("criteria"), DEFINITION, {"id": "c", "tenant_id": "t"})
    assert result["fields"][0]["check"] == "insufficient"


@pytest.mark.asyncio
async def test_nothing_is_read_when_nothing_was_nominated(history):
    result = _result()
    assert await evidence.check_proposals(result, DEFINITION, {"id": "c", "tenant_id": "t"}) is result
    assert history["loaded"] == []
