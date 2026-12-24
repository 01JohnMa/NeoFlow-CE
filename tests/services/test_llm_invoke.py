import asyncio
import json
import socket
from functools import partial
from types import SimpleNamespace

import httpx
import pytest
from openai import AsyncOpenAI
from tenacity import wait_fixed

from services import llm_invoke


class FakeAsyncOpenAI:
    """Stands in for the SDK client: records client and call kwargs, returns a fixed document."""
    response = None
    instances = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))
        self.__class__.instances.append(self)

    async def _create(self, **kwargs):
        self.call = kwargs
        return SimpleNamespace(model_dump=lambda: self.__class__.response)


def _document(content, *, finish_reason="stop", usage=None, model=None, refusal=None,
              reasoning=None, request_id=None):
    message = {"role": "assistant", "content": content}
    if refusal is not None:
        message["refusal"] = refusal
    if reasoning is not None:
        message["reasoning_content"] = reasoning
    document = {"choices": [{"message": message, "finish_reason": finish_reason}]}
    if usage is not None:
        document["usage"] = usage
    if model is not None:
        document["model"] = model
    if request_id is not None:
        document["id"] = request_id
    return document


@pytest.fixture
def offline_llm_request(monkeypatch):
    monkeypatch.setattr(llm_invoke.platform_model_client, "model_access_mode", lambda: "direct")
    monkeypatch.setattr(llm_invoke.settings, "LLM_MODEL_ID", "provider-model-alias")
    monkeypatch.setattr(llm_invoke.settings, "LLM_BASE_URL", "https://api.deepseek.com/v1")
    monkeypatch.setattr(llm_invoke.settings, "LLM_API_KEY", "offline-test-key")
    monkeypatch.setattr(llm_invoke.settings, "LITELLM_BASE_URL", "")
    monkeypatch.setattr(llm_invoke.settings, "LITELLM_API_KEY", "")

    def reject_network(*args, **kwargs):
        raise AssertionError("The wire regression must not open a network connection")

    monkeypatch.setattr(socket.socket, "connect", reject_network)

    async def invoke(**kwargs):
        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(
                200,
                json={
                    "id": "offline-response",
                    "object": "chat.completion",
                    "created": 0,
                    "model": "provider-model-alias",
                    "choices": [{
                        "index": 0,
                        "message": {"role": "assistant", "content": '{"ok": true}'},
                        "finish_reason": "stop",
                    }],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                },
            )

        transport = httpx.MockTransport(respond)
        async with httpx.AsyncClient(transport=transport, trust_env=False) as async_client:
            monkeypatch.setattr(
                llm_invoke, "AsyncOpenAI", partial(AsyncOpenAI, http_client=async_client),
            )
            result = await llm_invoke.invoke_llm(
                [{"role": "user", "content": "Return JSON."}], **kwargs
            )
        assert result.content == '{"ok": true}'
        assert len(requests) == 1
        assert requests[0].url.path.endswith("/chat/completions")
        return json.loads(requests[0].content)

    return invoke


@pytest.mark.asyncio
async def test_direct_deepseek_token_budget_reaches_http_wire(offline_llm_request):
    body = await offline_llm_request(
        max_output_tokens=8000, thinking="enabled", reasoning_effort="high"
    )

    assert {
        key: body[key] for key in ("max_tokens", "max_completion_tokens") if key in body
    } == {"max_tokens": 8000}
    assert body["thinking"] == {"type": "enabled"}
    assert body["reasoning_effort"] == "high"
    assert body["response_format"] == {"type": "json_object"}


@pytest.mark.asyncio
@pytest.mark.parametrize("call_kwargs", [{}, {"max_output_tokens": 0}], ids=["default", "zero"])
async def test_direct_deepseek_without_explicit_token_cap(offline_llm_request, call_kwargs):
    body = await offline_llm_request(**call_kwargs)

    assert "max_tokens" not in body
    assert "max_completion_tokens" not in body


@pytest.mark.asyncio
@pytest.mark.parametrize("base_url", [
    "https://api.openai.com/v1",
    "https://deepseek.example.test/v1",
    "https://api.deepseek.com.example.test/v1",
])
async def test_other_hosts_keep_chat_openai_token_contract(
    monkeypatch, offline_llm_request, base_url
):
    monkeypatch.setattr(llm_invoke.settings, "LLM_BASE_URL", base_url)
    monkeypatch.setattr(llm_invoke.settings, "LLM_MODEL_ID", "deepseek-v4-flash")

    body = await offline_llm_request(max_output_tokens=8000)

    assert body["max_completion_tokens"] == 8000
    assert "max_tokens" not in body


