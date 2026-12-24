"""ParserAdapter 接口 - 所有解析后端实现同一 ParseResult 契约。

当前接入自部署 MinerU Tasks API（mineru-task-api）。
本地 4090 的 MinerU hybrid-engine / hybrid-http-client 作为后续后端：
只需注册新的 adapter 工厂，下游继续只认 ParseResult。

后端通过 Configuration definition.parse.backend 选择，
未注册的后端给出明确错误，不做静默降级。
"""

from abc import ABC, abstractmethod
from typing import Any, Awaitable, Callable, Dict, Optional

import httpx
from config.settings import settings
from loguru import logger
from tenacity import RetryCallState, retry, retry_if_exception, stop_after_attempt, wait_exponential

from services.parse_result import ParseResult

DEFAULT_PARSER_BACKEND = settings.DEFAULT_PARSER_BACKEND

RESERVED_LOCAL_BACKENDS = ("mineru-local", "hybrid-engine", "hybrid-http-client")


class ParserAdapterError(Exception):
    pass


class ParserAdapter(ABC):

    name: str = "parser"

    @abstractmethod
    async def parse(
        self,
        file_path: str,
        params: Optional[Dict[str, Any]] = None,
    ) -> ParseResult:
        raise NotImplementedError


_ADAPTER_FACTORIES: Dict[str, Callable[[], ParserAdapter]] = {}


def register_parser_adapter(backend: str, factory: Callable[[], ParserAdapter]) -> None:
    _ADAPTER_FACTORIES[backend] = factory


def _mineru_task_factory() -> ParserAdapter:
    from services.mineru_task_adapter import MinerUTaskApiAdapter
    return MinerUTaskApiAdapter()


register_parser_adapter("mineru-task-api", _mineru_task_factory)


def get_parser_adapter(params: Optional[Dict[str, Any]] = None) -> ParserAdapter:
    backend = str((params or {}).get("backend") or DEFAULT_PARSER_BACKEND)
    if backend in RESERVED_LOCAL_BACKENDS:
        raise ParserAdapterError(
            f"本地 MinerU 后端尚未接入: {backend}（当前走 mineru-task-api）"
        )

    factory = _ADAPTER_FACTORIES.get(backend)
    if factory is None:
        raise ParserAdapterError(f"不支持的 Parser 后端: {backend}")
    return factory()


def is_retryable_parse_error(error: Exception) -> bool:
    """传输类错误（超时/断连/协议中断/本机 IO）可重试；服务端已应答的业务错误不重试。"""
    return isinstance(
        error,
        (
            httpx.TimeoutException,
            httpx.NetworkError,
            httpx.RemoteProtocolError,
            TimeoutError,
            OSError,
        ),
    )


def _log_parse_retry(retry_state: "RetryCallState") -> None:
    error = retry_state.outcome.exception() if retry_state.outcome else None
    logger.warning(
        f"解析传输类错误，退避后重试（第 {retry_state.attempt_number} 次已失败）: {error!r}"
    )


@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=2, max=10),
    retry=retry_if_exception(is_retryable_parse_error),
    before_sleep=_log_parse_retry,
    reraise=True,
)
async def parse_with_retry(
    parser: ParserAdapter,
    file_path: str,
    params: Optional[Dict[str, Any]] = None,
    *,
    before_attempt: Optional[Callable[[], Awaitable[None]]] = None,
) -> ParseResult:
    """与 invoke_llm 同款的有界重试：传输类错误 3 次预算、指数退避、耗尽后原样抛出。

    txt 按物理格式分流到直读解析（text-parse），不论 backend 都不经过远端解析后端。
    """
    if before_attempt is not None:
        await before_attempt()
    from services.text_parse import TextParseAdapter, is_text_file

    if is_text_file(file_path):
        return await TextParseAdapter().parse(file_path, params)
    return await parser.parse(file_path, params)
