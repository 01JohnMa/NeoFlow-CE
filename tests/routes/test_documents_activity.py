"""文档列表活动信号（解析 / 最近抽取）聚合测试。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from api.routes.documents.query import _attach_document_activity

DOC_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
DOC_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"

PARSE_ROWS = [
    {"document_id": DOC_A, "engine": {"model_version": "vlm"}, "created_at": "2026-10-08T10:00:00+08:00"},
    {"document_id": DOC_A, "engine": {"model_version": "pipeline"}, "created_at": "2026-10-07T09:00:00+08:00"},
]
EXTRACT_ROWS = [
    {
        "document_id": DOC_A,
        "created_at": "2026-10-08T11:00:00+08:00",
        "configuration_revisions": {"configurations": {"code": "invoice", "name": "发票"}},
    },
    {
        "document_id": DOC_A,
        "created_at": "2026-10-07T12:00:00+08:00",
        "configuration_revisions": {"configurations": {"code": "old", "name": "旧配置"}},
    },
]


def _response(data):
    return SimpleNamespace(data=data)


@pytest.mark.asyncio
async def test_attaches_latest_parse_and_extract_per_document():
    items = [{"id": DOC_A}, {"id": DOC_B}]

    with patch(
        "api.routes.documents.query._run_supabase",
        new_callable=AsyncMock,
        side_effect=[_response(PARSE_ROWS), _response(EXTRACT_ROWS)],
    ):
        await _attach_document_activity(items)

    assert items[0]["activity"] == {
        "parsed": True,
        "parse_mode": "vlm",
        "parsed_at": "2026-10-08T10:00:00+08:00",
        "last_extract_at": "2026-10-08T11:00:00+08:00",
        "last_extract_code": "invoice",
        "last_extract_name": "发票",
    }
    assert items[1]["activity"] == {
        "parsed": False,
        "parse_mode": None,
        "parsed_at": None,
        "last_extract_at": None,
        "last_extract_code": None,
        "last_extract_name": None,
    }


@pytest.mark.asyncio
async def test_parse_query_failure_degrades_to_unparsed_keeping_extract_activity():
    items = [{"id": DOC_A}]

    with patch(
        "api.routes.documents.query._run_supabase",
        new_callable=AsyncMock,
        side_effect=[RuntimeError("parse query failed"), _response(EXTRACT_ROWS)],
    ):
        await _attach_document_activity(items)

    assert items[0]["activity"]["parsed"] is False
    assert items[0]["activity"]["parse_mode"] is None
    assert items[0]["activity"]["last_extract_at"] == "2026-10-08T11:00:00+08:00"


@pytest.mark.asyncio
async def test_extract_query_failure_degrades_to_no_extract_keeping_parse_activity():
    items = [{"id": DOC_A}]

    with patch(
        "api.routes.documents.query._run_supabase",
        new_callable=AsyncMock,
        side_effect=[_response(PARSE_ROWS), RuntimeError("extract query failed")],
    ):
        await _attach_document_activity(items)

    assert items[0]["activity"]["parsed"] is True
    assert items[0]["activity"]["parse_mode"] == "vlm"
    assert items[0]["activity"]["last_extract_at"] is None
    assert items[0]["activity"]["last_extract_code"] is None


@pytest.mark.asyncio
async def test_extract_without_revision_takes_name_from_job_configuration():
    """用模板但改过字段的抽取不绑修订，名称从任务的 configuration_id 来。"""
    items = [{"id": DOC_A}, {"id": DOC_B}]
    rows = [
        {"document_id": DOC_A, "created_at": "2026-10-08T11:00:00+08:00", "configuration_revisions": None,
         "processing_jobs": {"configuration_id": "cfg-1"}},
        {"document_id": DOC_B, "created_at": "2026-10-08T11:00:00+08:00", "configuration_revisions": None,
         "processing_jobs": {"configuration_id": None}},
    ]
    with patch(
        "api.routes.documents.query._run_supabase",
        new_callable=AsyncMock,
        side_effect=[_response([]), _response(rows), _response([{"id": "cfg-1", "code": "trial", "name": "方案"}])],
    ):
        await _attach_document_activity(items)

    assert items[0]["activity"]["last_extract_name"] == "方案"
    assert items[1]["activity"]["last_extract_name"] is None
    assert items[1]["activity"]["last_extract_at"] is not None