@pytest.mark.asyncio
@pytest.mark.parametrize(("local_url", "effective_url", "token_key"), [
    ("https://api.deepseek.com", "https://relay.example.test/v1", "max_completion_tokens"),
    ("https://alias.example.test", "https://api.deepseek.com/v1", "max_tokens"),
])
async def test_direct_token_contract_uses_effective_connection(
    monkeypatch, offline_llm_request, local_url, effective_url, token_key
):
    monkeypatch.setattr(llm_invoke.settings, "LLM_BASE_URL", local_url)
    monkeypatch.setattr(llm_invoke.settings, "LITELLM_BASE_URL", effective_url)
    monkeypatch.setattr(llm_invoke.settings, "LITELLM_API_KEY", "offline-platform-key")

    body = await offline_llm_request(max_output_tokens=8000)

    assert body[token_key] == 8000
    assert {"max_tokens", "max_completion_tokens"} & body.keys() == {token_key}


@pytest.mark.asyncio
async def test_relay_token_budget_preserves_extra_body(monkeypatch):
    seen = {}

    async def fake_chat_completion(messages, **kwargs):
        seen.update(kwargs)
        return {"choices": [{"message": {"content": '{"ok": true}'}, "finish_reason": "stop"}]}

    monkeypatch.setattr(llm_invoke.platform_model_client, "model_access_mode", lambda: "relay")
    monkeypatch.setattr(llm_invoke.platform_model_client, "chat_completion", fake_chat_completion)

    await llm_invoke.invoke_llm(
        [{"role": "user", "content": "x"}],
        max_output_tokens=8000,
        thinking="enabled",
        reasoning_effort="high",
    )

    assert seen["extra_body"] == {
        "max_tokens": 8000,
        "thinking": {"type": "enabled"},
        "reasoning_effort": "high",
    }


@pytest.mark.asyncio
async def test_unknown_content_block_is_not_silently_dropped(monkeypatch):
    FakeAsyncOpenAI.response = _document(
        [
            {"type": "text", "text": '{"ok": true}'},
            {"type": "image", "image_url": "https://example.test/image"},
        ],
        model="fake",
    )
    FakeAsyncOpenAI.instances = []
    monkeypatch.setattr(llm_invoke, "AsyncOpenAI", FakeAsyncOpenAI)

    result = await llm_invoke.invoke_llm([{"role": "user", "content": "x"}], timeout=2)

    assert result.content == '{"ok": true}'
    assert result.content_invalid is True
    assert FakeAsyncOpenAI.instances[0].kwargs["max_retries"] == 0
    assert FakeAsyncOpenAI.instances[0].kwargs["timeout"] == 2


@pytest.mark.asyncio
async def test_refusal_content_block_is_classified_before_json_repair(monkeypatch):
    FakeAsyncOpenAI.response = _document([{"type": "refusal", "refusal": "policy refusal"}])
    FakeAsyncOpenAI.instances = []
    monkeypatch.setattr(llm_invoke, "AsyncOpenAI", FakeAsyncOpenAI)

    result = await llm_invoke.invoke_llm([{"role": "user", "content": "x"}])

    assert result.refusal == "policy refusal"
    assert result.content_invalid is True


@pytest.mark.asyncio
async def test_direct_reasoning_tokens_read_from_completion_details(monkeypatch):
    FakeAsyncOpenAI.response = _document(
        '{"ok": true}',
        usage={
                "prompt_tokens": 100,
                "completion_tokens": 900,
                "completion_tokens_details": {"reasoning_tokens": 700},
            },
    )
    FakeAsyncOpenAI.instances = []
    monkeypatch.setattr(llm_invoke, "AsyncOpenAI", FakeAsyncOpenAI)

    result = await llm_invoke.invoke_llm([{"role": "user", "content": "x"}])

    assert result.output_tokens == 900
    assert result.reasoning_tokens == 700


