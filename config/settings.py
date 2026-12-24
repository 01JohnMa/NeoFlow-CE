"""应用配置管理"""

import os

from pydantic_settings import BaseSettings, SettingsConfigDict
from typing import List, Literal


class Settings(BaseSettings):
    """应用配置类"""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    APP_NAME: str = "NeoFlow"
    DEBUG: bool = True
    HOST: str = "0.0.0.0"
    PORT: int = 8080

    JWT_ALGORITHM: str = "HS256"
    SUPABASE_URL: str = "http://localhost:8000"
    SUPABASE_ANON_KEY: str = ""
    SUPABASE_SERVICE_ROLE_KEY: str = ""
    # GoTrue 签发的 JWT 密钥（与 supabase/docker-compose.yml 的 JWT_SECRET 一致）。
    # 留空时 API 拒绝所有 Bearer token（fail closed）。
    JWT_SECRET: str = ""
    # Supabase 云项目 JWKS 地址（如 https://<project>.supabase.co/auth/v1/.well-known/jwks.json）。
    # 配置后支持 ES256/RS256 非对称 token；与 JWT_SECRET 按 token alg 自动选择。
    JWKS_URL: str = ""

    LLM_MODEL_ID: str = "deepseek-flash"
    LLM_API_KEY: str = ""
    LLM_BASE_URL: str = "https://api.deepseek.com"
    LLM_TEMPERATURE: float = 0.5
    EXTRACT_TEMPERATURE: float = 0.0
    # 抽取调用的思考控制(统一入口,resolve_thinking 映射到两种协议约定):
    # disabled/enabled → DeepSeek thinking.type 开关;minimal/low/medium/high →
    # reasoning_effort 档位(DeepSeek 文档写明有效,实测 low 没有少于 high);
    # 空/auto → 全不传。DeepSeek 思考模式默认开且忽略 temperature,
    # 关掉后 EXTRACT_TEMPERATURE 才生效。
    EXTRACT_THINKING: str = "disabled"
    # 第一遍可调用检索工具；只用于 Agentic 档（source_page_routed / agentic_source_page_routed）；
    # 与思考开关无关；默认开（ADR-0040）。
    EXTRACT_AGENT_TOOLS: bool = True
    # ADR-0045 Agentic 预算，只有 source_page_routed 有：整份原文也保留共享
    # agent loop，限 3 轮工具、8 次调用和 200,000 input+output token。默认开。
    # 预算只停工具循环。Normal 和 Agentic Plus 保持 ADR-0040 路径，没有这条预算。
    EXTRACT_AGENTIC_BUDGET_ENABLED: bool = True
    # Agentic 的思考快照默认值：disabled；空则沿用 ADR-0040 的 enabled。
    # 只作用于 source_page_routed；Normal 仍跟 EXTRACT_THINKING，Agentic Plus 仍 enabled。
    EXTRACT_AGENTIC_THINKING: str = "disabled"
    # 每次模型调用逐条写入独立 result 行（sample_key=extract_trace），不占 engine 的 16KB 预算。
    EXTRACT_TRACE_ENABLED: bool = True
    # 可选 OTLP/HTTP JSON 导出到 node1 自托管 Langfuse。ENDPOINT 是完整 traces URL
    # （…/api/public/otel/v1/traces）；endpoint/project/secret 都配置才导出，否则只写
    # canonical result 行。
    EXTRACT_TRACE_OTEL_ENDPOINT: str = ""
    EXTRACT_TRACE_OTEL_PROJECT_ID: str = ""
    EXTRACT_TRACE_OTEL_SECRET_KEY: str = ""
    EXTRACT_TRACE_OTEL_TIMEOUT_SECONDS: float = 5.0
    # Qwen 思考限长（token，推理计入）：第一次只思考到该上限，第二次把思考续写为答案。
    # 0 = 不限长（一次调用，行为与未配置完全一致）；仅 Qwen 且本次开思考时生效。
    EXTRACT_THINKING_BUDGET_TOKENS: int = 0
    EXTRACT_CONTEXT_POLICY: Literal["task-context-v2"] = "task-context-v2"
    LITELLM_BASE_URL: str = ""
    LITELLM_API_KEY: str = ""
    AI_CENTER_MODEL_GATEWAY_URL_TEMPLATE: str = ""
    AI_CENTER_RUNTIME_CREDENTIAL: str = ""
    AI_CENTER_MODEL_OPERATIONS: str = ""
    # 内部版网关共享密钥。留空时不校验 x-ai-center-*（社区版 / 专业版：
    # 公开入口清空这些头，api 不发布宿主端口）。非空时，带这些头的请求必须
    # 带上匹配的网关签名，否则 401。与 Relay 凭据不是同一把密钥。
    AI_CENTER_GATEWAY_SHARED_SECRET: str = ""
    # 仅本地开发/测试显式开启 direct（平台从不注入，ai-center.yaml 不声明）。
    NEOFLOW_LLM_MODE: str = ""

    # 平台注入的 AI_CENTER_DATA_DIR 跨版本保留；本地开发没有时用当前目录。
    UPLOAD_FOLDER: str = os.path.join(os.environ.get("AI_CENTER_DATA_DIR", "."), "uploads")
    MAX_FILE_SIZE: int = 20971520
    MAX_MERGED_FILE_SIZE: int = 52428800
    # Parse/Extract 的 file_url 入参只允许下载这些主机（逗号分隔，按主机名精确匹配）；
    # 空=关闭 file_url，* = 不限主机
    FILE_URL_ALLOWED_HOSTS: str = ""

    LOG_LEVEL: str = "INFO"
    LOG_FILE: str = "./logs/app.log"

    CORS_ORIGINS: str = "http://localhost:3000,http://localhost:3001,http://localhost:8080"

    # worker 进程内并发认领循环数;认领原子性由 claim_next_processing_job 的
    # 数据库侧抢锁保证,多循环不会重复消费同一任务。2026-10-30 定为 4:
    # 对齐 mineru.net 托管 API 实测有效并发(提交不限、并行解析≈4,更高纯排队)。
    DOC_WORKER_CONCURRENCY: int = 4
    # 仅作运维健康评估阈值(活跃任务数超过其 2/3 倍触发扩容建议),不控制执行并发。
    DOC_PROCESS_MAX_CONCURRENCY: int = 2
    DOC_WORKER_POLL_INTERVAL_SECONDS: float = 2.0
    # 认领多久没续租即可被别的 Worker 重领。由心跳间隔（阈值/3，下限 30 秒）决定，与任务时长无关；
    # 须明显小于 EXTRACT_TIMEOUT_SECONDS，否则被重启打断的任务领回来时已过期。
    DOC_WORKER_STALE_LOCK_SECONDS: int = 120
    DOC_WORKER_ID: str = ""

    PARSE_POLICY_VERSION: str = "parse-policy-1"
    PARSE_MAX_FILES_PER_REQUEST: int = 50
    PARSE_MAX_ACTIVE_JOBS_PER_TENANT: int = 30
    PARSE_MAX_TARGET_PAGES: int = 500
    # 水印自动识别阈值：同文本在全文出现 >= 该次数即视为水印（未指定关键词时生效）
    PARSE_WATERMARK_REPEAT_THRESHOLD: int = 3

    EXTRACT_MAX_ATTEMPTS: int = 2
    EXTRACT_MAX_REQUESTS_PER_JOB: int = 200
    EXTRACT_TIMEOUT_SECONDS: int = 900
    LLM_CONTEXT_WINDOW_TOKENS: int = 256000
    LLM_MAX_OUTPUT_TOKENS: int = 8000
    # 思考调用的输出上限，同时是上下文预算里的输出预留（ADR-0018）。推理 token 计入上限，
    # 取 DeepSeek 思考模式的默认 max_tokens（64K）；20000 时整份方案抽取实测会顶满截断。
    EXTRACT_OUTPUT_RESERVE_TOKENS: int = 65536
    EXTRACT_MIN_SOURCE_BUDGET_TOKENS: int = 20000
    EXTRACT_UNIT_CONCURRENCY: int = 4

    SOURCE_PAGE_MIN_TEXT_CHARS: int = 40

    DEFAULT_PARSER_BACKEND: str = "mineru-task-api"
    MINERU_TASK_API_KEY: str = ""
    MINERU_TASK_BASE_URL: str = ""
    MINERU_TASK_TIER: str = "standard"
    MINERU_POLL_INTERVAL_SECONDS: float = 1.0
    MINERU_PARSE_TIMEOUT_SECONDS: int = 300
    # 解析超时随页数放大：min(MAX, max(冻结的 timeout_seconds, 页数 × 每页秒数))，不改快照。
    MINERU_PARSE_SECONDS_PER_PAGE: int = 5
    MINERU_PARSE_TIMEOUT_MAX_SECONDS: int = 900

    def llm_connection(self) -> dict[str, str]:
        """平台注入的 LITELLM 对是原子优先级;否则回落本地直连 LLM_*。"""
        url, key = self.LITELLM_BASE_URL.strip(), self.LITELLM_API_KEY.strip()
        if bool(url) != bool(key):
            raise ValueError("LITELLM_BASE_URL and LITELLM_API_KEY must be configured together")
        if url:
            return {"base_url": url, "api_key": key}
        return {"base_url": self.LLM_BASE_URL, "api_key": self.LLM_API_KEY}

    @property
    def cors_origins_list(self) -> List[str]:
        return [origin.strip() for origin in self.CORS_ORIGINS.split(",")]

settings = Settings()
