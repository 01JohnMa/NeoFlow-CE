"""LLM 窄接口：一次调用返回正文与元信息（finish_reason / usage / model / refusal）。

- 真实 HTTP 次数由调用方控制：max_retries=0，不做隐式重试；
- usage 缺失时保持 None（不把真实 0 与缺失混为一谈）；
- 拒绝信号与正文类型在此分类，调用方不必把非 JSON 内容送进修复流程；
- timeout 由调用方按 Job 剩余 deadline 传入；
- 可被测试替换（extract_service 以模块级函数调用）。
"""

import asyncio
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

import httpx
from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AsyncOpenAI,
    InternalServerError,
    RateLimitError,
)

from config.settings import settings
from services import platform_model_client
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential


def is_retryable_transport_error(error: Exception) -> bool:
    if isinstance(error, platform_model_client.PlatformModelError):
        if error.reason in {
            platform_model_client.REASON_TIMEOUT,
            platform_model_client.REASON_UPSTREAM,
        }:
            return error.status is None or error.status >= 500 or error.status == 429
        return False
    if isinstance(
        error,
        (
            httpx.TimeoutException,
            httpx.NetworkError,
            httpx.RemoteProtocolError,
            APIConnectionError,
            APITimeoutError,
            RateLimitError,
            InternalServerError,
        ),
    ):
        return True
    if isinstance(error, APIStatusError):
        status_code = error.status_code
        return status_code in {408, 429} or (
            isinstance(status_code, int) and status_code >= 500
        )
    status_code = getattr(error, "status_code", None)
    return status_code in {408, 429} or (
        isinstance(status_code, int) and status_code >= 500
    )


@dataclass
class LLMResult:
    content: str
    finish_reason: Optional[str]
    model: Optional[str]
    input_tokens: Optional[int]
    output_tokens: Optional[int]
    request_id: Optional[str]
    refusal: Optional[str] = None
    content_invalid: bool = False
    reasoning_tokens: Optional[int] = None
    cached_input_tokens: Optional[int] = None
    tool_calls: Optional[List[Dict[str, Any]]] = None
    reasoning_content: Optional[str] = None


def _pick_int(usage: Dict[str, Any], *keys: str) -> Optional[int]:
    for key in keys:
        value = usage.get(key)
        if isinstance(value, int):
            return value
    return None


def _reasoning_tokens(usage: Dict[str, Any]) -> Optional[int]:
    """推理 token（output_tokens 的子集）；OpenAI 兼容原始 usage 与 LangChain
    usage_metadata 两种形状，供应商不报时为 None。"""
    details = usage.get("completion_tokens_details") or usage.get("output_token_details")
    if not isinstance(details, dict):
        return None
    return _pick_int(details, "reasoning_tokens", "reasoning")


def _cached_input_tokens(usage: Dict[str, Any]) -> Optional[int]:
    """命中前缀缓存的输入 token（input_tokens 的子集）；供应商不报时为 None。
    DeepSeek 直连报 prompt_cache_hit_tokens，OpenAI 兼容网关报 prompt_tokens_details.cached_tokens。"""
    hit = _pick_int(usage, "prompt_cache_hit_tokens")
    if hit is not None:
        return hit
    details = usage.get("prompt_tokens_details") or usage.get("input_token_details")
    if not isinstance(details, dict):
        return None
    return _pick_int(details, "cached_tokens", "cache_read")


def _extract_text(content: Any) -> tuple[str, bool]:
    if isinstance(content, str):
        return content, False
    if isinstance(content, list):
        parts: List[str] = []
        content_invalid = False
        for block in content:
            if isinstance(block, dict) and block.get("type") in {"text", "output_text"}:
                text = block.get("text")
                if isinstance(text, str):
                    parts.append(text)
                else:
                    content_invalid = True
            elif isinstance(block, str):
                parts.append(block)
            else:
                content_invalid = True
        joined = "".join(parts)
        return joined, content_invalid or not joined.strip()
    return "", True