@pytest.mark.asyncio
async def test_direct_deepseek_cache_hit_tokens_recorded(monkeypatch):
    FakeAsyncOpenAI.response = _document(
        '{"ok": true}',
        usage={"prompt_tokens": 100, "completion_tokens": 50,
                            "prompt_cache_hit_tokens": 64, "prompt_cache_miss_tokens": 36},
    )
    FakeAsyncOpenAI.instances = []
    monkeypatch.setattr(llm_invoke, "AsyncOpenAI", FakeAsyncOpenAI)

    result = await llm_invoke.invoke_llm([{"role": "user", "content": "x"}])

    assert result.input_tokens == 100
    assert result.cached_input_tokens == 64


@pytest.mark.asyncio
async def test_direct_reasoning_tokens_missing_stays_none(monkeypatch):
    FakeAsyncOpenAI.response = _document(
        '{"ok": true}',
        usage={"prompt_tokens": 100, "completion_tokens": 50},
    )
    FakeAsyncOpenAI.instances = []
    monkeypatch.setattr(llm_invoke, "AsyncOpenAI", FakeAsyncOpenAI)

    result = await llm_invoke.invoke_llm([{"role": "user", "content": "x"}])

    assert result.reasoning_tokens is None
    assert result.cached_input_tokens is None


@pytest.mark.asyncio
async def test_direct_result_keeps_reasoning_content(monkeypatch):
    FakeAsyncOpenAI.response = _document('{"ok": true}', reasoning="step-by-step thinking")
    FakeAsyncOpenAI.instances = []
    monkeypatch.setattr(llm_invoke, "AsyncOpenAI", FakeAsyncOpenAI)

    result = await llm_invoke.invoke_llm([{"role": "user", "content": "x"}])
    assert result.reasoning_content == "step-by-step thinking"

    FakeAsyncOpenAI.response = _document('{"ok": true}')
    FakeAsyncOpenAI.instances = []
    result = await llm_invoke.invoke_llm([{"role": "user", "content": "x"}])
    assert result.reasoning_content is None


@pytest.mark.asyncio
async def test_thinking_passed_only_when_set(monkeypatch):
    FakeAsyncOpenAI.response = _document('{"ok": true}')
    FakeAsyncOpenAI.instances = []
    monkeypatch.setattr(llm_invoke, "AsyncOpenAI", FakeAsyncOpenAI)

    await llm_invoke.invoke_llm([{"role": "user", "content": "x"}])
    await llm_invoke.invoke_llm([{"role": "user", "content": "x"}], thinking="disabled")

    assert "extra_body" not in FakeAsyncOpenAI.instances[0].call
    assert FakeAsyncOpenAI.instances[1].call["extra_body"] == {"thinking": {"type": "disabled"}}

    seen = {}

    async def fake_chat_completion(messages, **kwargs):
        seen.update(kwargs)
        return {"choices": [{"message": {"content": '{"ok": true}'}, "finish_reason": "stop"}]}

    monkeypatch.setattr(llm_invoke.platform_model_client, "model_access_mode", lambda: "relay")
    monkeypatch.setattr(llm_invoke.platform_model_client, "chat_completion", fake_chat_completion)
    await llm_invoke.invoke_llm([{"role": "user", "content": "x"}], thinking="disabled")
    assert seen["extra_body"] == {"thinking": {"type": "disabled"}}


def test_resolve_thinking_unified_config():
    from services.llm_invoke import resolve_thinking

    assert resolve_thinking("") == (None, None)
    assert resolve_thinking("auto") == (None, None)
    assert resolve_thinking("AUTO ") == (None, None)
    assert resolve_thinking("disabled") == ("disabled", None)
    assert resolve_thinking("Enabled") == ("enabled", None)
    assert resolve_thinking("low") == (None, "low")
    assert resolve_thinking("high") == (None, "high")
    with pytest.raises(ValueError):
        resolve_thinking("banana")


