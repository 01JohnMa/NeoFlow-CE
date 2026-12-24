"""结构化输出：经 services.llm_invoke.invoke_llm 生成并校验 pydantic 模型。

- system 消息写明只输出一个合法 JSON 对象与目标 JSON Schema，user 消息是任务输入；
- 空内容、非 JSON 对象或校验失败时把原因追加为 user 消息重试，总共最多 3 次；
- 拒绝与截断直接报错，不重试；invoke_llm 的传输错误原样抛出。
"""

import json
from typing import TypeVar

from pydantic import BaseModel, ValidationError

from config.settings import settings
from services.json_cleaner import parse_llm_json
from services.llm_invoke import invoke_llm, resolve_thinking

__all__ = ["generate_structured"]

T = TypeVar("T", bound=BaseModel)

_MAX_ATTEMPTS = 3


def _build_messages(
    instructions: str,
    prompt: str,
    output_type: type[BaseModel],
) -> list[dict[str, str]]:
    schema = json.dumps(output_type.model_json_schema(), ensure_ascii=False)
    system_content = (
        f"{instructions}\n\n"
        "请只输出一个合法 JSON 对象，不要输出 Markdown、代码块或解释文字。\n"
        "输出必须能被 json.loads 解析，并且符合下面的 JSON Schema。\n"
        f"JSON Schema:\n{schema}"
    )
    return [
        {"role": "system", "content": system_content},
        {"role": "user", "content": prompt},
    ]


def _parse_output(content: str, output_type: type[T]) -> T:
    if not content.strip():
        raise ValueError("上一次输出为空")
    parsed = parse_llm_json(content)
    if (
        isinstance(parsed, dict)
        and set(parsed) == {"raw_response"}
        and parsed["raw_response"] == content.strip()
    ):
        raise ValueError("模型未返回合法 JSON 对象")
    if not isinstance(parsed, dict):
        raise ValueError("模型未返回合法 JSON 对象")
    try:
        return output_type.model_validate(parsed)
    except ValidationError as exc:
        raise ValueError(f"输出不符合目标 JSON Schema: {exc}") from exc


async def generate_structured(
    *,
    instructions: str,
    prompt: str,
    output_type: type[T],
) -> T:
    """按 instructions 与 output_type 的 JSON Schema 让模型输出并解析为 pydantic 模型。"""
    messages = _build_messages(instructions, prompt, output_type)
    thinking, reasoning_effort = resolve_thinking(settings.EXTRACT_THINKING)
    timeout = min(120.0, float(settings.EXTRACT_TIMEOUT_SECONDS))

    for attempt in range(_MAX_ATTEMPTS):
        result = await invoke_llm(
            messages,
            json_mode=True,
            max_output_tokens=settings.LLM_MAX_OUTPUT_TOKENS,
            timeout=timeout,
            thinking=thinking,
            reasoning_effort=reasoning_effort,
        )
        if result.refusal:
            raise ValueError(f"模型拒绝返回内容: {result.refusal}")
        if result.finish_reason == "length":
            raise ValueError(
                "模型 JSON 输出被 max_tokens 截断，请提高 LLM_MAX_OUTPUT_TOKENS 或收窄输出 schema"
            )
        try:
            return _parse_output(result.content, output_type)
        except ValueError as exc:
            if attempt + 1 >= _MAX_ATTEMPTS:
                raise
            messages = [
                *messages,
                {
                    "role": "user",
                    "content": (
                        f"上一次输出无法作为目标 JSON 使用，原因：{exc}。\n"
                        "请重新只输出一个合法 JSON 对象。"
                    ),
                },
            ]