def _is_qwen_model() -> bool:
    return "qwen" in settings.LLM_MODEL_ID.lower()


def thinking_budget_tokens(thinking: Optional[str], reasoning_effort: Optional[str]) -> int:
    """Qwen 思考限长预算；不生效返回 0。

    只有 ``EXTRACT_THINKING_BUDGET_TOKENS`` 大于 0、模型是 Qwen、且这次调用
    开了思考（``thinking="enabled"`` 或 ``reasoning_effort`` 非空）才生效。
    """
    if settings.EXTRACT_THINKING_BUDGET_TOKENS <= 0:
        return 0
    if not _is_qwen_model():
        return 0
    if thinking == "enabled" or reasoning_effort:
        return settings.EXTRACT_THINKING_BUDGET_TOKENS
    return 0


async def invoke_llm(
    messages: List[Dict[str, str]],
    *,
    json_mode: bool = True,
    max_output_tokens: Optional[int] = None,
    timeout: Optional[float] = None,
    logical_call_id: Optional[str] = None,
    temperature: Optional[float] = None,
    thinking: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
    thinking_budget: Optional[int] = None,
    tools: Optional[List[Dict[str, Any]]] = None,
) -> LLMResult:
    """调用一次模型；不隐藏失败、不重试。

    Relay 模式（平台部署）经 platform_model_client 走 AI Center Relay，归因
    由平台注入；本地 direct 模式用 OpenAI SDK 直连。``logical_call_id``
    是同一逻辑调用重试时的幂等标识（仅 Relay 路径使用）。``thinking``
    （"enabled"/"disabled"）非空时按 DeepSeek 约定传 ``thinking.type``；
    ``reasoning_effort``（minimal/low/medium/high）非空时按 OpenAI 约定透传。
    Qwen 模型（``LLM_MODEL_ID`` 含 qwen）改发
    ``chat_template_kwargs.enable_thinking``（只有开/关，无档位）。
    ``thinking_budget`` 大于 0 时，Qwen 且本次开思考的调用拆成两次：先
    限长思考，再把思考续写为答案；两次同属一次逻辑调用。
    ``tools`` 原样发出，模型的工具调用放在 ``LLMResult.tool_calls``；
    限长思考会把一次调用拆成两次，不能和它一起用。
    """
    if tools and thinking_budget:
        raise ValueError("tools 与 thinking_budget 不能同时使用")
    budget = (
        thinking_budget
        if thinking_budget
        and thinking_budget > 0
        and _is_qwen_model()
        and (thinking == "enabled" or reasoning_effort)
        else None
    )
    if budget:
        return await _invoke_with_thinking_budget(
            messages,
            budget=budget,
            json_mode=json_mode,
            max_output_tokens=max_output_tokens,
            timeout=timeout,
            logical_call_id=logical_call_id,
            temperature=temperature,
            thinking=thinking,
            reasoning_effort=reasoning_effort,
        )
    result, reasoning = await _invoke_once(
        messages,
        json_mode=json_mode,
        max_output_tokens=max_output_tokens,
        timeout=timeout,
        logical_call_id=logical_call_id,
        temperature=temperature,
        thinking=thinking,
        reasoning_effort=reasoning_effort,
        tools=tools,
    )
    # 工具循环要把每条 assistant 消息自己的思考原样回传（DeepSeek 思考模式 + tools）。
    result.reasoning_content = reasoning
    return result