@pytest.mark.asyncio
async def test_reasoning_effort_passed_only_when_set(monkeypatch):
    FakeAsyncOpenAI.response = _document('{"ok": true}')
    FakeAsyncOpenAI.instances = []
    monkeypatch.setattr(llm_invoke, "AsyncOpenAI", FakeAsyncOpenAI)

    await llm_invoke.invoke_llm([{"role": "user", "content": "x"}])
    await llm_invoke.invoke_llm(
        [{"role": "user", "content": "x"}],
        thinking="disabled",
        reasoning_effort="low",
    )

    assert "extra_body" not in FakeAsyncOpenAI.instances[0].call
    assert FakeAsyncOpenAI.instances[1].call["extra_body"] == {
        "thinking": {"type": "disabled"},
        "reasoning_effort": "low",
    }

    seen = {}

    async def fake_chat_completion(messages, **kwargs):
        seen.update(kwargs)
        return {"choices": [{"message": {"content": '{"ok": true}'}, "finish_reason": "stop"}]}

    monkeypatch.setattr(llm_invoke.platform_model_client, "model_access_mode", lambda: "relay")
    monkeypatch.setattr(llm_invoke.platform_model_client, "chat_completion", fake_chat_completion)
    await llm_invoke.invoke_llm(
        [{"role": "user", "content": "x"}],
        thinking="disabled",
        reasoning_effort="low",
    )
    assert seen["extra_body"] == {
        "thinking": {"type": "disabled"},
        "reasoning_effort": "low",
    }


_QWEN_THINKING_CASES = [
    ({"thinking": "disabled"}, {"chat_template_kwargs": {"enable_thinking": False}}),
    ({"thinking": "enabled"}, {"chat_template_kwargs": {"enable_thinking": True}}),
    ({"reasoning_effort": "low"}, {"chat_template_kwargs": {"enable_thinking": True}}),
    ({}, None),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("call_kwargs", "expected_extra_body"),
    _QWEN_THINKING_CASES,
    ids=["disabled", "enabled", "reasoning-effort", "unset"],
)
async def test_qwen_direct_thinking_uses_chat_template_kwargs(
    monkeypatch, offline_llm_request, call_kwargs, expected_extra_body
):
    monkeypatch.setattr(llm_invoke.settings, "LLM_MODEL_ID", "Qwen/Qwen3.8-27B")

    body = await offline_llm_request(**call_kwargs)

    assert body.get("thinking") is None
    assert body.get("reasoning_effort") is None
    assert body.get("chat_template_kwargs") == (expected_extra_body or {}).get(
        "chat_template_kwargs"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("call_kwargs", "expected_extra_body"),
    _QWEN_THINKING_CASES,
    ids=["disabled", "enabled", "reasoning-effort", "unset"],
)
async def test_qwen_relay_thinking_uses_chat_template_kwargs(
    monkeypatch, call_kwargs, expected_extra_body
):
    seen = {}

    async def fake_chat_completion(messages, **kwargs):
        seen.update(kwargs)
        return {"choices": [{"message": {"content": '{"ok": true}'}, "finish_reason": "stop"}]}

    monkeypatch.setattr(llm_invoke.platform_model_client, "model_access_mode", lambda: "relay")
    monkeypatch.setattr(llm_invoke.platform_model_client, "chat_completion", fake_chat_completion)
    monkeypatch.setattr(llm_invoke.settings, "LLM_MODEL_ID", "qwen3.8-27b")

    result = await llm_invoke.invoke_llm([{"role": "user", "content": "x"}], **call_kwargs)

    assert result.content == '{"ok": true}'
    assert seen["extra_body"] == expected_extra_body


@pytest.mark.asyncio
@pytest.mark.parametrize("model_id", ["Qwen/Qwen3.8-27B", "QWEN3.8-27B", "qwen3.8-27b"])
async def test_qwen_model_id_match_is_case_insensitive(
    monkeypatch, offline_llm_request, model_id
):
    monkeypatch.setattr(llm_invoke.settings, "LLM_MODEL_ID", model_id)

    body = await offline_llm_request(thinking="enabled")

    assert body["chat_template_kwargs"] == {"enable_thinking": True}


