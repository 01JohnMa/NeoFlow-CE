import importlib.util

import pytest

from config.settings import Settings

_sdk_missing = importlib.util.find_spec("ai_center_runtime") is None


def test_litellm_pair_overrides_local_llm_defaults():
    settings = Settings(
        LLM_API_KEY="local-key", LLM_BASE_URL="http://local",
        LITELLM_API_KEY="platform-key", LITELLM_BASE_URL="http://platform",
    )
    assert settings.llm_connection() == {"api_key": "platform-key", "base_url": "http://platform"}


def test_local_llm_used_without_platform_pair():
    settings = Settings(
        _env_file=None,
        LLM_API_KEY="local-key", LLM_BASE_URL="http://local",
    )
    assert settings.llm_connection() == {"api_key": "local-key", "base_url": "http://local"}


def test_litellm_requires_both_values():
    settings = Settings(LITELLM_BASE_URL="http://platform")
    with pytest.raises(ValueError, match="configured together"):
        settings.llm_connection()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url,key,provider",
    [
        pytest.param(
            "http://relay/v1",
            "relay-secret",
            "relay",
            marks=pytest.mark.skipif(
                _sdk_missing,
                reason="开放档不安装公司模型 SDK，Relay 模式不可达",
            ),
        ),
        ("", "", "unconfigured"),
    ],
)
async def test_config_health_reports_mode_without_endpoints_or_credentials(monkeypatch, url, key, provider):
    import json
    from api.routes import health

    settings = Settings(
        _env_file=None,
        AI_CENTER_MODEL_GATEWAY_URL_TEMPLATE=url,
        AI_CENTER_RUNTIME_CREDENTIAL=key,
        AI_CENTER_MODEL_OPERATIONS="chat.completions" if url else "",
        LLM_BASE_URL="http://local/v1",
        LLM_API_KEY="local-secret",
    )
    monkeypatch.setattr(health, "settings", settings)
    result = await health.config_check()
    assert result["llm_provider"] == provider
    assert "llm_base_url" not in result
    dumped = json.dumps(result)
    assert "relay-secret" not in dumped
    assert "local-secret" not in dumped
    assert "http://relay/v1" not in dumped
    assert "http://local/v1" not in dumped
