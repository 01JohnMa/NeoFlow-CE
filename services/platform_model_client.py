"""NeoFlow 唯一的平台模型入口：经 AI Center Model Gateway Relay。

Relay 合同与传输实现由 PyPI 的 ``ai_center_runtime`` 包承载；本模块只保留
NeoFlow 的业务默认值（模型名、温度、超时、模式开关名 ``NEOFLOW_LLM_MODE``）
和既有对外签名。

双发行档（ADR-0014）：``ai-center-runtime`` 是**可选依赖**——企业网关版镜像
（Dockerfile ARG FLAVOR=enterprise）安装它走 Relay；开放模型版镜像（FLAVOR=open）
不装，本模块自动降级：模式判定只剩 ``direct``/``unconfigured``，Relay 调用
显式报 ``MODEL_CAPABILITY_UNAVAILABLE``，绝不因 ImportError 崩溃。合同规则、白名单
fail closed、错误映射、logical_call_id 生成全部由 SDK 唯一实现，平台侧
合同变更只需同步 vendored 包，不改本文件。

行为约定：

- Relay 模式（模板+凭据齐备）是平台唯一模式：chat 经
  Relay 发出，归因（schema v2、session id、traceparent）由平台注入；
- 未配置时 fail closed：任何模型调用返回 ``MODEL_CAPABILITY_UNAVAILABLE``，
  绝不回退直连 LiteLLM；
- 本地 direct 模式必须显式 ``NEOFLOW_LLM_MODE=direct``，仅供开发/测试，
  不得进入平台部署（平台从不注入该变量，ai-center.yaml 也不声明它）；
- invocation 通过 :func:`bind_platform_invocation` 在 Job 执行期间绑定；
  Relay 模式下没有绑定的模型调用直接失败（模型归因不可缺）；
- ``logical_call_id`` 承载稳定的逻辑调用标识（经 x-request-id 透传），
  同一逻辑调用的重试必须复用同一 id，避免重复记账。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

try:
    from ai_center_runtime.relay import (
        GATEWAY_URL_TEMPLATE_ENV,
        LLM_MODE_ENV,
        MODEL_OPERATIONS_ENV,
        RUNTIME_CREDENTIAL_ENV,
        AsyncPlatformModelClient,
        InvocationBinding,
        PlatformModelError,
        bind_invocation,
    )
    from ai_center_runtime.relay import current_invocation_id as _sdk_current_invocation_id
    from ai_center_runtime.relay import model_access_mode as _sdk_model_access_mode
    from ai_center_runtime.relay import relay_base_url
    from ai_center_runtime.relay import allowed_operations as _sdk_allowed_operations

    SDK_AVAILABLE = True
except ImportError:
    SDK_AVAILABLE = False

    GATEWAY_URL_TEMPLATE_ENV = "AI_CENTER_MODEL_GATEWAY_URL_TEMPLATE"
    LLM_MODE_ENV = "NEOFLOW_LLM_MODE"
    MODEL_OPERATIONS_ENV = "AI_CENTER_MODEL_OPERATIONS"
    RUNTIME_CREDENTIAL_ENV = "AI_CENTER_RUNTIME_CREDENTIAL"

    class PlatformModelError(RuntimeError):
        """降级异常:与 SDK 同形(reason/message/status),消费方 catch 语义不变。"""

        def __init__(self, reason: str, message: str = "", status: Optional[int] = None) -> None:
            super().__init__(message)
            self.reason = reason
            self.message = message
            self.status = status

    class InvocationBinding:
        def restore(self) -> None:
            return None

        def __enter__(self) -> "InvocationBinding":
            return self

        def __exit__(self, *exc_info: Any) -> bool:
            return False

    def bind_invocation(invocation_id: Optional[str]) -> InvocationBinding:
        return InvocationBinding()

    def _sdk_current_invocation_id() -> Optional[str]:
        return None

    def _sdk_model_access_mode(env: Dict[str, str]) -> str:
        return "direct" if str(env.get(LLM_MODE_ENV, "")).strip().lower() == "direct" else "unconfigured"

    def _sdk_allowed_operations(env: Dict[str, str]) -> List[str]:
        return []

    def relay_base_url(template: str, invocation_id: str) -> str:  # pragma: no cover - relay 不可达
        raise PlatformModelError(
            "MODEL_CAPABILITY_UNAVAILABLE",
            "ai-center-runtime 未安装(开放版镜像),Relay 不可用",
        )

    AsyncPlatformModelClient = None

from config.settings import Settings, settings

REASON_UNAVAILABLE = "MODEL_CAPABILITY_UNAVAILABLE"
REASON_INVOCATION_MISSING = "MODEL_INVOCATION_MISSING"
REASON_ACCESS_EXPIRED = "MODEL_ACCESS_EXPIRED"
REASON_TIMEOUT = "MODEL_TIMEOUT"
REASON_UPSTREAM = "MODEL_UPSTREAM_ERROR"

_UNCONFIGURED_MESSAGE = (
    "平台模型访问未配置 Relay（AI Center 模板/凭据缺失），且未启用本地 direct 模式"
)


def _effective(config: Optional[Settings] = None) -> Settings:
    return config if config is not None else settings


def _sdk_env(config: Settings) -> Dict[str, str]:
    return {
        GATEWAY_URL_TEMPLATE_ENV: config.AI_CENTER_MODEL_GATEWAY_URL_TEMPLATE,
        RUNTIME_CREDENTIAL_ENV: config.AI_CENTER_RUNTIME_CREDENTIAL,
        MODEL_OPERATIONS_ENV: config.AI_CENTER_MODEL_OPERATIONS,
        LLM_MODE_ENV: config.NEOFLOW_LLM_MODE,
    }


def model_access_mode(config: Optional[Settings] = None) -> str:
    """``relay`` / ``direct`` / ``unconfigured``；绝不猜测或回退。

    ``config`` 允许调用方（如 health 检查）传入显式 Settings 实例；
    默认使用进程级 settings 单例。
    """
    return _sdk_model_access_mode(_sdk_env(_effective(config)))


def bind_platform_invocation(invocation_id: Optional[str]) -> InvocationBinding:
    """绑定当前异步任务的平台父 Invocation 引用。"""
    return bind_invocation(invocation_id)


def restore_platform_invocation(binding: InvocationBinding) -> None:
    binding.restore()


def current_invocation_id() -> Optional[str]:
    return _sdk_current_invocation_id()


def _client(config: Settings) -> AsyncPlatformModelClient:
    return AsyncPlatformModelClient(
        template=config.AI_CENTER_MODEL_GATEWAY_URL_TEMPLATE,
        credential=config.AI_CENTER_RUNTIME_CREDENTIAL,
        operations=_sdk_allowed_operations(_sdk_env(config)),
        timeout=min(120.0, float(config.EXTRACT_TIMEOUT_SECONDS)),
    )


def _require_relay_mode(config: Settings) -> None:
    if model_access_mode(config) != "relay":
        raise PlatformModelError(REASON_UNAVAILABLE, _UNCONFIGURED_MESSAGE)


async def chat_completion(
    messages: Sequence[Dict[str, Any]],
    *,
    model: Optional[str] = None,
    temperature: Optional[float] = None,
    json_mode: bool = False,
    timeout: Optional[float] = None,
    logical_call_id: Optional[str] = None,
    extra_body: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """一次 Chat 调用，返回 OpenAI chat/completions 响应 JSON（dict）。"""
    config = _effective()
    _require_relay_mode(config)
    async with _client(config) as client:
        return await client.chat_completion(
            messages,
            model=model or config.LLM_MODEL_ID,
            temperature=config.LLM_TEMPERATURE if temperature is None else temperature,
            json_mode=json_mode,
            timeout=timeout,
            logical_call_id=logical_call_id,
            extra_body=extra_body,
        )