@pytest.mark.asyncio
async def test_relay_reasoning_tokens_read_from_completion_details(monkeypatch):
    async def fake_chat_completion(messages, **kwargs):
        return {
            "id": "req-relay",
            "model": "relay-model",
            "choices": [{"message": {"content": '{"ok": true}'}, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 900,
                "completion_tokens_details": {"reasoning_tokens": 700},
                "prompt_tokens_details": {"cached_tokens": 80},
            },
        }

    monkeypatch.setattr(llm_invoke.platform_model_client, "model_access_mode", lambda: "relay")
    monkeypatch.setattr(llm_invoke.platform_model_client, "chat_completion", fake_chat_completion)

    result = await llm_invoke.invoke_llm([{"role": "user", "content": "x"}])

    assert result.output_tokens == 900
    assert result.reasoning_tokens == 700
    assert result.cached_input_tokens == 80


def _text_result(content: str) -> llm_invoke.LLMResult:
    return llm_invoke.LLMResult(
        content=content,
        finish_reason="stop",
        model=None,
        input_tokens=None,
        output_tokens=None,
        request_id=None,
    )


@pytest.mark.asyncio
async def test_with_retry_single_call_returns_content(monkeypatch):
    calls = []

    async def fake_invoke_llm(messages, **kwargs):
        calls.append((messages, kwargs))
        return _text_result('{"ok": true}')

    monkeypatch.setattr(llm_invoke, "invoke_llm", fake_invoke_llm)

    assert await llm_invoke.invoke_llm_with_retry("prompt") == '{"ok": true}'

    assert len(calls) == 1
    assert calls[0][0] == [{"role": "user", "content": "prompt"}]
    assert calls[0][1]["json_mode"] is True


@pytest.mark.asyncio
async def test_with_retry_retries_transport_errors_upto_three_attempts(monkeypatch):
    attempts = {"n": 0}

    async def flaky_invoke_llm(messages, **kwargs):
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise httpx.ConnectError("boom")
        return _text_result("ok")

    monkeypatch.setattr(llm_invoke, "invoke_llm", flaky_invoke_llm)
    fast_retry = llm_invoke.invoke_llm_with_retry.retry_with(wait=wait_fixed(0))

    assert await fast_retry("prompt") == "ok"
    assert attempts["n"] == 3


@pytest.mark.asyncio
async def test_with_retry_reraises_after_budget_exhausted(monkeypatch):
    attempts = {"n": 0}

    async def always_down(messages, **kwargs):
        attempts["n"] += 1
        raise httpx.ConnectError("boom")

    monkeypatch.setattr(llm_invoke, "invoke_llm", always_down)
    fast_retry = llm_invoke.invoke_llm_with_retry.retry_with(wait=wait_fixed(0))

    with pytest.raises(httpx.ConnectError):
        await fast_retry("prompt")
    assert attempts["n"] == 3


class _ThinkingWire:
    """Queued documents plus normalized request records for one transport."""

    def __init__(self, monkeypatch, mode):
        self.documents = []
        self.requests = []
        monkeypatch.setattr(llm_invoke.settings, "LLM_MODEL_ID", "Qwen/Qwen3.8-27B")
        if mode == "direct":
            monkeypatch.setattr(
                llm_invoke.platform_model_client, "model_access_mode", lambda: "direct")
            monkeypatch.setattr(llm_invoke.settings, "LLM_BASE_URL", "https://qwen.example.test/v1")
            monkeypatch.setattr(llm_invoke.settings, "LLM_API_KEY", "offline-test-key")
            monkeypatch.setattr(llm_invoke.settings, "LITELLM_BASE_URL", "")
            monkeypatch.setattr(llm_invoke.settings, "LITELLM_API_KEY", "")
            wire = self

            class FakeClient:
                def __init__(self, **client_kwargs):
                    self.client_kwargs = client_kwargs
                    self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

                async def _create(self, **kwargs):
                    wire.requests.append({
                        "messages": kwargs["messages"],
                        "max_output_tokens": kwargs.get(
                            "max_completion_tokens", kwargs.get("max_tokens")),
                        "json_mode": "response_format" in kwargs,
                        "extra_body": kwargs.get("extra_body") or {},
                        "timeout": self.client_kwargs.get("timeout"),
                        "logical_call_id": None,
                    })
                    return SimpleNamespace(model_dump=lambda: wire._next())

            monkeypatch.setattr(llm_invoke, "AsyncOpenAI", FakeClient)
        else:
            monkeypatch.setattr(
                llm_invoke.platform_model_client, "model_access_mode", lambda: "relay")
            wire = self

            async def fake_chat_completion(messages, **kwargs):
                extra_body = kwargs.get("extra_body") or {}
                wire.requests.append({
                    "messages": messages,
                    "max_output_tokens": extra_body.get("max_tokens"),
                    "json_mode": kwargs.get("json_mode"),
                    "extra_body": extra_body,
                    "timeout": kwargs.get("timeout"),
                    "logical_call_id": kwargs.get("logical_call_id"),
                })
                return wire._next()

            monkeypatch.setattr(
                llm_invoke.platform_model_client, "chat_completion", fake_chat_completion)

    def _next(self):
        item = self.documents.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def queue(self, *documents):
        self.documents.extend(documents)
        return self

    def send(self, messages=None, **kwargs):
        return llm_invoke.invoke_llm(
            messages or [{"role": "user", "content": "Return JSON."}], **kwargs)


@pytest.fixture(params=["direct", "relay"])
def qwen_wire(request, monkeypatch):
    return _ThinkingWire(monkeypatch, request.param)


THINKING_TRUNCATED_ENDING = (
    "\n\nConsidering the limited time by the user, I have to give the solution "
    "based on the thinking directly now.\n</think>\n\n"
)


@pytest.mark.parametrize(("model_id", "thinking", "effort", "configured", "expected"), [
    ("Qwen/Qwen3.8-27B", "enabled", None, 4096, 4096),
    ("qwen3.8-27b", None, "low", 4096, 4096),
    ("Qwen/Qwen3.8-27B", "disabled", None, 4096, 0),
    ("deepseek-flash", "enabled", None, 4096, 0),
    ("Qwen/Qwen3.8-27B", "enabled", None, 0, 0),
])
def test_thinking_budget_tokens_requires_qwen_thinking_and_config(
    monkeypatch, model_id, thinking, effort, configured, expected
):
    monkeypatch.setattr(llm_invoke.settings, "LLM_MODEL_ID", model_id)
    monkeypatch.setattr(llm_invoke.settings, "EXTRACT_THINKING_BUDGET_TOKENS", configured)

    assert llm_invoke.thinking_budget_tokens(thinking, effort) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["direct", "relay"])