async def _invoke_once(
    messages: List[Dict[str, str]],
    *,
    json_mode: bool,
    max_output_tokens: Optional[int],
    timeout: Optional[float],
    logical_call_id: Optional[str],
    temperature: Optional[float],
    thinking: Optional[str],
    reasoning_effort: Optional[str],
    continue_final_message: bool = False,
    tools: Optional[List[Dict[str, Any]]] = None,
) -> tuple[LLMResult, Optional[str]]:
    """One request on the configured transport; also returns the thinking text."""
    if platform_model_client.model_access_mode() == "relay":
        return await _invoke_via_relay(
            messages,
            json_mode=json_mode,
            max_output_tokens=max_output_tokens,
            timeout=timeout,
            logical_call_id=logical_call_id,
            temperature=temperature,
            thinking=thinking,
            reasoning_effort=reasoning_effort,
            continue_final_message=continue_final_message,
            tools=tools,
        )
    return await _invoke_direct(
        messages,
        json_mode=json_mode,
        max_output_tokens=max_output_tokens,
        timeout=timeout,
        temperature=temperature,
        thinking=thinking,
        reasoning_effort=reasoning_effort,
        continue_final_message=continue_final_message,
        tools=tools,
    )


async def _invoke_direct(
    messages: List[Dict[str, str]],
    *,
    json_mode: bool,
    max_output_tokens: Optional[int],
    timeout: Optional[float],
    temperature: Optional[float] = None,
    thinking: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
    continue_final_message: bool = False,
    tools: Optional[List[Dict[str, Any]]] = None,
) -> tuple[LLMResult, Optional[str]]:
    """Direct OpenAI-compatible call; returns the response and its thinking text."""
    connection = settings.llm_connection()
    client_kwargs: Dict[str, Any] = {**connection, "max_retries": 0}
    if timeout is not None:
        client_kwargs["timeout"] = timeout
    call_kwargs: Dict[str, Any] = {
        "model": settings.LLM_MODEL_ID,
        "messages": messages,
        "temperature": settings.LLM_TEMPERATURE if temperature is None else temperature,
    }
    extra_body = _extra_body(thinking=thinking, reasoning_effort=reasoning_effort)
    if continue_final_message:
        extra_body["continue_final_message"] = True
    if max_output_tokens:
        # DeepSeek requires the original max_tokens wire key; other hosts take max_completion_tokens.
        if urlsplit(connection["base_url"]).hostname == "api.deepseek.com":
            call_kwargs["max_tokens"] = max_output_tokens
        else:
            call_kwargs["max_completion_tokens"] = max_output_tokens
    if extra_body:
        call_kwargs["extra_body"] = extra_body
    if json_mode:
        call_kwargs["response_format"] = {"type": "json_object"}
    if tools:
        call_kwargs["tools"] = tools

    completion = await AsyncOpenAI(**client_kwargs).chat.completions.create(**call_kwargs)
    document = completion.model_dump()
    result = _result_from_document(document)
    raw_content = _choice_message(document).get("content")
    if isinstance(raw_content, list) and not result.refusal:
        for block in raw_content:
            if isinstance(block, dict) and block.get("type") == "refusal":
                result.refusal = str(block.get("refusal") or "模型拒绝返回内容")
                break
    return result, _reasoning_text(document)


def _result_from_document(document: Any) -> LLMResult:
    """OpenAI 兼容响应 → LLMResult；Relay 与直连共用。"""
    choices = document.get("choices") if isinstance(document, dict) else None
    choice = choices[0] if isinstance(choices, list) and choices else {}
    message = choice.get("message") if isinstance(choice, dict) else None
    raw_content = message.get("content") if isinstance(message, dict) else None
    content, content_invalid = _extract_text(raw_content)
    raw_tool_calls = message.get("tool_calls") if isinstance(message, dict) else None
    tool_calls = raw_tool_calls if isinstance(raw_tool_calls, list) and raw_tool_calls else None
    if tool_calls:
        # 工具调用本身即输出，正文为空不算无效。
        content_invalid = False
    usage = document.get("usage") if isinstance(document.get("usage"), dict) else {}
    refusal = message.get("refusal") if isinstance(message, dict) else None
    return LLMResult(
        content=content,
        finish_reason=str(choice.get("finish_reason")) if choice.get("finish_reason") else None,
        model=str(document.get("model")) if document.get("model") else None,
        input_tokens=_pick_int(usage, "prompt_tokens", "input_tokens"),
        output_tokens=_pick_int(usage, "completion_tokens", "output_tokens"),
        request_id=document.get("id"),
        refusal=str(refusal) if refusal else None,
        content_invalid=content_invalid,
        reasoning_tokens=_reasoning_tokens(usage),
        cached_input_tokens=_cached_input_tokens(usage),
        tool_calls=tool_calls,
    )


