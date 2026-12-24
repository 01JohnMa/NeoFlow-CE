"""ParserAdapter 接口：注册表、超时参数对齐、传输类错误重试（不联网）。"""

import httpx
import pytest
from tenacity import wait_fixed

from services.mineru_task_adapter import MinerUTaskApiAdapter, MinerUTaskApiError
from services.parser_adapter import (
    ParserAdapter,
    ParserAdapterError,
    get_parser_adapter,
    is_retryable_parse_error,
    parse_with_retry,
)


class TestAdapterRegistry:
    def test_default_backend_is_mineru_task_api(self, monkeypatch):
        from config.settings import settings

        monkeypatch.setattr(settings, "MINERU_TASK_BASE_URL", "http://task.test/mineru")
        assert isinstance(get_parser_adapter(), MinerUTaskApiAdapter)

    def test_retired_hosted_backend_is_no_longer_registered(self):
        with pytest.raises(ParserAdapterError, match="不支持的 Parser 后端: mineru-api"):
            get_parser_adapter({"backend": "mineru-api"})

    def test_unknown_backend_rejected(self):
        with pytest.raises(ParserAdapterError):
            get_parser_adapter({"backend": "nope"})

    def test_reserved_local_backend_rejected_with_clear_message(self):
        with pytest.raises(ParserAdapterError, match="本地 MinerU 后端尚未接入"):
            get_parser_adapter({"backend": "hybrid-engine"})

    def test_interface_requires_parse(self):
        with pytest.raises(TypeError):
            ParserAdapter()


class TestTimeoutDefaults:
    def test_parse_params_timeout_matches_settings_default(self):
        """解析参数的 timeout_seconds 会盖过 Settings 默认（Task 适配器优先取参数），
        两者不一致时调小 Settings 在 Extract/Parse 路径上不生效。"""
        from config.settings import Settings
        from services.parse_service import build_parse_params

        settings_default = Settings.model_fields["MINERU_PARSE_TIMEOUT_SECONDS"].default
        assert build_parse_params()["timeout_seconds"] == settings_default


class TestParseWithRetry:
    """传输类错误有界重试；服务端已应答的业务错误不重试。"""

    class _FlakyParser:
        name = "flaky"

        def __init__(self, errors, result=None):
            self.errors = list(errors)
            self.result = result
            self.attempts = 0

        async def parse(self, file_path, params=None):
            self.attempts += 1
            if self.errors:
                raise self.errors.pop(0)
            return self.result

    def test_transport_errors_retryable_server_errors_not(self):
        assert is_retryable_parse_error(httpx.ConnectError("boom"))
        assert is_retryable_parse_error(httpx.ReadTimeout("read"))
        assert is_retryable_parse_error(TimeoutError())
        assert is_retryable_parse_error(OSError("io"))
        assert not is_retryable_parse_error(MinerUTaskApiError("解析失败"))
        assert not is_retryable_parse_error(ValueError("bad"))

    @pytest.mark.asyncio
    async def test_retries_transport_errors_then_succeeds(self):
        fast = parse_with_retry.retry_with(wait=wait_fixed(0))
        parser = self._FlakyParser([httpx.ConnectError("boom"), httpx.ReadTimeout("read")], result="ok")

        assert await fast(parser, "f.pdf") == "ok"
        assert parser.attempts == 3

    @pytest.mark.asyncio
    async def test_reraises_server_error_immediately(self):
        fast = parse_with_retry.retry_with(wait=wait_fixed(0))
        parser = self._FlakyParser([MinerUTaskApiError("文件格式不支持")])

        with pytest.raises(MinerUTaskApiError, match="文件格式不支持"):
            await fast(parser, "f.pdf")
        assert parser.attempts == 1

    @pytest.mark.asyncio
    async def test_reraises_after_budget_exhausted(self):
        fast = parse_with_retry.retry_with(wait=wait_fixed(0))
        parser = self._FlakyParser([httpx.ConnectError("down")] * 3)

        with pytest.raises(httpx.ConnectError):
            await fast(parser, "f.pdf")
        assert parser.attempts == 3