@pytest.mark.parametrize(("model_id", "call_kwargs", "budget"), [
    ("Qwen/Qwen3.8-27B", {"thinking": "enabled"}, 0),
    ("deepseek-flash", {"thinking": "enabled"}, 4096),
    ("Qwen/Qwen3.8-27B", {"thinking": "disabled"}, 4096),
])
async def test_thinking_budget_inactive_paths_send_the_same_single_request(
    monkeypatch, mode, model_id, call_kwargs, budget
):
    wire = _ThinkingWire(monkeypatch, mode)
    monkeypatch.setattr(llm_invoke.settings, "LLM_MODEL_ID", model_id)
    wire.queue(_document('{"ok": true}'), _document('{"ok": true}'))

    await wire.send(max_output_tokens=8000, **call_kwargs)
    await wire.send(max_output_tokens=8000, thinking_budget=budget, **call_kwargs)

    assert len(wire.requests) == 2
    assert wire.requests[0] == wire.requests[1]


@pytest.mark.asyncio
async def test_capped_thinking_continues_into_the_answer(qwen_wire):
    first = _document(
        "", finish_reason="length", reasoning="step-by-step thinking",
        usage={"prompt_tokens": 100, "completion_tokens": 300,
               "completion_tokens_details": {"reasoning_tokens": 300},
               "prompt_tokens_details": {"cached_tokens": 40}},
        model="qwen-think", request_id="req-think",
    )
    second = _document(
        '{"ok": true}', finish_reason="stop",
        usage={"prompt_tokens": 120, "completion_tokens": 50},
        model="qwen-answer", request_id="req-answer",
    )
    qwen_wire.queue(first, second)
    original = [{"role": "user", "content": "Return JSON."}]

    result = await qwen_wire.send(
        original, max_output_tokens=8000, thinking="enabled", thinking_budget=4096,
    )

    assert len(qwen_wire.requests) == 2
    think, answer = qwen_wire.requests
    assert think["messages"] == original
    assert think["max_output_tokens"] == 4096
    assert think["json_mode"] is False
    assert think["extra_body"]["chat_template_kwargs"] == {"enable_thinking": True}
    assert answer["messages"] == original + [{
        "role": "assistant",
        "content": "step-by-step thinking" + THINKING_TRUNCATED_ENDING,
    }]
    assert answer["max_output_tokens"] == 8000 - 300
    assert answer["json_mode"] is True
    assert answer["extra_body"]["continue_final_message"] is True
    assert answer["extra_body"]["chat_template_kwargs"] == {"enable_thinking": True}
    assert result.content == '{"ok": true}'
    assert result.finish_reason == "stop"
    assert result.model == "qwen-answer"
    assert result.request_id == "req-answer"
    assert result.input_tokens == 100
    assert result.cached_input_tokens == 40
    assert result.output_tokens == 350
    assert result.reasoning_tokens == 300
    assert result.refusal is None
    assert result.content_invalid is False


