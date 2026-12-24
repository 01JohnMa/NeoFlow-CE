import hashlib
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from services import extract_service


@pytest.mark.asyncio
@pytest.mark.parametrize("window,expected_pages", [(26000, [1, 2]), (70000, [1, 2, 3])])
async def test_execution_context_fills_pages_up_to_the_window(monkeypatch, window, expected_pages):
    from services import context_queries

    monkeypatch.setattr(extract_service.settings, "EXTRACT_THINKING", "disabled")
    monkeypatch.setattr(extract_service.settings, "LLM_MAX_OUTPUT_TOKENS", 8000)
    monkeypatch.setattr(extract_service.settings, "LLM_CONTEXT_WINDOW_TOKENS", window)
    planner = AsyncMock(return_value=({"criteria": ["criteria"]}, {"input_tokens": 0, "output_tokens": 0}))
    monkeypatch.setattr(context_queries, "plan_context_queries", planner)
    pages = [
        {"page_no": 1, "blocks": [
            {"id": "p1-b1", "type": "paragraph_title", "text": "Cover", "reading_order": 1},
        ]},
        {"page_no": 2, "blocks": [
            {"id": "p2-b1", "type": "paragraph_title", "text": "Criteria", "reading_order": 1},
            {"id": "p2-b2", "type": "text", "text": "1) " + "Eligibility text " * 3200,
             "reading_order": 2},
        ]},
        {"page_no": 3, "blocks": [
            {"id": "p3-b1", "type": "text",
             "text": "2) Mandatory final condition. " + "Continuation " * 1600, "reading_order": 1},
        ]},
    ]
    spec = {"target": "per_doc", "data_schema": {
        "type": "object", "properties": {"criteria": {"type": "string"}},
    }}

    units, selected, trace = await extract_service.select_task_context_for_execution(
        spec, {"pages": pages}, request_gate=AsyncMock(),
        deadline=datetime.now(timezone.utc) + timedelta(seconds=60), calls=[],
    )

    if expected_pages == [1, 2]:
        planner.assert_awaited_once()
    else:
        planner.assert_not_awaited()
    assert trace["selected_pages"] == expected_pages
    assert [page["page_no"] for page in selected["pages"]] == expected_pages
    source = extract_service.render_document_source(selected["pages"])
    assert units[0]["source"] == source
    assert trace["selected_text_sha256"] == hashlib.sha256(source.encode()).hexdigest()
    assert trace["actual_source_sha256"] == extract_service.fingerprint([source])
    if expected_pages == [1, 2]:
        assert trace["unresolved"] == {"criteria": "open_boundary"}
        assert "Eligibility text" in source
        assert "Mandatory final condition" not in source
    else:
        assert "Eligibility text" in source
        assert "Mandatory final condition" in source
    messages = extract_service.build_extract_messages(
        schema=spec["data_schema"], target="per_doc", source_text=source, unit_label=units[0]["label"],
    )
    extract_service._ensure_unit_fits(messages, units[0]["id"])
