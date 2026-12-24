"""向导的两步模型调用统一走 services.llm_invoke.invoke_llm（只打桩该入口）。"""

import pytest

from sdk.agents.doc_analyzer_agent import analyze_document
from sdk.agents.prompt_agent import generate_prompt
from sdk.models import ConfirmTemplateRequest
from services.llm_invoke import LLMResult


def _model_result(content: str) -> LLMResult:
    return LLMResult(
        content=content,
        finish_reason="stop",
        model="test-model",
        input_tokens=10,
        output_tokens=5,
        request_id="req-test",
    )


@pytest.mark.asyncio
async def test_analyze_document_returns_invoke_llm_content(monkeypatch):
    calls = []

    async def fake_invoke_llm(messages, **kwargs):
        calls.append((messages, kwargs))
        return _model_result(
            '{"detected_fields": [{"field_key": "sample_name", "field_label": "样品名称", "field_type": "text"}]}'
        )

    monkeypatch.setattr("sdk.structured_output.invoke_llm", fake_invoke_llm)

    analysis = await analyze_document(
        parse_text="# 解析结果\n样品名称：小型断路器",
        file_name="report.pdf",
        instruction="关注样品名称",
    )

    assert [field.field_key for field in analysis.detected_fields] == ["sample_name"]
    messages, kwargs = calls[0]
    assert kwargs["json_mode"] is True
    assert "样品名称：小型断路器" in messages[1]["content"]


@pytest.mark.asyncio
async def test_generate_prompt_returns_invoke_llm_content(monkeypatch):
    calls = []

    async def fake_invoke_llm(messages, **kwargs):
        calls.append((messages, kwargs))
        return _model_result('{"prompt": "只从样品名称标签后的原文提取 sample_name。"}')

    monkeypatch.setattr("sdk.structured_output.invoke_llm", fake_invoke_llm)

    prompt = await generate_prompt(
        ConfirmTemplateRequest(
            template_name="检测报告",
            template_code="inspection_report",
            fields=[{"field_key": "sample_name", "field_label": "样品名称"}],
        )
    )

    assert prompt == "只从样品名称标签后的原文提取 sample_name。"
    messages, kwargs = calls[0]
    assert kwargs["json_mode"] is True
    assert "检测报告" in messages[1]["content"]