@pytest.mark.asyncio
async def test_thinking_that_finishes_in_budget_returns_the_first_response(qwen_wire):
    qwen_wire.queue(_document('{"ok": true}', reasoning="finished thinking", request_id="req-1"))

    result = await qwen_wire.send(
        thinking="enabled", thinking_budget=4096, max_output_tokens=8000)

    assert len(qwen_wire.requests) == 1
    assert result.content == '{"ok": true}'
    assert result.request_id == "req-1"


@pytest.mark.asyncio
async def test_truncated_answer_restarts_without_the_long_ending(qwen_wire):
    qwen_wire.queue(
        _document('{"partial": ', finish_reason="length", reasoning="finished thought",
                  usage={"prompt_tokens": 10, "completion_tokens": 20}),
        _document('{"ok": true}', finish_reason="stop"),
    )

    result = await qwen_wire.send(
        thinking="enabled", thinking_budget=4096, max_output_tokens=8000)

    assert len(qwen_wire.requests) == 2
    assert qwen_wire.requests[1]["messages"][-1] == {
        "role": "assistant", "content": "finished thought\n</think>\n\n"}
    assert qwen_wire.requests[1]["max_output_tokens"] == 8000 - 20
    assert result.content == '{"ok": true}'


@pytest.mark.asyncio
async def test_empty_thinking_text_returns_the_first_result(qwen_wire):
    qwen_wire.queue(_document("", finish_reason="length"))

    result = await qwen_wire.send(
        thinking="enabled", thinking_budget=4096, max_output_tokens=8000)

    assert len(qwen_wire.requests) == 1
    assert result.content == ""
    assert result.finish_reason == "length"


@pytest.mark.asyncio
async def test_thinking_text_falls_back_to_reasoning_key(qwen_wire):
    document = _document("", finish_reason="length")
    document["choices"][0]["message"]["reasoning"] = "fallback thought"
    qwen_wire.queue(document, _document('{"ok": true}'))

    await qwen_wire.send(thinking="enabled", thinking_budget=4096, max_output_tokens=8000)

    assert qwen_wire.requests[1]["messages"][-1]["content"].startswith("fallback thought")


@pytest.mark.asyncio
async def test_refusal_ends_the_two_pass_call(qwen_wire):
    qwen_wire.queue(_document("", finish_reason="stop", refusal="policy", reasoning="thought"))

    result = await qwen_wire.send(
        thinking="enabled", thinking_budget=4096, max_output_tokens=8000)

    assert len(qwen_wire.requests) == 1
    assert result.refusal == "policy"


@pytest.mark.asyncio
async def test_missing_usage_keeps_merged_tokens_none_and_subtracts_the_budget(qwen_wire):
    qwen_wire.queue(
        _document("", finish_reason="length", reasoning="thought"),
        _document('{"ok": true}'),
    )

    result = await qwen_wire.send(
        thinking="enabled", thinking_budget=4096, max_output_tokens=8000)

    assert qwen_wire.requests[1]["max_output_tokens"] == 8000 - 4096
    assert result.input_tokens is None
    assert result.output_tokens is None
    assert result.reasoning_tokens is None
    assert result.cached_input_tokens is None


@pytest.mark.asyncio
async def test_second_request_gets_the_remaining_timeout(qwen_wire, monkeypatch):
    times = iter([0.0, 37.5])
    monkeypatch.setattr(llm_invoke, "time", SimpleNamespace(monotonic=lambda: next(times)))
    qwen_wire.queue(
        _document("", finish_reason="length", reasoning="thought"),
        _document('{"ok": true}'),
    )

    await qwen_wire.send(
        thinking="enabled", thinking_budget=4096, max_output_tokens=8000, timeout=100.0)

    assert qwen_wire.requests[0]["timeout"] == 100.0
    assert qwen_wire.requests[1]["timeout"] == 62.5


@pytest.mark.asyncio
async def test_second_request_without_remaining_timeout_raises(qwen_wire, monkeypatch):
    times = iter([0.0, 100.0])
    monkeypatch.setattr(llm_invoke, "time", SimpleNamespace(monotonic=lambda: next(times)))
    qwen_wire.queue(_document("", finish_reason="length", reasoning="thought"))

    with pytest.raises(asyncio.TimeoutError):
        await qwen_wire.send(
            thinking="enabled", thinking_budget=4096, max_output_tokens=8000, timeout=100.0)

    assert len(qwen_wire.requests) == 1