def _choice_message(document: Any) -> Dict[str, Any]:
    choices = document.get("choices") if isinstance(document, dict) else None
    choice = choices[0] if isinstance(choices, list) and choices else {}
    message = choice.get("message") if isinstance(choice, dict) else None
    return message if isinstance(message, dict) else {}


def _reasoning_text(document: Any) -> Optional[str]:
    """Thinking text as returned by the server; ``reasoning_content`` first, then ``reasoning``."""
    message = _choice_message(document)
    for key in ("reasoning_content", "reasoning"):
        value = message.get(key)
        if isinstance(value, str) and value:
            return value
    return None


# Qwen's documented closing line for a thinking block that hit the cap.
_THINKING_TRUNCATED_ENDING = (
    "\n\nConsidering the limited time by the user, I have to give the solution "
    "based on the thinking directly now.\n</think>\n\n"
)
_ANSWER_RESTART_ENDING = "\n</think>\n\n"


def _merge_thinking_results(first: LLMResult, second: LLMResult) -> LLMResult:
    """One logical call: answer metadata from the second request, usage from both."""
    output_tokens = (
        first.output_tokens + second.output_tokens
        if first.output_tokens is not None and second.output_tokens is not None
        else None
    )
    return LLMResult(
        content=second.content,
        finish_reason=second.finish_reason,
        model=second.model,
        input_tokens=first.input_tokens,
        output_tokens=output_tokens,
        request_id=second.request_id,
        refusal=second.refusal,
        content_invalid=second.content_invalid,
        # All output of the capped call is reasoning, including any answer prefix.
        reasoning_tokens=first.output_tokens,
        cached_input_tokens=first.cached_input_tokens,
    )


async def _invoke_with_thinking_budget(
    messages: List[Dict[str, str]],
    *,
    budget: int,
    json_mode: bool,
    max_output_tokens: Optional[int],
    timeout: Optional[float],
    logical_call_id: Optional[str],
    temperature: Optional[float],
    thinking: Optional[str],
    reasoning_effort: Optional[str],
) -> LLMResult:
    """Limit Qwen thinking to ``budget`` tokens, then continue the thinking into an answer.

    The two requests share one logical call: any failure propagates unchanged so
    the caller retries both together.
    """
    started = time.monotonic()

    async def send(conversation, *, suffix, output_cap, want_json, continuing, timeout_value):
        call_id = f"{logical_call_id}:{suffix}" if logical_call_id else None
        return await _invoke_once(
            conversation,
            json_mode=want_json,
            max_output_tokens=output_cap,
            timeout=timeout_value,
            logical_call_id=call_id,
            temperature=temperature,
            thinking=thinking,
            reasoning_effort=reasoning_effort,
            continue_final_message=continuing,
        )

    first, reasoning = await send(
        messages,
        suffix="think",
        output_cap=budget,
        want_json=False,
        continuing=False,
        timeout_value=timeout,
    )
    first.reasoning_content = reasoning
    if first.refusal:
        return first
    if first.finish_reason == "stop" and first.content.strip():
        return first
    if not reasoning:
        return first

    ended = first.content.strip()
    ending = _ANSWER_RESTART_ENDING if ended else _THINKING_TRUNCATED_ENDING
    if max_output_tokens is None:
        answer_cap = None
    else:
        spent = first.output_tokens if first.output_tokens is not None else budget
        answer_cap = max(1, max_output_tokens - spent)
    remaining = None
    if timeout is not None:
        remaining = timeout - (time.monotonic() - started)
        if remaining <= 0:
            raise asyncio.TimeoutError
    answer, _ = await send(
        [*messages, {"role": "assistant", "content": reasoning + ending}],
        suffix="answer",
        output_cap=answer_cap,
        want_json=json_mode,
        continuing=True,
        timeout_value=remaining,
    )
    # 两段式调用的思考跨两条响应，拼不回一条完整的 reasoning_content；合并结果留 None。
    return _merge_thinking_results(first, answer)


