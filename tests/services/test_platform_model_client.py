"""平台模型客户端行为：模式判定、fail closed、Relay 请求形状与 logical call id。"""

from __future__ import annotations

import json

import httpx
import pytest

pytest.importorskip(
    "ai_center_runtime",
    reason="开放档不安装公司模型 SDK；本文件只在装有 ai_center_runtime 时运行",
)
from ai_center_runtime import relay as _relay_sdk
from config.settings import Settings
from services import platform_model_client
_REAL_ASYNC_CLIENT = httpx.AsyncClient
from services.platform_model_client import (
    PlatformModelError,
    bind_platform_invocation,
    chat_completion,
    current_invocation_id,
    model_access_mode,
)


def _relay_settings(**overrides) -> Settings:
    values = dict(
        _env_file=None,
        AI_CENTER_MODEL_GATEWAY_URL_TEMPLATE=(
            "http://platform:8001/api/v1/model-gateway/{invocation_id}/v1"
        ),
        AI_CENTER_RUNTIME_CREDENTIAL="arc-test-secret",
        AI_CENTER_MODEL_OPERATIONS="chat.completions,embeddings",
    )
    values.update(overrides)
    return Settings(**values)


def test_mode_is_unconfigured_without_platform_injection(monkeypatch):
    monkeypatch.setattr(platform_model_client, "settings", Settings(_env_file=None))
    assert model_access_mode() == "unconfigured"


def test_mode_is_relay_when_template_and_credential_present(monkeypatch):
    monkeypatch.setattr(platform_model_client, "settings", _relay_settings())
    assert model_access_mode() == "relay"


def test_mode_is_direct_only_when_explicitly_enabled(monkeypatch):
    monkeypatch.setattr(
        platform_model_client,
        "settings",
        Settings(_env_file=None, NEOFLOW_LLM_MODE="direct", LLM_API_KEY="local"),
    )
    assert model_access_mode() == "direct"


@pytest.mark.asyncio
async def test_relay_chat_requires_bound_invocation(monkeypatch):
    monkeypatch.setattr(platform_model_client, "settings", _relay_settings())
    with pytest.raises(PlatformModelError) as raised:
        await chat_completion([{"role": "user", "content": "hi"}])
    assert raised.value.reason == platform_model_client.REASON_INVOCATION_MISSING


@pytest.mark.asyncio
async def test_relay_chat_requires_operation_allowlist(monkeypatch):
    monkeypatch.setattr(
        platform_model_client,
        "settings",
        _relay_settings(AI_CENTER_MODEL_OPERATIONS="embeddings"),
    )
    token = bind_platform_invocation("invocation-1")
    try:
        with pytest.raises(PlatformModelError) as raised:
            await chat_completion([{"role": "user", "content": "hi"}])
        assert raised.value.reason == platform_model_client.REASON_UNAVAILABLE
    finally:
        platform_model_client.restore_platform_invocation(token)


class _RelayTransport(httpx.MockTransport):

    def __init__(self, response: httpx.Response) -> None:
        self.requests: list[httpx.Request] = []
        super().__init__(lambda request: self._handle(request, response))

    def _handle(self, request: httpx.Request, response: httpx.Response) -> httpx.Response:
        self.requests.append(request)
        return response


@pytest.mark.asyncio
async def test_relay_chat_builds_url_headers_and_stable_logical_id(monkeypatch):
    monkeypatch.setattr(platform_model_client, "settings", _relay_settings())
    transport = _RelayTransport(
        httpx.Response(
            200,
            json={
                "id": "resp-1",
                "model": "deepseek-flash",
                "choices": [
                    {"finish_reason": "stop", "message": {"content": "{\"ok\":true}"}}
                ],
                "usage": {"prompt_tokens": 3, "completion_tokens": 5},
            },
        )
    )

    def _fake_client(**kwargs):
        kwargs.pop("transport", None)
        return _REAL_ASYNC_CLIENT(transport=transport, **kwargs)

    monkeypatch.setattr(_relay_sdk.httpx, "AsyncClient", _fake_client)
    token = bind_platform_invocation("invocation-abc")
    try:
        first = await chat_completion(
            [{"role": "user", "content": "extract"}],
            json_mode=True,
            logical_call_id="job-1:unit:f1",
        )
        second = await chat_completion(
            [{"role": "user", "content": "extract"}],
            json_mode=True,
            logical_call_id="job-1:unit:f1",
        )
    finally:
        platform_model_client.restore_platform_invocation(token)

    assert first["choices"][0]["message"]["content"] == "{\"ok\":true}"
    assert second == first
    assert len(transport.requests) == 2
    request = transport.requests[0]
    assert (
        request.url == "http://platform:8001/api/v1/model-gateway/invocation-abc/v1/chat/completions"
    )
    assert request.headers["Authorization"] == "Bearer arc-test-secret"
    assert request.headers["x-request-id"] == "job-1:unit:f1"
    body = json.loads(request.content.decode("utf-8"))
    assert body["model"] == "deepseek-flash"
    assert body["response_format"] == {"type": "json_object"}