@pytest.mark.asyncio
async def test_relay_thinking_uses_distinct_stable_logical_call_ids(monkeypatch):
    wire = _ThinkingWire(monkeypatch, "relay")
    wire.queue(
        _document("", finish_reason="length", reasoning="thought"),
        _document('{"ok": true}'),
    )

    await wire.send(
        thinking="enabled", thinking_budget=4096, max_output_tokens=8000,
        logical_call_id="job-1:unit:doc",
    )

    assert [request["logical_call_id"] for request in wire.requests] == [
        "job-1:unit:doc:think", "job-1:unit:doc:answer"]

    wire.queue(
        _document("", finish_reason="length", reasoning="thought"),
        _document('{"ok": true}'),
    )
    await wire.send(thinking="enabled", thinking_budget=4096, max_output_tokens=8000)

    assert [request["logical_call_id"] for request in wire.requests[2:]] == [None, None]


@pytest.mark.asyncio
async def test_answer_failure_propagates_unchanged(qwen_wire):
    error = httpx.ConnectError("boom")
    qwen_wire.queue(
        _document("", finish_reason="length", reasoning="thought"),
        error,
    )

    with pytest.raises(httpx.ConnectError) as caught:
        await qwen_wire.send(
            thinking="enabled", thinking_budget=4096, max_output_tokens=8000)

    assert caught.value is error
    assert len(qwen_wire.requests) == 2


@pytest.mark.asyncio
async def test_direct_tools_reach_the_wire_and_tool_calls_return_raw(monkeypatch):
    raw_calls = [{"id": "call-1", "type": "function",
                  "function": {"name": "choose", "arguments": '{"pages": {}}'}}]
    tools = [{"type": "function", "function": {"name": "choose", "description": "choose"}}]
    FakeAsyncOpenAI.response = _document(None, model="fake")
    FakeAsyncOpenAI.response["choices"][0]["message"]["tool_calls"] = raw_calls
    FakeAsyncOpenAI.instances = []
    monkeypatch.setattr(llm_invoke, "AsyncOpenAI", FakeAsyncOpenAI)

    result = await llm_invoke.invoke_llm([{"role": "user", "content": "x"}], tools=tools)

    assert FakeAsyncOpenAI.instances[0].call["tools"] == tools
    assert result.tool_calls == raw_calls
    assert result.content == ""
    assert result.content_invalid is False

    # 不给 tools 时直连请求里没有 tools 这个键。
    FakeAsyncOpenAI.response = _document('{"ok": true}', model="fake")
    FakeAsyncOpenAI.instances = []
    result = await llm_invoke.invoke_llm([{"role": "user", "content": "x"}])
    assert "tools" not in FakeAsyncOpenAI.instances[0].call
    assert result.tool_calls is None


@pytest.mark.asyncio
async def test_relay_tools_merge_into_extra_body_and_tool_calls_return_raw(monkeypatch):
    seen = {}
    raw_calls = [{"id": "call-1", "type": "function",
                  "function": {"name": "choose", "arguments": '{"pages": {}}'}}]

    async def fake_chat_completion(messages, **kwargs):
        seen.update(kwargs)
        return {"id": "req-relay", "model": "relay-model",
                "choices": [{"message": {"content": None, "tool_calls": raw_calls},
                             "finish_reason": "tool_calls"}]}

    monkeypatch.setattr(llm_invoke.platform_model_client, "model_access_mode", lambda: "relay")
    monkeypatch.setattr(llm_invoke.platform_model_client, "chat_completion", fake_chat_completion)

    tools = [{"type": "function", "function": {"name": "choose", "description": "choose"}}]
    result = await llm_invoke.invoke_llm([{"role": "user", "content": "x"}], tools=tools)
    assert seen["extra_body"]["tools"] == tools
    assert result.tool_calls == raw_calls
    assert result.content_invalid is False

    # 不给 tools 时经平台的请求里没有 tools 这个键。
    seen.clear()
    await llm_invoke.invoke_llm([{"role": "user", "content": "x"}])
    assert "tools" not in (seen.get("extra_body") or {})


@pytest.mark.asyncio
async def test_tools_with_thinking_budget_raise_value_error():
    with pytest.raises(ValueError):
        await llm_invoke.invoke_llm(
            [{"role": "user", "content": "x"}],
            tools=[{"type": "function"}],
            thinking_budget=100,
        )
