"""sdk.structured_output.generate_structured 的行为：请求形状、重试与拒绝/截断。"""

import pytest
from pydantic import BaseModel

from config.settings import settings
from sdk import structured_output
from sdk.structured_output import generate_structured
from services.llm_invoke import LLMResult


class Output(BaseModel):
    ok: bool


def _result(content, *, finish_reason="stop", refusal=None) -> LLMResult:
    return LLMResult(
        content=content,
        finish_reason=finish_reason,
        model="test-model",
        input_tokens=1,
        output_tokens=1,
        request_id="req-test",
        refusal=refusal,
    )


def _stub_invoke(monkeypatch, responses):
    calls = []
    queue = list(responses)

    async def fake_invoke_llm(messages, **kwargs):
        calls.append(([dict(message) for message in messages], kwargs))
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(structured_output, "invoke_llm", fake_invoke_llm)
    return calls


@pytest.mark.asyncio
async def test_generate_structured_builds_json_messages_and_passes_settings(monkeypatch):
    monkeypatch.setattr(settings, "LLM_MAX_OUTPUT_TOKENS", 4321)
    monkeypatch.setattr(settings, "EXTRACT_TIMEOUT_SECONDS", 900)
    monkeypatch.setattr(settings, "EXTRACT_THINKING", "high")
    calls = _stub_invoke(monkeypatch, [_result('{"ok": true}')])

    output = await generate_structured(
        instructions="只描述字段依据。",
        prompt="样例输入",
        output_type=Output,
    )

    assert output == Output(ok=True)
    messages, kwargs = calls[0]
    assert [message["role"] for message in messages] == ["system", "user"]
    system_content = messages[0]["content"]
    assert system_content.startswith("只描述字段依据。")
    assert "只输出一个合法 JSON 对象" in system_content
    assert "JSON Schema:" in system_content
    assert '"ok"' in system_content
    assert messages[1]["content"] == "样例输入"
    assert kwargs == {
        "json_mode": True,
        "max_output_tokens": 4321,
        "timeout": 120.0,
        "thinking": None,
        "reasoning_effort": "high",
    }


@pytest.mark.asyncio
async def test_generate_structured_timeout_uses_extract_timeout_when_shorter(monkeypatch):
    monkeypatch.setattr(settings, "EXTRACT_TIMEOUT_SECONDS", 30)
    calls = _stub_invoke(monkeypatch, [_result('{"ok": true}')])

    await generate_structured(instructions="说明", prompt="输入", output_type=Output)

    assert calls[0][1]["timeout"] == 30.0


@pytest.mark.asyncio
async def test_generate_structured_retries_empty_output_then_succeeds(monkeypatch):
    calls = _stub_invoke(monkeypatch, [_result(""), _result('{"ok": true}')])

    output = await generate_structured(instructions="说明", prompt="输入", output_type=Output)

    assert output == Output(ok=True)
    assert len(calls) == 2
    first_messages, _ = calls[0]
    second_messages, _ = calls[1]
    assert len(first_messages) == 2
    assert len(second_messages) == 3
    assert second_messages[-1]["role"] == "user"
    assert "上一次输出为空" in second_messages[-1]["content"]


@pytest.mark.asyncio
async def test_generate_structured_raises_empty_output_after_three_attempts(monkeypatch):
    calls = _stub_invoke(
        monkeypatch,
        [_result(""), _result("   "), _result("")],
    )

    with pytest.raises(ValueError, match="上一次输出为空"):
        await generate_structured(instructions="说明", prompt="输入", output_type=Output)

    assert len(calls) == 3


@pytest.mark.asyncio
async def test_generate_structured_rejects_non_json_and_retries(monkeypatch):
    calls = _stub_invoke(
        monkeypatch,
        [_result("这不是 JSON"), _result('{"ok": true}')],
    )

    output = await generate_structured(instructions="说明", prompt="输入", output_type=Output)

    assert output == Output(ok=True)
    assert len(calls) == 2
    retry_message = calls[1][0][-1]["content"]
    assert "模型未返回合法 JSON 对象" in retry_message


@pytest.mark.asyncio
async def test_generate_structured_raises_non_json_after_three_attempts(monkeypatch):
    calls = _stub_invoke(
        monkeypatch,
        [_result("这不是 JSON"), _result('{"ok": '), _result("仍不是 JSON")],
    )

    with pytest.raises(ValueError, match="模型未返回合法 JSON 对象"):
        await generate_structured(instructions="说明", prompt="输入", output_type=Output)

    assert len(calls) == 3


@pytest.mark.asyncio
async def test_generate_structured_accepts_markdown_fenced_json(monkeypatch):
    _stub_invoke(
        monkeypatch,
        [_result('```json\n{"ok": true}\n```')],
    )

    output = await generate_structured(instructions="说明", prompt="输入", output_type=Output)

    assert output == Output(ok=True)


@pytest.mark.asyncio
async def test_generate_structured_retries_schema_validation_failure(monkeypatch):
    calls = _stub_invoke(
        monkeypatch,
        [_result('{"ok": "不是布尔值"}'), _result('{"ok": true}')],
    )

    output = await generate_structured(instructions="说明", prompt="输入", output_type=Output)

    assert output == Output(ok=True)
    assert len(calls) == 2
    assert "输出不符合目标 JSON Schema" in calls[1][0][-1]["content"]


@pytest.mark.asyncio
async def test_generate_structured_raises_truncation_without_retry(monkeypatch):
    calls = _stub_invoke(
        monkeypatch,
        [_result('{"ok": true}', finish_reason="length")],
    )

    with pytest.raises(ValueError, match="截断"):
        await generate_structured(instructions="说明", prompt="输入", output_type=Output)

    assert len(calls) == 1


@pytest.mark.asyncio
async def test_generate_structured_raises_refusal_without_retry(monkeypatch):
    calls = _stub_invoke(
        monkeypatch,
        [_result("", refusal="无法协助该请求")],
    )

    with pytest.raises(ValueError, match="拒绝"):
        await generate_structured(instructions="说明", prompt="输入", output_type=Output)

    assert len(calls) == 1


@pytest.mark.asyncio
async def test_generate_structured_propagates_transport_error(monkeypatch):
    error = RuntimeError("upstream disconnected")
    calls = _stub_invoke(monkeypatch, [error])

    with pytest.raises(RuntimeError, match="upstream disconnected") as exc_info:
        await generate_structured(instructions="说明", prompt="输入", output_type=Output)

    assert exc_info.value is error
    assert len(calls) == 1