def resolve_thinking(value: str) -> tuple[Optional[str], Optional[str]]:
    """统一思考配置 → ``(thinking.type, reasoning_effort)``。

    ``disabled``/``enabled`` 走 DeepSeek 约定开关；``minimal``/``low``/
    ``medium``/``high`` 走 reasoning_effort 档位（DeepSeek 文档写明有效，
    2026-11-05 小输入实测 deepseek-flash 的 low 没有少于 high）；空/``auto`` 全不传。
    """
    normalized = (value or "").strip().lower()
    if normalized in ("", "auto"):
        return None, None
    if normalized in ("disabled", "enabled"):
        return normalized, None
    if normalized in ("minimal", "low", "medium", "high"):
        return None, normalized
    raise ValueError(f"未知思考配置: {value!r}")


def _extra_body(
    *, thinking: Optional[str], reasoning_effort: Optional[str]
) -> Dict[str, Any]:
    """非标准参数打包：DeepSeek ``thinking.type`` 与 OpenAI ``reasoning_effort``。

    Qwen 模型改发 ``chat_template_kwargs.enable_thinking``：disabled 关，
    enabled 或任意 reasoning_effort 开（Qwen 只有开关，无档位）。
    """
    if _is_qwen_model():
        if thinking == "disabled":
            return {"chat_template_kwargs": {"enable_thinking": False}}
        if thinking == "enabled" or reasoning_effort:
            return {"chat_template_kwargs": {"enable_thinking": True}}
        return {}
    extra: Dict[str, Any] = {}
    if thinking:
        extra["thinking"] = {"type": thinking}
    if reasoning_effort:
        extra["reasoning_effort"] = reasoning_effort
    return extra


async def _invoke_via_relay(
    messages: List[Dict[str, str]],
    *,
    json_mode: bool,
    max_output_tokens: Optional[int],
    timeout: Optional[float],
    logical_call_id: Optional[str],
    temperature: Optional[float] = None,
    thinking: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
    continue_final_message: bool = False,
    tools: Optional[List[Dict[str, Any]]] = None,
) -> tuple[LLMResult, Optional[str]]:
    """Relay 路径：OpenAI 兼容响应映射为 LLMResult，语义与直连一致。"""
    extra_body: Dict[str, Any] = {}
    if max_output_tokens:
        extra_body["max_tokens"] = max_output_tokens
    if temperature is not None:
        extra_body["temperature"] = temperature
    extra_body.update(_extra_body(thinking=thinking, reasoning_effort=reasoning_effort))
    if continue_final_message:
        extra_body["continue_final_message"] = True
    if tools:
        extra_body["tools"] = tools
    document = await platform_model_client.chat_completion(
        messages,
        json_mode=json_mode,
        timeout=timeout,
        logical_call_id=logical_call_id,
        extra_body=extra_body or None,
    )
    return _result_from_document(document), _reasoning_text(document)


@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=2, max=10),
    retry=retry_if_exception(is_retryable_transport_error),
    reraise=True,
)
async def invoke_llm_with_retry(prompt: str) -> str:
    """单 prompt JSON 调用并返回正文文本；传输类错误在 3 次预算内重试。

    供 classify/split 等以 ``Callable[[str], Awaitable[str]]`` 为接缝的能力
    注入使用（relay/direct 切换由 invoke_llm 统一处理）。
    """
    result = await invoke_llm(
        [{"role": "user", "content": prompt}],
        json_mode=True,
        timeout=min(120.0, float(settings.EXTRACT_TIMEOUT_SECONDS)),
    )
    return result.content