@pytest.mark.asyncio
async def test_relay_access_expired_maps_to_stable_reason(monkeypatch):
    monkeypatch.setattr(platform_model_client, "settings", _relay_settings())
    transport = _RelayTransport(
        httpx.Response(
            403,
            json={"error": {"code": "MODEL_ACCESS_EXPIRED", "message": "window closed"}},
        )
    )

    def _fake_client(**kwargs):
        kwargs.pop("transport", None)
        return _REAL_ASYNC_CLIENT(transport=transport, **kwargs)

    monkeypatch.setattr(_relay_sdk.httpx, "AsyncClient", _fake_client)
    token = bind_platform_invocation("invocation-old")
    try:
        with pytest.raises(PlatformModelError) as raised:
            await chat_completion([{"role": "user", "content": "x"}])
        assert raised.value.reason == platform_model_client.REASON_ACCESS_EXPIRED
    finally:
        platform_model_client.restore_platform_invocation(token)


def test_unconfigured_mode_never_falls_back_to_litellm(monkeypatch):
    monkeypatch.setattr(
        platform_model_client,
        "settings",
        Settings(
            _env_file=None,
            LITELLM_BASE_URL="http://litellm-direct:4000",
            LITELLM_API_KEY="master-key",
        ),
    )
    assert model_access_mode() == "unconfigured"


def test_contextvar_binding_scopes_invocation():
    token = bind_platform_invocation("invocation-x")
    try:
        assert current_invocation_id() == "invocation-x"
        inner = bind_platform_invocation("invocation-y")
        try:
            assert current_invocation_id() == "invocation-y"
        finally:
            platform_model_client.restore_platform_invocation(inner)
        assert current_invocation_id() == "invocation-x"
    finally:
        platform_model_client.restore_platform_invocation(token)
    assert current_invocation_id() is None




@pytest.fixture()
def _without_sdk(monkeypatch):
    import importlib
    import sys

    real = sys.modules.pop("ai_center_runtime", None)
    for name in [n for n in sys.modules if n.startswith("ai_center_runtime.")]:
        monkeypatch.delitem(sys.modules, name, raising=False)
    # None 占位 = import 即 ImportError(CPython 约定);须在删除子模块之后设置
    monkeypatch.setitem(sys.modules, "ai_center_runtime", None)
    degraded = importlib.reload(platform_model_client)
    yield degraded
    monkeypatch.undo()
    if real is not None:
        sys.modules["ai_center_runtime"] = real
    importlib.reload(platform_model_client)


def test_degraded_import_marks_sdk_unavailable(_without_sdk):
    assert _without_sdk.SDK_AVAILABLE is False


def test_degraded_mode_never_relay(_without_sdk, monkeypatch):
    module = _without_sdk
    monkeypatch.setattr(module, "settings", _relay_settings())
    assert module.model_access_mode() == "unconfigured"
    monkeypatch.setattr(
        module, "settings", Settings(_env_file=None, NEOFLOW_LLM_MODE="direct", LLM_API_KEY="local")
    )
    assert module.model_access_mode() == "direct"


@pytest.mark.asyncio
async def test_degraded_chat_fails_closed_with_stable_reason(_without_sdk, monkeypatch):
    module = _without_sdk
    monkeypatch.setattr(
        module, "settings", Settings(_env_file=None, NEOFLOW_LLM_MODE="direct", LLM_API_KEY="local")
    )
    with pytest.raises(module.PlatformModelError) as raised:
        await module.chat_completion([{"role": "user", "content": "hi"}])
    assert raised.value.reason == platform_model_client.REASON_UNAVAILABLE


def test_degraded_invocation_binding_is_noop(_without_sdk):
    module = _without_sdk
    binding = module.bind_platform_invocation("inv-1")
    binding.restore()
    assert module.current_invocation_id() is None
