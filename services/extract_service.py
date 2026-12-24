"""Extract handler：绑定 ParseResult → 单元执行 → 组装 → 认领感知原子交卷。

本轮（#32 v3.1 / ADR-0009）：
- target：per_doc（整文单实例）、per_page（逐页单实例，结果按页序数组）；
  per_table_row 明确拒绝；
- 全文装得下时整文直抽，超预算由 task-context 按字段选取原文；选后仍超上下文明确失败，不截断、不做分块；
- 只执行 task-context-v2；冻结快照缺 context_policy（legacy）或为 task-context-v1 的
  Job 以 context_policy_retired 失败，不执行；
- 严格校验（JSON Schema 子集）失败最多修复一次；请求预算由单元执行器计数；
- 绑定写一次（写进 Job 的 parse_result_id），重试只读绑定；
- 心跳覆盖绑定→交卷确认，失锁即停；成功交卷响应丢失时回读/重试，绝不盲目标失败；
- 所有失败路径走认领感知交卷。
"""

import asyncio
import json
import re
import sys
import time
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional, Tuple

from loguru import logger

from services.jobs import (
    commit_extract_parse_result,
    commit_extract_job,  # noqa: F401 - module-level patch point; resolved by name through the job store
    consume_extract_request,
    ensure_extract_budget,
    get_job,
    renew_job_claim,  # noqa: F401 - module-level patch point; resolved by name through the job store
)
from config.settings import settings
from services.jobs import (
    Claim,
    CommitStatus,
    JobExecution,
    await_with_deadline,
    ensure_execution_window,
    ensure_extract_strategy_profile,
    remaining_seconds,
)
from services.extract_prompt import (
    DETAIL_POLICY_VERSION,
    REVIEW_FIELD_OMITTED,
    StrictJSONError,
    VERBATIM_COPY_TEXT,
    build_extract_messages,
    build_repair_messages,
    close_member_marker,
    estimate_tokens,
    fits_context,
    json_in_text,
    remaining_context_tokens,
    strict_json_loads,
)
from services.extract_provenance import execution_profile, fingerprint
from services.extract_repair import FieldRepairError, field_repair_plan, merge_field_repair, task_review_schema
from services.extract_schema import apply_null_policy, check_schema, schema_hash, validate_value
from services.evidence import (
    split_task_draft, split_task_member_sources, verify_task_evidence,
    project_task_evidence, compact_task_evidence, locate_task_value, task_date_precision, task_review_issues,
    task_suspect_causes, task_value_issues, emptied_task_fields, task_member_to_remove,
    locate_task_evidence, catalog_key_columns, catalog_key_leaves, catalog_member_path,
    catalog_derived_paths, catalog_derived_leaves,
)
from services.parse_result import PAGE_DECORATION_BLOCK_TYPES
from services.source_rows import group_rows, render_rows
from services.verbatim_range import RangeBlock, RangeSource
from services.verbatim_slicer import VerbatimSliceError, slice_verbatim
from services.verbatim_slicer import project_table_html
from services.verbatim_snap import SourceText
from services.llm_invoke import (
    LLMResult,
    invoke_llm,
    is_retryable_transport_error,
    resolve_thinking,
    thinking_budget_tokens,
)
from services.parse_service import (
    annotate_parse_provenance,
    apply_parse_postprocess,
    build_parse_params,
)
from services.parser_adapter import get_parser_adapter, parse_with_retry
from services.source_page_agent import (
    PageAgentError,
    choose_source_pages,
    readable_source_text,
)
from services.source_page_index import (
    SourcePage,
    SourcePageIndexError,
    compact_page_ranges,
    read_source_pages,
)
from services.source_tools import (
    AGENT_ANSWER_NOW,
    AGENT_CATALOG_SEEN,
    AGENT_LOOKUP_FIRST,
    AGENT_READ_SOURCE,
    AGENT_RULES_SELECTED,
    AGENT_RULES_WHOLE,
    CATALOG_RULES,
    CATALOG_RULES_HEAD,
    CATALOG_RULES_TAIL,
    CATALOG_DERIVED_RULES,
    SOURCE_TOOLS_VERSION,
    SourceWorkspace,
)
from services.extraction.agentic_budget import (
    AgenticBudget,
    agentic_budget_exhausted,
    agentic_budget_for_strategy,
    agentic_budget_usage,
)
from services.extraction.profile import StrategyProfileError, resolve_strategy_profile
from services.extraction.stages import LONG_LIST_PLAN
from services.extraction.trace import RunTrace
from services.result_service import result_service
from services.supabase_service import supabase_service
from services.extract_trace import build_tool_call_trace, store_extract_trace

EXTRACT_CAPABILITY = "extract"
SPEC_VERSION = "1"
SUPPORTED_TARGETS = ("per_doc", "per_page")
FULL_DOCUMENT_STRATEGY = "full_document"
SOURCE_PAGE_ROUTED_STRATEGY = "source_page_routed"
AGENTIC_SOURCE_PAGE_ROUTED_STRATEGY = "agentic_source_page_routed"
SUPPORTED_STRATEGIES = (
    FULL_DOCUMENT_STRATEGY,
    SOURCE_PAGE_ROUTED_STRATEGY,
    AGENTIC_SOURCE_PAGE_ROUTED_STRATEGY,
)
# ADR-0040: the Agentic strategies' base default is thinking on (ADR-0045 overrides Agentic to disabled);
# Normal follows EXTRACT_THINKING.
STRATEGY_THINKING = {
    SOURCE_PAGE_ROUTED_STRATEGY: "enabled",
    AGENTIC_SOURCE_PAGE_ROUTED_STRATEGY: "enabled",
}
MAX_REQUESTS_PER_UNIT = 3
ENGINE_MAX_BYTES = 16384
# Evidence grows with the number of fields, runtime metadata does not; keep the two limits apart.
EVIDENCE_MAX_BYTES = 1_048_576
ENGINE_MAX_CALLS = 20
EXTRACT_SAMPLE_KEY = "extract"
TASK_CONTEXT_POLICY = "task-context-v2"
# 第一遍工具循环：最多 6 轮工具调用；选页时为工具结果预留 24000 token（两次 read 的默认预算）。
AGENT_MAX_TOOL_TURNS = 6
AGENT_TOOL_RESERVE_TOKENS = 24000
# ADR-0043：调用方目录的受理与快照校验上限。
CATALOG_MIN_RECORDS = 1
CATALOG_MAX_RECORDS = 20000
CATALOG_MAX_BYTES = 4 * 1024 * 1024

class ExtractFailure(Exception):
    """可解释的执行失败（reason 进 Job error，不发正式结果）。"""

    def __init__(self, reason: str, message: str = ""):
        super().__init__(f"{reason}: {message}" if message else reason)
        self.reason = reason
        self.message = message


def _quota_exhausted(error: Exception) -> bool:
    return isinstance(error, ExtractFailure) and error.reason in {
        "budget_requests_exhausted", "budget_exhausted",
    }


def _fatal_control_failure(error: ExtractFailure) -> bool:
    return error.reason in {"claim_lost", "deadline_exceeded"} or (
        error.reason.startswith("budget_") and not _quota_exhausted(error))


async def _within_extract_deadline(awaitable, deadline, stage: str):
    try:
        return await _await_with_deadline(awaitable, deadline)
    except asyncio.TimeoutError as exc:
        # A provider's own TimeoutError before the job deadline is recoverable.
        if deadline is not None and _remaining_seconds(deadline) <= 0:
            raise ExtractFailure("deadline_exceeded", stage) from exc
        raise


async def _parse_for_extract(file_path, params, request_gate, deadline, stage: str):
    async def before_attempt():
        if request_gate is not None:
            try:
                await request_gate(stage)
            except ExtractFailure:
                raise
            except Exception as exc:
                raise ExtractFailure("budget_check_failed", type(exc).__name__) from exc

    return await _within_extract_deadline(
        parse_with_retry(get_parser_adapter(params), file_path, params,
                         before_attempt=before_attempt), deadline, stage)


def build_execution_spec(definition: Optional[Dict[str, Any]], cite_sources: bool = True,
                         catalog: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """构造执行快照：原样保留 target/data_schema 的存在性与取值。

    显式提供的非法值（如 data_schema=[]、target=""）必须被下游校验拒绝，
    不能被快照层悄悄替换成默认值。cite_sources 只在关闭时写入快照，
    catalog 只在提供时写入快照（ADR-0043）；默认快照与之前逐字相同。
    """
    definition = definition if isinstance(definition, dict) else {}
    effective_params = {
        key: definition[key]
        for key in ("target", "data_schema", "extraction_strategy")
        if key in definition
    }
    parse_params = build_parse_params(configuration={"draft_definition": definition})
    effective_params["context_policy"] = TASK_CONTEXT_POLICY
    strategy = effective_params.get("extraction_strategy")
    effective_params["thinking"] = _snapshot_thinking(strategy)
    if cite_sources is False:
        effective_params["cite_sources"] = False
    if catalog is not None:
        effective_params["catalog"] = catalog
    effective_params["parse"] = parse_params
    profile = resolve_strategy_profile({"effective_params": effective_params}).envelope()
    return {
        "capability": EXTRACT_CAPABILITY,
        "spec_version": SPEC_VERSION,
        "strategy_profile": profile,
        "effective_params": effective_params,
    }


def published_parse_profile_spec(revision_id: str, spec: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Runtime parser metadata only; the pinned Revision remains schema authority."""
    params = spec.get("effective_params") or {}
    profile = params.get("parse")
    task_context = params.get("context_policy") == TASK_CONTEXT_POLICY
    if not isinstance(profile, dict) or (profile.get("backend") != "mineru-task-api" and not task_context):
        return None
    envelope = {"capability": EXTRACT_CAPABILITY, "spec_version": SPEC_VERSION,
                "kind": "revision_parse_profile", "revision_id": str(revision_id),
                "parse_profile": dict(profile)}
    if task_context:
        envelope["context_policy"] = params["context_policy"]
        if "thinking" in params:
            envelope["thinking"] = params["thinking"]
        if params.get("cite_sources") is False:
            envelope["cite_sources"] = False
        if params.get("catalog") is not None:
            envelope["catalog"] = params["catalog"]
    return envelope


def execution_parse_params(spec, revision=None, configuration=None):
    if spec.get("parse") is not None:
        from services.mineru_task_adapter import adopt_retired_backend
        return adopt_retired_backend(dict(spec["parse"]))
    definition = ((revision or {}).get("definition") or
                  (configuration or {}).get("draft_definition") or {})
    legacy_section = dict(definition.get("parse") or {})
    return build_parse_params(configuration={"draft_definition": {"parse": legacy_section}})


def _snapshot_thinking(strategy: Any) -> str:
    """ADR-0040 的 strategy 思考默认值；ADR-0045 给 Agentic 的默认是 disabled。"""
    thinking = (
        STRATEGY_THINKING.get(strategy, settings.EXTRACT_THINKING)
        if isinstance(strategy, str) else settings.EXTRACT_THINKING
    )
    override = (settings.EXTRACT_AGENTIC_THINKING or "").strip()
    if (settings.EXTRACT_AGENTIC_BUDGET_ENABLED and agentic_budget_for_strategy(strategy) is not None
            and override):
        return _frozen_thinking(override)
    return thinking


def _frozen_thinking(value: Any) -> str:
    if not isinstance(value, str):
        raise ExtractFailure("thinking_invalid")
    try:
        resolve_thinking(value)
    except ValueError as exc:
        raise ExtractFailure("thinking_invalid", value) from exc
    return value


def _frozen_cite_sources(value: Any) -> bool:
    if not isinstance(value, bool):
        raise ExtractFailure("cite_sources_invalid")
    return value


def catalog_error(catalog: Any) -> Optional[str]:
    """目录合规说明；合规返回 None（ADR-0043：受理与快照还原共用同一套规则）。"""
    if not isinstance(catalog, list) or len(catalog) < CATALOG_MIN_RECORDS:
        return f"catalog 必须是 {CATALOG_MIN_RECORDS}–{CATALOG_MAX_RECORDS} 项的 JSON 数组"
    if len(catalog) > CATALOG_MAX_RECORDS:
        return f"catalog 最多 {CATALOG_MAX_RECORDS} 项"
    if len(json.dumps(catalog, ensure_ascii=False).encode("utf-8")) > CATALOG_MAX_BYTES:
        return "catalog 序列化后不能超过 4 MiB"
    for index, record in enumerate(catalog):
        if not isinstance(record, dict):
            return f"catalog[{index}] 必须是对象"
        for key, value in record.items():
            if not isinstance(key, str):
                return f"catalog[{index}] 的键必须是字符串"
            if value is not None and not isinstance(value, str):
                return f"catalog[{index}].{key} 的值必须是字符串或 null"
    return None


def _frozen_catalog(value: Any) -> List[Dict[str, Any]]:
    error = catalog_error(value)
    if error is not None:
        raise ExtractFailure("catalog_invalid", error)
    return [dict(record) for record in value]


def resolve_extract_spec(
    job: Dict[str, Any],
    revision: Optional[Dict[str, Any]] = None,
    configuration: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    spec = job.get("execution_spec")
    if isinstance(spec, dict) and spec:
        if spec.get("capability") != EXTRACT_CAPABILITY:
            raise ExtractFailure("unsupported_capability", str(spec.get("capability")))
        if spec.get("spec_version") != SPEC_VERSION:
            raise ExtractFailure("unsupported_spec_version", str(spec.get("spec_version")))
        if spec.get("kind") == "revision_parse_profile":
            expected_keys = {"capability", "spec_version", "kind", "revision_id", "parse_profile"}
            if "context_policy" in spec:
                expected_keys.add("context_policy")
            if "thinking" in spec:
                expected_keys.add("thinking")
            if "cite_sources" in spec:
                expected_keys.add("cite_sources")
            if "catalog" in spec:
                expected_keys.add("catalog")
            if (set(spec) != expected_keys or
                    str(spec.get("revision_id")) != str(job.get("configuration_revision_id")) or
                    str((revision or {}).get("id")) != str(spec.get("revision_id"))):
                raise ExtractFailure("parse_profile_revision_mismatch")
            resolved = _normalize_params((revision or {}).get("definition") or {})
            profile = spec.get("parse_profile")
            task_context = "context_policy" in spec
            if task_context and not isinstance(spec["context_policy"], str):
                raise ExtractFailure("context_policy_not_supported")
            if not isinstance(profile, dict) or (profile.get("backend") != "mineru-task-api" and not task_context):
                raise ExtractFailure("parse_profile_invalid")
            resolved["parse"] = dict(profile)
            if task_context:
                resolved["context_policy"] = spec["context_policy"]
            if "thinking" in spec:
                resolved["thinking"] = _frozen_thinking(spec["thinking"])
            if "cite_sources" in spec:
                resolved["cite_sources"] = _frozen_cite_sources(spec["cite_sources"])
            if "catalog" in spec:
                resolved["catalog"] = _frozen_catalog(spec["catalog"])
            return resolved
        resolved = _normalize_params(spec.get("effective_params") or {}, execution_snapshot=True)
        if "strategy_profile" in spec:
            try:
                resolved["strategy_profile"] = resolve_strategy_profile(spec).envelope()
            except StrategyProfileError as exc:
                raise ExtractFailure("strategy_profile_invalid", str(exc)) from exc
        return resolved

    definition = (revision or {}).get("definition") or {}
    if not definition:
        raise ExtractFailure("execution_definition_missing")
    return _normalize_params(definition)


def _normalize_params(params: Dict[str, Any], *, execution_snapshot: bool = False) -> Dict[str, Any]:
    target = params["target"] if "target" in params else "per_doc"
    if not isinstance(target, str) or target not in SUPPORTED_TARGETS:
        raise ExtractFailure("target_not_supported", str(target))
    strategy = params["extraction_strategy"] if "extraction_strategy" in params else FULL_DOCUMENT_STRATEGY
    if not isinstance(strategy, str) or strategy not in SUPPORTED_STRATEGIES:
        raise ExtractFailure("strategy_invalid", str(strategy))
    if strategy in {SOURCE_PAGE_ROUTED_STRATEGY, AGENTIC_SOURCE_PAGE_ROUTED_STRATEGY} and target != "per_doc":
        raise ExtractFailure(
            "strategy_target_not_supported",
            "source_page_routed/agentic_source_page_routed 只支持 per_doc",
        )
    if "data_schema" not in params:
        raise ExtractFailure("schema_missing", "缺少 data_schema；不再支持 fields 回退")
    schema = params["data_schema"]
    if not isinstance(schema, dict):
        raise ExtractFailure("schema_invalid", "data_schema 必须是 JSON 对象")
    errors = check_schema(schema)
    if errors:
        raise ExtractFailure("schema_invalid", errors[0])
    normalized = {
        "target": target,
        "data_schema": schema,
        "schema_source": "data_schema",
        "extraction_strategy": strategy,
    }
    if execution_snapshot and "context_policy" in params:
        if not isinstance(params["context_policy"], str):
            raise ExtractFailure("context_policy_not_supported")
        # Any frozen policy other than v2 is rejected by handle_extract_job as context_policy_retired.
        normalized["context_policy"] = params["context_policy"]
    if execution_snapshot and "thinking" in params:
        normalized["thinking"] = _frozen_thinking(params["thinking"])
    if execution_snapshot and "cite_sources" in params:
        normalized["cite_sources"] = _frozen_cite_sources(params["cite_sources"])
    if execution_snapshot and "catalog" in params:
        normalized["catalog"] = _frozen_catalog(params["catalog"])
    if execution_snapshot and "parse" in params:
        frozen_parse = params["parse"]
        if not isinstance(frozen_parse, dict) or (
            frozen_parse.get("backend") != "mineru-task-api"
            and "context_policy" not in normalized
        ):
            raise ExtractFailure("parse_profile_invalid")
        normalized["parse"] = dict(frozen_parse)
    return normalized


def plan_units(parse_data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """生成整份文档的执行单元。

    2a 起原文一律按块渲染（页眉页脚全文去重后集中呈现、表格为标题+表体
    投影、每块携带可引用的块 id）；不再优先使用页级 markdown 拼接——块
    是唯一可寻址的原文形态，markdown 与块的覆盖一致性由离线门保证。
    """
    pages = parse_data.get("pages") or []
    return [{"id": "doc", "label": "整份文档", "source": render_document_source(pages)}]


_HEADER_FOOTER_TYPES = PAGE_DECORATION_BLOCK_TYPES
_SOURCE_LEGEND = (
    "原文说明：以下按块编排，[页 N] 标记物理页，[pN-bM] 为块编号"
    "（页眉/页脚已去重集中列在文末，表格为标题+表体的行结构投影；"
    "同一行的多个块排在一行，行首为该行最左块的编号）。"
)




def _ordered_blocks(page: Dict[str, Any]) -> List[Dict[str, Any]]:
    blocks = [b for b in (page.get("blocks") or []) if isinstance(b, dict)]
    return sorted(blocks, key=lambda b: b.get("reading_order") or 0)


# MinerU 把行内公式写成 $...$ LaTeX(实测落在入选标准化验值上:
# `$\mathrm { A N C } { \geq } 1 0 0 0 / \mu \mathrm { L }$`);渲染给模型和
# verbatim 对齐前转成普通字符(≥ μ ×)。只转含 \ ^ _ { 的片段,美元金额等不动;
# $$ 行间公式不动。
_INLINE_TEX = re.compile(r"(?<!\$)\$([^$]{1,200})\$(?!\$)")
# 下标的 _ 后面跟字母、数字或 {；连成一串的 ____ 是留着填写的空，不是公式。
_TEX_MARK = re.compile(r"[\\^{]|(?<!_)_(?=\s*[A-Za-z0-9{])")
_TEX_FONT = re.compile(r"\\(?:mathrm|mathbf|text|operatorname)(?![A-Za-z])\s*")
_TEX_COMMAND = re.compile(r"\\([A-Za-z]+|%)")
_TEX_SYMBOLS = {
    "geq": "≥", "geqslant": "≥", "ge": "≥", "leq": "≤", "leqslant": "≤", "le": "≤",
    "times": "×", "mu": "μ", "pm": "±", "div": "÷", "cdot": "·", "sim": "~", "%": "%",
    "alpha": "α", "beta": "β", "gamma": "γ", "chi": "χ", "Omega": "Ω", "Sigma": "Σ",
    "Theta": "Θ", "langle": "<", "rangle": ">", "vert": "|",
}


def _detex_inline(text: str) -> str:
    def _one(match: "re.Match[str]") -> str:
        body = match.group(1)
        if not _TEX_MARK.search(body):
            return match.group(0)
        body = _TEX_FONT.sub("", body)
        if any(command not in _TEX_SYMBOLS for command in _TEX_COMMAND.findall(body)):
            return match.group(0)
        body = _TEX_COMMAND.sub(lambda m: _TEX_SYMBOLS[m.group(1)], body)
        scripts = re.findall(r"[\^_]\s*\{([^{}]*)\}", body)
        if len(scripts) != len(re.findall(r"[\^_]\s*\{", body)) or any(
            not re.fullmatch(r"(?:[+-]?\d+|[^\W\d_])", re.sub(r"\s+", "", script))
            for script in scripts
        ):
            return match.group(0)
        body = re.sub(r"[{}\s]", "", body)
        # MinerU 公式边界会把正文的右括号同时识别进公式(`$1 \mathrm{x} 10^{9}/L )$ ）`):
        # 公式内右括号不配对且正文紧跟右括号时,去掉公式里那个。
        if body.endswith(")") and body.count(")") > body.count("("):
            if match.string[match.end():].lstrip(" \t")[:1] in (")", "）"):
                body = body[:-1]
        return body

    return _INLINE_TEX.sub(_one, text) if "$" in text else text


def _block_body(block: Dict[str, Any]) -> str:
    text = _detex_inline(str(block.get("text") or "").strip())
    table_html = str(block.get("table_html") or "").strip()
    if block.get("type") == "table":
        body = _detex_inline(project_table_html(table_html)) if table_html else ""
        if text and body:
            return f"{text}\n{body}"
        return body or text
    if text:
        return text
    latex = str(block.get("latex") or "").strip()
    return latex


def render_page_source(page: Dict[str, Any]) -> str:
    """单页块渲染：每块一行（表格多行），行前带块 id。"""
    page_no = page.get("page_no")
    lines: List[str] = []
    for index, block in enumerate(_ordered_blocks(page), start=1):
        block_type = str(block.get("type") or "")
        if block_type in _HEADER_FOOTER_TYPES:
            continue
        body = _block_body(block)
        if not body:
            continue
        block_id = block.get("id") or f"p{page_no}-b{index}"
        tag = ""
        if block_type == "table":
            tag = "|table"
        lines.append(f"[{block_id}{tag}] {body}")
    return "\n".join(lines)


def render_document_source(pages: List[Dict[str, Any]]) -> str:
    return render_document_source_with_blocks(pages)[0]


def render_document_source_with_blocks(pages: List[Dict[str, Any]]) -> tuple[str, dict]:
    """整文档块渲染：页按物理页号升序；同一视觉行的短块排成一行；页眉/页脚去重后集中列在文末。"""
    def _page_no(page: Dict[str, Any]) -> int:
        try:
            return int(page.get("page_no") or 0)
        except (TypeError, ValueError):
            return 0

    sections: List[str] = [_SOURCE_LEGEND]
    visible_blocks = {}
    seen_hf: Dict[str, str] = {}
    hf_lines: List[str] = []
    for page in sorted(pages, key=_page_no):
        page_no = page.get("page_no")
        items: List[Dict[str, Any]] = []
        for index, block in enumerate(_ordered_blocks(page), start=1):
            block_type = str(block.get("type") or "")
            body = _block_body(block)
            if not body:
                continue
            block_id = block.get("id") or f"p{page_no}-b{index}"
            items.append({"id": block_id, "type": block_type, "body": body, "bbox": block.get("bbox")})
        # 页眉页脚只有与正文短块同行时才留在行里；只有页眉页脚的组合不算行。
        rows = group_rows(items, page.get("width"))
        kept = {m["id"] for row in rows
                if row.get("row") and any(m["type"] not in _HEADER_FOOTER_TYPES for m in row["blocks"])
                for m in row["blocks"]}
        # 留在行里的页眉页脚不参与去重登记；与已登记页眉页脚重复的仍按去重丢弃。
        hidden: set = set()
        for item in items:
            block_id, block_type, body = item["id"], item["type"], item["body"]
            if block_type not in _HEADER_FOOTER_TYPES:
                continue
            dedupe_key = re.sub(r"\s+", "", body)
            if block_id in kept:
                if dedupe_key in seen_hf:
                    hidden.add(block_id)
                continue
            if dedupe_key in seen_hf:
                hidden.add(block_id)
                continue
            seen_hf[dedupe_key] = block_id
            label = "页眉" if block_type == "header" else "页脚"
            hf_lines.append(f"[{block_id}|{label}] {body}")
        body_rows: List[dict] = []
        row_of: Dict[str, str] = {}
        for row in rows:
            members = [m for m in row["blocks"] if m["id"] not in hidden]
            if len(members) >= 2 and any(m["type"] not in _HEADER_FOOTER_TYPES for m in members):
                body_rows.append({"blocks": members, "row": members[0]["id"]})
                row_of.update({m["id"]: members[0]["id"] for m in members})
            else:
                body_rows.extend({"blocks": [m], "row": None} for m in members
                                 if m["type"] not in _HEADER_FOOTER_TYPES)
        for item in items:
            block_id = item["id"]
            if block_id in hidden:
                continue
            entry = {"page_no": _page_no(page), "type": item["type"], "body": item["body"]}
            if block_id in row_of:
                entry["row"] = row_of[block_id]
            visible_blocks[block_id] = entry
        body_lines = render_rows(body_rows, page.get("width"))
        sections.append(f"[页 {page_no}]\n" + "\n".join(body_lines))
    if hf_lines:
        sections.append("## 页眉与页脚（全文去重）\n" + "\n".join(hf_lines))
    return "\n\n".join(section for section in sections if section.strip()), visible_blocks


def fold_enum_values(schema: Dict[str, Any], value: Any) -> Any:
    """枚举值按 NFKC+去空白折到命中候选(字形差异,评审②归因:Ⅲ vs III)。"""
    import unicodedata

    def _fold(text: str) -> str:
        return "".join(unicodedata.normalize("NFKC", text).split())

    if not isinstance(value, dict):
        return value
    properties = schema.get("properties") if isinstance(schema, dict) else None
    properties = properties if isinstance(properties, dict) else {}
    result = dict(value)
    for key, item in result.items():
        node = properties.get(key)
        if not isinstance(node, dict) or "enum" not in node or not isinstance(item, str):
            continue
        if item in node["enum"]:
            continue
        folded = _fold(item)
        for candidate in node["enum"]:
            if isinstance(candidate, str) and _fold(candidate) == folded:
                result[key] = candidate
                break
    return result


def _parse_data_to_parse_result(parse_data: Dict[str, Any]):
    """库行 parse JSON → ParseResult 对象(块切片用;仅还原块寻址所需字段)。"""
    from services.parse_result import Block, Page, ParseResult

    pages = []
    for page_row in parse_data.get("pages") or []:
        blocks = [
            Block(
                id=str(block.get("id") or ""),
                type=str(block.get("type") or "text"),
                bbox=list(block.get("bbox") or []),
                reading_order=int(block.get("reading_order") or 0),
                text=block.get("text"),
                table_html=block.get("table_html"),
                image_path=block.get("image_path"),
                latex=block.get("latex"),
                source=block.get("source") or "ocr",
                confidence=block.get("confidence"),
            )
            for block in page_row.get("blocks") or []
            if isinstance(block, dict)
        ]
        pages.append(
            Page(
                page_no=int(page_row.get("page_no") or 0),
                width=page_row.get("width"),
                height=page_row.get("height"),
                blocks=blocks,
            )
        )
    return ParseResult(pages=pages, engine={})


def apply_verbatim_fields(
    schema: Dict[str, Any],
    payload: Any,
    parse_data: Dict[str, Any],
    evidence_blocks: Optional[Dict[str, Any]] = None,
    decoded: Optional[Dict[str, Any]] = None,
) -> Tuple[Any, Dict[str, Any]]:
    """Only explicitly verbatim fields are aligned to source text.

    Unmarked fields preserve schema-guided normalization and translation.
    Invalid marked spans remain unresolved; they do not invent source text.
    `decoded` carries fields the unit already sliced from the model's block range
    (decode_range_answers); they are recorded here, not sliced again.
    """
    stats = {"verbatim_fields": 0, "sliced": 0, "failed": [], "snapped": 0, "coverage": {},
             "spans": {}, "span_blocks": {}}
    if not isinstance(payload, dict):
        return payload, stats
    properties = schema.get("properties") if isinstance(schema, dict) else None
    properties = properties if isinstance(properties, dict) else {}
    marked = [
        key for key, node in properties.items()
        if isinstance(node, dict) and node.get("x-neoflow-verbatim") is True
    ]
    if not marked:
        return payload, stats
    stats["verbatim_fields"] = len(marked)
    parse_result = _parse_data_to_parse_result(parse_data)
    source: Optional[SourceText] = None
    result = dict(payload)

    def snap(key: str, value: str) -> None:
        nonlocal source
        if source is None:
            source = SourceText(_plain_source_text(parse_data))
        snapped, coverage = source.snap(value)
        stats["coverage"][key] = round(coverage, 3)
        if snapped is not None:
            result[key] = snapped
            stats["snapped"] += 1

    for key in marked:
        value = result.get(key)
        prior = (decoded or {}).get(key)
        if prior is not None and value == prior.get("text"):
            # 单元解析草稿时已按模型给的范围切好(decode_range_answers);这里只记账。
            text, used, blocks = prior["text"], tuple(prior["span"]), list(prior["blocks"])
        else:
            if isinstance(value, dict) and {"start", "end"} <= set(value):
                span = (str(value["start"]), str(value["end"]))
            else:
                # 模型未按坐标形态回(弱模型不遵从 RULES 6):从证据信封的
                # blocks 派生区间(首块=起始,末块=结束)——blocks 本就是模型
                # 指认的证据(实测弱模型给得出精确 blocks,给不出坐标形态)。
                blocks = (evidence_blocks or {}).get(key) or []
                if not blocks:
                    if isinstance(value, str):
                        snap(key, value)
                    continue
                span = (str(blocks[0]), str(blocks[-1]))
            try:
                text, used = _slice_span(parse_result, span[0], span[1])
                blocks = _span_block_ids(parse_result, used[0], used[1])
            except VerbatimSliceError as exc:
                result.pop(key, None)
                stats["failed"].append({"key": key, "reason": exc.reason})
                continue
        result[key] = text
        stats["sliced"] += 1
        # 正文是平台按这个范围切出来的:范围(及其块)就是该字段的来源,见 _keep_verbatim_proof。
        stats["spans"][key] = [used[0], used[1]]
        stats["span_blocks"][key] = blocks
    return result, stats


def _slice_span(parse_result, start_block_id: str, end_block_id: str):
    """切出闭区间正文。首块若是短标签行(≤12 字、以冒号结尾,如「研究方案标题：」「排除标准：」),
    gold 是内容不含标签——从下一块重切。返回 (正文, 实际使用的起止块)。"""
    text = slice_verbatim(parse_result, start_block_id, end_block_id)
    used = (start_block_id, end_block_id)
    first_line = text.split("\n", 1)[0]
    if text.count("\n") >= 1 and len(first_line) <= 12 and first_line.rstrip().endswith(("：", ":")):
        try:
            next_block = _next_block_id(parse_result, start_block_id)
            trimmed = slice_verbatim(parse_result, next_block, end_block_id)
            if trimmed.strip():
                text, used = trimmed, (next_block, end_block_id)
        except VerbatimSliceError:
            pass
    return text, used


def _range_source(parse_data, visible_blocks=None) -> RangeSource:
    """逐字字段切片用的原文：与 render_page_source 给模型看的块、顺序和正文一致。"""
    blocks = []
    for page in sorted(parse_data.get("pages") or [], key=lambda page: int(page.get("page_no") or 0)):
        page_height = page.get("height")
        for block in _ordered_blocks(page):
            if str(block.get("type") or "") in _HEADER_FOOTER_TYPES:
                continue
            bbox = block.get("bbox") or []
            blocks.append(RangeBlock(
                id=str(block.get("id") or ""), page_no=int(page.get("page_no") or 0), body=_block_body(block),
                height=(bbox[1] + bbox[3]) / 2 / page_height if page_height and len(bbox) == 4 else None,
            ))
    return RangeSource(blocks, set(visible_blocks) if visible_blocks is not None else None)


def decode_range_answers(schema, value, evidence, parse_data, visible_blocks=None):
    """模型按块范围回答的逐字字段,在解析草稿这一步就换成切出的正文。

    范围和数组的 __from__ 一样是只存在于模型侧的编码:校验、空值整理、字段修复和合并都只认
    最终形态。返回 ({key: {"text", "span", "blocks", "moved", "answer"}}, [{"key", "reason"}]):
    前者给 finalize_extraction 记账,后者是没切成的范围,字段先省略,由调用方让模型改抄全文。
    范围里的块写进该字段的来源,模型按 start/end 子路径写的来源收回到字段本身。
    范围只能落在这个单元给模型看过的块里——模型不能靠范围拿到它没读过的内容。
    """
    properties = schema.get("properties") if isinstance(schema, dict) else None
    marked = [
        key for key, node in (properties or {}).items()
        if isinstance(node, dict) and node.get("x-neoflow-verbatim") is True
    ] if isinstance(properties, dict) and isinstance(value, dict) else []
    answers = {
        key: value[key] for key in marked
        if isinstance(value.get(key), dict) and {"start", "end"} <= set(value[key])
    }
    if not answers or not parse_data:
        return {}, []
    source = _range_source(parse_data, visible_blocks)
    decoded, failed = {}, []
    for key, answer in answers.items():
        for path in [path for path in evidence if path == f"/{key}" or path.startswith(f"/{key}/")]:
            evidence.pop(path, None)
        try:
            text, blocks, moved = source.slice(answer)
        except VerbatimSliceError as exc:
            value.pop(key, None)
            failed.append({"key": key, "reason": exc.reason})
            continue
        value[key] = text
        decoded[key] = {"text": text, "span": [blocks[0], blocks[-1]], "blocks": blocks, "moved": moved,
                        "answer": dict(answer)}
        evidence[f"/{key}"] = {
            "state": "supported", "reason": None,
            "supports": [{"block_id": block_id} for block_id in blocks], "context": [],
        }
    return decoded, failed


def _span_block_ids(parse_result, start_block_id: str, end_block_id: str) -> List[str]:
    """闭区间内贡献正文的块 id(文档顺序,不含页眉页脚),与 slice_verbatim 的取块一致。"""
    ordered = [
        block for page in sorted(parse_result.pages, key=lambda p: p.page_no)
        for block in sorted(page.blocks, key=lambda b: b.reading_order)
    ]
    ids = [block.id for block in ordered]
    return [
        block.id for block in ordered[ids.index(start_block_id):ids.index(end_block_id) + 1]
        if block.type not in _HEADER_FOOTER_TYPES
    ]


def _keep_verbatim_proof(raw_payload, payload, evidence, verbatim_stats):
    """逐字字段按块范围切出正文后,模型给的来源仍然有效。

    project_task_evidence 只保留值没变的字段的来源;这里把切过正文的字段按切出的值算「没变」。
    范围里的块就是这个字段的来源:模型没写来源时补上,按 start/end 子路径写的来源收回到字段本身。
    只返回给来源核验用的副本,raw_payload 原样保留。
    """
    spans = verbatim_stats.get("spans") or {}
    if not spans or not isinstance(raw_payload, dict):
        return raw_payload, evidence
    proof_payload = {**raw_payload, **{key: payload.get(key) for key in spans if key in raw_payload}}
    kept = {
        path: entry for path, entry in evidence.items()
        if not any(path == f"/{key}" or path.startswith(f"/{key}/") for key in spans)
    }
    for key, blocks in (verbatim_stats.get("span_blocks") or {}).items():
        if blocks:
            kept[f"/{key}"] = {
                "state": "supported", "reason": None,
                "supports": [{"block_id": block_id} for block_id in blocks], "context": [],
            }
    return proof_payload, kept


def _plain_source_text(parse_data: Dict[str, Any]) -> str:
    """verbatim 对齐用原文:页按页号升序,块按阅读序,块正文与渲染同源
    (_block_body),跳过页眉页脚,块间换行。"""
    def _page_no(page: Dict[str, Any]) -> int:
        try:
            return int(page.get("page_no") or 0)
        except (TypeError, ValueError):
            return 0

    bodies = [
        _block_body(block)
        for page in sorted(parse_data.get("pages") or [], key=_page_no)
        for block in _ordered_blocks(page)
        if str(block.get("type") or "") not in _HEADER_FOOTER_TYPES
    ]
    return "\n".join(body for body in bodies if body)


def _next_block_id(parse_result, block_id: str) -> str:
    """文档顺序中 block_id 的下一块 id(引导行剥除重切用)。"""
    ordered = [
        block for page in sorted(parse_result.pages, key=lambda p: p.page_no)
        for block in sorted(page.blocks, key=lambda b: b.reading_order)
    ]
    ids = [block.id for block in ordered]
    index = ids.index(block_id)
    return ids[index + 1]


def validate_output(target: str, schema: Dict[str, Any], payload: Any) -> List[Dict[str, str]]:
    if target == "per_doc":
        return validate_value(schema, payload)
    if not isinstance(payload, list):
        return [{"json_path": "$", "message": "per_page 结果必须是数组"}]
    issues: List[Dict[str, str]] = []
    for index, item in enumerate(payload):
        for issue in validate_value(schema, item):
            issues.append(
                {"json_path": f"$[{index}]{issue['json_path'][1:]}", "message": issue["message"]}
            )
    return issues


def classify_finish(reason: Optional[str]) -> str:
    if reason is None or reason == "":
        return "unknown"
    if reason == "stop":
        return "ok"
    if reason in ("length", "max_tokens"):
        return "truncated"
    if reason == "content_filter":
        return "filtered"
    return "unknown"


def _parse_deadline(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _remaining_seconds(deadline: Optional[datetime]) -> Optional[float]:
    return remaining_seconds(deadline)


async def _heartbeat_until(
    stop: asyncio.Event,
    lost: asyncio.Event,
    *,
    job_id: str,
    worker_id: str,
    attempts: int,
    interval: float,
) -> None:
    await _job_execution(job_id, worker_id, attempts, lost=lost).heartbeat(
        stop, interval=interval
    )


def _validate_binding_row(
    row: Dict[str, Any],
    job: Dict[str, Any],
    document: Dict[str, Any],
    tenant_id: str,
) -> None:
    document_ids = [str(item) for item in (job.get("document_ids") or []) if item]
    if (
        len(document_ids) != 1
        or str(row.get("document_id") or "") != document_ids[0]
        or row.get("sample_key") != "parse"
        or str(row.get("job_id") or "") != str(job.get("job_id") or "")
        or str(row.get("tenant_id") or "") != str(tenant_id)
    ):
        raise ExtractFailure("input_binding_invalid")


async def _load_bound_result(
    result_id: str,
    job: Dict[str, Any],
    document: Dict[str, Any],
    tenant_id: str,
) -> Dict[str, Any]:
    row = await result_service.get_result(result_id)
    if not row:
        raise ExtractFailure("input_binding_lost")
    _validate_binding_row(row, job, document, tenant_id)
    return row


async def _commit_parse_result_with_recovery(
    *,
    job: Dict[str, Any],
    document: Dict[str, Any],
    tenant_id: str,
    parse_data: Dict[str, Any],
    parse_engine: Optional[Dict[str, Any]],
    worker_id: str,
    attempts: int,
    deadline: Optional[datetime],
    lost: Optional[asyncio.Event] = None,
) -> Dict[str, Any]:
    job_id = str(job.get("job_id"))

    async def call_rpc() -> Dict[str, Any]:
        if lost is not None:
            _ensure_execution_window(lost, deadline, "parse_binding")
        return await _within_extract_deadline(
            commit_extract_parse_result(
                job_id,
                worker_id,
                attempts,
                parse_data,
                parse_engine,
            ),
            deadline, "parse_binding",
        )

    try:
        response = await call_rpc()
    except ExtractFailure:
        raise
    except Exception as exc:
        logger.opt(exception=exc).warning(
            f"Extract Parse 绑定响应不确定，回读确认: job_id={job_id}"
        )
        fresh = await _within_extract_deadline(get_job(job_id), deadline, "parse_binding_recovery")
        if fresh and fresh.get("parse_result_id"):
            return await _within_extract_deadline(
                _load_bound_result(str(fresh["parse_result_id"]), fresh, document, tenant_id),
                deadline, "parse_binding_recovery")
        try:
            response = await call_rpc()
        except ExtractFailure:
            raise
        except Exception as retry_exc:
            raise ExtractFailure("binding_unconfirmed", str(retry_exc)) from retry_exc

    status = response.get("status")
    if status not in ("bound", "already_bound"):
        raise ExtractFailure(
            "binding_rejected",
            response.get("reason") or str(status),
        )
    result_id = response.get("result_id")
    if not result_id:
        raise ExtractFailure("binding_unconfirmed", "ParseResult id missing")
    return await _within_extract_deadline(
        _load_bound_result(str(result_id), job, document, tenant_id), deadline, "parse_binding_read")


async def ensure_parse_binding(
    job: Dict[str, Any],
    document: Dict[str, Any],
    *,
    worker_id: str,
    attempts: int,
    tenant_id: str,
    lost: asyncio.Event,
    parse_params: Optional[Dict[str, Any]] = None,
    request_gate: Optional[Callable[[str], Awaitable[None]]] = None,
    source_routing: Optional[Dict[str, Any]] = None,
    deadline: Optional[datetime] = None,
) -> Dict[str, Any]:
    """首次绑定 ParseResult（写一次）；重试只读绑定，回退即失败。"""
    bound_id = job.get("parse_result_id")
    if bound_id:
        return await _load_bound_result(str(bound_id), job, document, tenant_id)

    # Extract owns its ParseResult. Never read the latest ParseResult for the
    # Document: another Configuration/Job may have produced a different input.
    params = dict(parse_params or build_parse_params())
    try:
        parsed = await _parse_for_extract(
            document["file_path"], params, request_gate, deadline, "full_document_parse")
        if parsed is None:
            raise ExtractFailure("parse_result_unavailable")
        apply_parse_postprocess(parsed, params)
        annotate_parse_provenance(parsed, document["file_path"], params)
        if source_routing is not None:
            parsed.engine = {**(getattr(parsed, "engine", None) or {}), "source_routing": source_routing}
    except ExtractFailure:
        raise
    except Exception as exc:
        raise ExtractFailure(
            "parse_result_unavailable", str(exc) or type(exc).__name__
        ) from exc
    return await _commit_parse_result_with_recovery(
        job=job,
        document=document,
        tenant_id=tenant_id,
        parse_data=parsed.to_dict(),
        parse_engine=getattr(parsed, "engine", None),
        worker_id=worker_id,
        attempts=attempts,
        deadline=deadline,
        lost=lost,
    )


@dataclass
class SourcePlan:
    """What one Extract run sends to the model, decided before any LLM call."""
    parse_row: Dict[str, Any]
    routing: Dict[str, Any]


def _prompt_text(messages: List[Dict[str, str]]) -> str:
    return "\n".join(item.get("content") or "" for item in messages)


def _agent_prompt_text(messages: List[Dict[str, Any]]) -> str:
    """工具循环消息的上下文占用：每条消息的 content 加上 tool_calls 的 JSON（照 _conversation_text）。"""
    return "\n".join(
        (message.get("content") or "") + json.dumps(message.get("tool_calls") or "", ensure_ascii=False)
        for message in messages)


def _agent_tools_enabled(spec: Dict[str, Any]) -> bool:
    """第一遍是否启用检索工具循环：由策略 Profile 决定（ADR-0040 的档位边界在解析 Profile 时计算）。"""
    try:
        profile = resolve_strategy_profile(spec)
    except StrategyProfileError:
        return False
    return bool(profile.first_pass_tools) and spec.get("target") == "per_doc"


def output_reserve_tokens(level: Optional[str] = None) -> int:
    thinking, reasoning_effort = resolve_thinking(
        settings.EXTRACT_THINKING if level is None else level
    )
    budget = thinking_budget_tokens(thinking, reasoning_effort)
    if budget > 0:
        return settings.LLM_MAX_OUTPUT_TOKENS + budget
    if thinking == "disabled":
        return settings.LLM_MAX_OUTPUT_TOKENS
    return max(settings.LLM_MAX_OUTPUT_TOKENS, settings.EXTRACT_OUTPUT_RESERVE_TOKENS)


def _agentic_request_output_tokens(messages: List[Dict[str, Any]], output_cap: int) -> int:
    """带 Agentic 预算的请求发送的输出上限：按当前窗口剩余给，最多 EXTRACT_OUTPUT_RESERVE_TOKENS。

    预留值 output_cap 仍用于选上下文和放不放得下的判断；发送值单独算，关思考时预留只有
    LLM_MAX_OUTPUT_TOKENS，长输出会被截断。
    """
    remaining = remaining_context_tokens(
        _agent_prompt_text(messages),
        context_window=settings.LLM_CONTEXT_WINDOW_TOKENS,
        max_output_tokens=0,
    )
    return max(output_cap, min(settings.EXTRACT_OUTPUT_RESERVE_TOKENS, remaining))


def _source_budget_tokens(schema: Dict[str, Any], target: str, preserve_details: bool = False,
                          *, task_evidence: bool = False, task_review: bool = False, unit_label: str = "整份文档",
                          thinking: Optional[str] = None) -> int:
    """B: estimated source tokens one extraction call can still take (ADR-0018)."""
    messages = build_extract_messages(
        schema=schema, target=target, source_text="", unit_label=unit_label,
        preserve_details=preserve_details, task_evidence=task_evidence, task_review=task_review,
    )
    return remaining_context_tokens(
        _prompt_text(messages),
        context_window=settings.LLM_CONTEXT_WINDOW_TOKENS,
        max_output_tokens=output_reserve_tokens(thinking),
    )


async def _plan_source_and_bind(
    *,
    spec: Dict[str, Any],
    job: Dict[str, Any],
    document: Dict[str, Any],
    tenant_id: str,
    worker_id: str,
    attempts: int,
    lost: asyncio.Event,
    deadline: Optional[datetime],
    request_gate: "RequestGate",
    calls: List[Dict[str, Any]],
    parse_params: Optional[Dict[str, Any]] = None,
) -> SourcePlan:
    """Parse and bind the document; which parsed pages the model reads is decided later.

    The source budget B is only checked here (context_window_too_small). A PDF whose text layer
    exceeds B is first read by the page agent, and only the pages it picks are parsed (ADR-0036);
    when that fails the whole document is parsed as before.
    """
    base_params = dict(parse_params or build_parse_params())
    bound_id = job.get("parse_result_id")
    if bound_id:
        bound = await _load_bound_result(str(bound_id), job, document, tenant_id)
        data = bound.get("data") or {}
        engine = data.get("engine") or {}
        routing = dict(engine.get("source_routing") or {})
        observed = sorted(int(p["page_no"]) for p in data.get("pages") or [])
        if not routing:
            coverage = engine.get("coverage") or {}
            partial = coverage.get("reason") == "page_ranges_requested"
            if spec["target"] == "per_doc" and not partial:
                try:
                    source_pages = await read_source_pages(document["file_path"])
                    partial = set(observed) != {int(p.page_no) for p in source_pages}
                except SourcePageIndexError:
                    routing["coverage_unknown"] = True
            routing["mode"] = "fill" if partial else "whole"
        routing.update(reused=True, selected_pages=observed)
        return SourcePlan(bound, routing)

    async def bind(routing: Dict[str, Any], params: Dict[str, Any]) -> SourcePlan:
        bound = await ensure_parse_binding(
            job,
            document,
            worker_id=worker_id,
            attempts=attempts,
            tenant_id=tenant_id,
            lost=lost,
            parse_params=params,
            request_gate=request_gate,
            source_routing=routing,
            deadline=deadline,
        )
        return SourcePlan(bound, routing)

    if spec["target"] != "per_doc":
        return await bind({"mode": "whole"}, base_params)
    budget = _source_budget_tokens(spec["data_schema"], spec["target"], preserve_details=True,
                                   thinking=spec.get("thinking"))
    if budget < settings.EXTRACT_MIN_SOURCE_BUDGET_TOKENS:
        raise ExtractFailure("context_window_too_small", f"source_budget={budget}")
    routing = {"mode": "whole", "budget_tokens": budget, "context_policy": spec["context_policy"]}

    source_pages = [] if base_params.get("page_ranges") else await _oversized_text_pages(document, budget)
    if not source_pages:
        return await bind(routing, base_params)
    if not resolve_strategy_profile(spec).page_agent:
        routing["page_agent"] = {"status": "disabled_by_profile"}
        return await bind(routing, base_params)
    try:
        choice = await choose_source_pages(
            source_pages, spec["data_schema"], invoke=invoke_llm, request_gate=request_gate,
            timeout=_remaining_seconds(deadline), calls=calls,
            logical_call_id=f"{job.get('job_id')}:page-agent",
        )
        routing["page_agent"] = choice.trace
        if len(choice.pages) < len(source_pages):
            return await bind({**routing, "mode": "fill"},
                              {**base_params, "page_ranges": compact_page_ranges(choice.pages)})
    except PageAgentError as exc:
        routing["page_agent"] = exc.trace
        logger.warning(f"Extract 选页智能体失败，退回整份解析: reason={exc.reason}")
    except ExtractFailure as exc:
        if exc.reason != "parse_result_unavailable":
            raise
        routing["page_agent"] = {**routing["page_agent"], "status": "failed", "reason": "parse_failed"}
        logger.warning(f"Extract 选中页解析失败，退回整份解析: {exc}")
    return await bind(routing, base_params)


async def _oversized_text_pages(document: Dict[str, Any], budget: int) -> List[SourcePage]:
    """Text-layer pages when the document cannot fit one call and its text can be read; else empty."""
    try:
        pages = await read_source_pages(document["file_path"])
    except SourcePageIndexError:
        return []
    if not readable_source_text(pages) or estimate_tokens("\n".join(page.text for page in pages)) <= budget:
        return []
    return pages


def _catalog_rules(schema: Dict[str, Any]) -> Optional[str]:
    """目录规则文本（ADR-0043）：catalog-key 字段的路径与列名清单、catalog-derived 字段路径；
    两类字段都没有时返回 None。"""
    columns = catalog_key_columns(schema)
    derived = catalog_derived_paths(schema)
    if not columns and not derived:
        return None
    if columns:
        fields = "\n".join(f"- {path}：目录列「{column}」" for path, column in sorted(columns.items()))
        rules = CATALOG_RULES.format(fields=fields)
    else:
        rules = f"{CATALOG_RULES_HEAD}\n{CATALOG_RULES_TAIL}"
    if derived:
        fields = "\n".join(f"- {path}" for path in derived)
        rules += "\n" + CATALOG_DERIVED_RULES.format(fields=fields)
    return rules


async def select_task_context_for_execution(spec, parse_data, *, request_gate, deadline, calls,
                                           whole: bool = False, agent: bool = False,
                                           agentic_budget_enabled: Optional[bool] = None):
    from services.context_queries import ContextQueryPlanError, plan_context_queries
    from services.extract_context import TaskContextError, build_task_context

    profile = resolve_strategy_profile(spec)
    agentic_budget_enabled = (
        settings.EXTRACT_AGENTIC_BUDGET_ENABLED if agentic_budget_enabled is None else agentic_budget_enabled
    ) and agentic_budget_for_strategy(profile.strategy) is not None
    budget = max(1, _source_budget_tokens(
        spec["data_schema"], spec["target"], preserve_details=True, task_evidence=True,
        thinking=spec.get("thinking"),
    ) - 16)
    full_source = render_document_source(parse_data.get("pages") or [])
    source_tokens = estimate_tokens(full_source)
    overrides = None
    planning_failure = None
    # ADR-0043：带目录时第一遍总有工具，目录规则和工具结果的位置先从预算里扣出来。
    catalog_rules = _catalog_rules(spec["data_schema"]) if spec.get("catalog") is not None else None
    if whole:
        # 长清单计划已经决定读整份原文：预算不小于整份原文的估算，不调规划词，
        # 也不做窗口预检（带行号第一遍的窗口在 plan_long_lists 里按自己的预留检查过）。
        budget = max(budget, source_tokens)
    else:
        if agentic_budget_enabled and agent:
            # ADR-0045: the Agentic budget keeps the tool loop even when the whole
            # source fits, so reserve the rule text and tool result space first.
            total_pages = len(parse_data.get("pages") or [])
            agent_rules = max(
                estimate_tokens(AGENT_RULES_SELECTED.format(total_pages=total_pages)),
                estimate_tokens(AGENT_RULES_WHOLE.format(total_pages=total_pages)),
            )
            reserve = agent_rules + profile.tool_reserve_tokens
            if catalog_rules is not None:
                reserve += estimate_tokens(catalog_rules)
            budget = max(1, budget - reserve)
        elif agent and (source_tokens > budget or catalog_rules is not None):
            # Source not in view: reserve the rule text and tool result space before selecting pages.
            # With a catalog, its rules and the tool result space come first; the selected-source
            # rules join when the source still does not fit.
            reserve = estimate_tokens(AGENT_RULES_SELECTED) + profile.tool_reserve_tokens
            if catalog_rules is not None:
                reserve = profile.tool_reserve_tokens + estimate_tokens(catalog_rules)
                if source_tokens > budget - reserve:
                    reserve += estimate_tokens(AGENT_RULES_SELECTED)
            budget = max(1, budget - reserve)
        if source_tokens > budget:
            remaining = _remaining_seconds(deadline)
            if remaining is None:
                remaining = settings.EXTRACT_TIMEOUT_SECONDS
            if remaining <= 0:
                raise ExtractFailure("deadline_exceeded", "context_query_plan")
            try:
                overrides, planning_call = await _await_with_deadline(
                    plan_context_queries(
                        parse_data, spec["data_schema"], invoke=invoke_llm,
                        request_gate=request_gate, max_output_tokens=3000,
                        timeout=remaining,
                    ), deadline,
                )
                calls.append({**planning_call, "unit": "context-plan"})
            except ContextQueryPlanError as exc:
                # Planning only widens retrieval; field names and descriptions still select source.
                if exc.call_record.get("status") != "request_failed" and exc.call_record.get("invoked"):
                    calls.append({**exc.call_record, "unit": "context-plan"})
                planning_failure = exc.reason
            except asyncio.TimeoutError as exc:
                raise ExtractFailure("deadline_exceeded", "context_query_plan") from exc
    try:
        selected, trace = build_task_context(
            parse_data, spec["data_schema"], budget_tokens=budget,
            render_page=render_page_source, render_document=render_document_source,
            estimate_tokens=estimate_tokens, query_overrides=overrides,
        )
    except TaskContextError as exc:
        raise ExtractFailure("context_selection_failed", str(exc)) from exc
    label = "整份文档"
    if agent and (trace["mode"] != "whole" or catalog_rules is not None or agentic_budget_enabled):
        parts = []
        if trace["mode"] != "whole":
            label = "部分原文"
            parts.append(AGENT_RULES_SELECTED.format(total_pages=len(parse_data.get("pages") or [])))
        elif agentic_budget_enabled:
            parts.append(AGENT_RULES_WHOLE.format(total_pages=len(parse_data.get("pages") or [])))
        if catalog_rules is not None:
            parts.append(catalog_rules)
        label = label + "\n" + "\n".join(parts)
    units = plan_units(selected)
    for unit in units:
        unit.update(_task_unit(selected, trace, spec["data_schema"], label=label,
                               thinking=spec.get("thinking")))
        if not whole:
            _ensure_unit_fits(build_extract_messages(
                schema=spec["data_schema"], target=spec["target"],
                source_text=unit["source"], unit_label=unit["label"], preserve_details=True,
                task_evidence=True, navigation=unit.get("navigation")), unit["id"], spec.get("thinking"))
    trace["actual_source_sha256"] = fingerprint([unit["source"] for unit in units])
    trace["semantic_planning"] = overrides is not None
    if planning_failure:
        trace["planning_failure"] = planning_failure
    trace["query_overrides"] = overrides or {}
    trace["detail_policy"] = DETAIL_POLICY_VERSION
    return units, selected, trace


def _task_unit(source_data, trace, schema, *, label="整份文档", unit_id="doc", task_review=False, thinking=None):
    from services.extract_context import build_task_navigation

    source, blocks = render_document_source_with_blocks(source_data.get("pages") or [])
    if trace.get("mode") == "whole":
        navigation = None
        trace["navigation_omitted"] = "whole_source"
    else:
        navigation = build_task_navigation(trace, blocks)
    messages = build_extract_messages(
        schema=schema, target="per_doc", source_text=source, unit_label=label,
        preserve_details=True, task_evidence=True, task_review=task_review, navigation=navigation,
    )
    if not fits_context(_prompt_text(messages), context_window=settings.LLM_CONTEXT_WINDOW_TOKENS,
                        max_output_tokens=output_reserve_tokens(thinking)):
        navigation = None
        trace["navigation_omitted"] = "context_budget"
    return {"id": unit_id, "label": label, "source": source, "visible_blocks": blocks,
            "navigation": navigation, "task_review": task_review, "thinking": thinking}


def _whole_document_parsed(parse_data: Dict[str, Any]) -> bool:
    """False when only agent-chosen pages were parsed: nobody read the rest (ADR-0036)."""
    routing = (parse_data.get("engine") or {}).get("source_routing") or {}
    return routing.get("mode") != "fill"


def _source_coverage(parse_data: Dict[str, Any], all_blocks: Dict[str, Any], read_blocks: Dict[str, Any]) -> str:
    """An empty value means "not in the document" only under "full"."""
    return "full" if _whole_document_parsed(parse_data) and set(all_blocks) <= set(read_blocks) else "partial"


async def _drop_tasks(*tasks: asyncio.Task) -> bool:
    """Cancel tasks and wait for them to stop; True when the first one was still running."""
    running = bool(tasks) and not tasks[0].done()
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    return running


async def run_task_extraction(*, spec, parse_data, job_id, worker_id, attempts,
                              lost, usage, deadline, request_gate, calls, unit_prefix="",
                              agentic_budget_enabled: bool = True):
    """Execute the task contract for both the Job handler and fixed-input replay."""
    from services.evidence_cite import CITE_VERSION, cite_task_evidence
    from services.extract_context import TaskContextError, build_task_context, context_read_state
    from services.long_lists import LongListsError, collect_list_records, plan_long_lists, record_line_evidence
    from services.schema_queries import task_field_queries

    cite_sources = spec.get("cite_sources", True) is not False
    catalog = spec.get("catalog") if isinstance(spec.get("catalog"), list) else None
    profile = resolve_strategy_profile(spec)
    agentic_budget = (
        agentic_budget_for_strategy(profile.strategy)
        if settings.EXTRACT_AGENTIC_BUDGET_ENABLED and agentic_budget_enabled else None
    )
    stage_trace = RunTrace(profile=profile.envelope())
    # 长清单分段先于上下文选择：整份原文的带行号第一遍放得下时才有计划。
    # ADR-0043：带目录的请求不做长清单分段，第一遍保留工具循环（目录支撑的清单都不长）。
    long_plan, long_trace = None, {"status": "disabled_by_profile"}
    call_trace: List[Dict[str, Any]] = []

    async def first_pass(schema, unit):
        return await _run_unit(
            unit=unit, target=spec["target"], schema=schema, job_id=job_id,
            worker_id=worker_id, attempts=attempts, lost=lost, calls=calls, usage=usage, deadline=deadline,
            cite_sources=cite_sources, parse_data=parse_data,
            call_trace=call_trace, agentic_budget=agentic_budget,
        )

    async def choose_context(**options):
        units, selected, trace = await select_task_context_for_execution(
            spec, parse_data, request_gate=request_gate, deadline=deadline, calls=calls, **options,
        )
        units[0]["id"] = f"{unit_prefix}{units[0]['id']}"
        units[0]["tool_turns_limit"] = (
            agentic_budget.tool_turns if agentic_budget is not None else profile.tool_turns)
        return units, selected, trace

    async def draft_ahead(context):
        unit = (await context)[0][0]
        unit["ahead"] = True
        return await first_pass(spec["data_schema"], unit)

    # Few documents hold a long list, yet the probe has to answer before the path is known. The plain first
    # pass starts beside it; its draft is dropped only when the probe does find one.
    ahead: Optional[Tuple[asyncio.Task, asyncio.Task]] = None
    if profile.long_lists and catalog is None:
        stage_trace.stage_start(LONG_LIST_PLAN.name)
        probing = asyncio.create_task(plan_long_lists(
            schema=spec["data_schema"], target=spec["target"],
            pages=parse_data.get("pages") or [], invoke=invoke_llm,
            request_gate=request_gate, deadline=deadline, calls=calls,
            render_page=lambda page: render_document_source([page]), unit_prefix=unit_prefix,
            thinking=spec.get("thinking"),
        ))
        try:
            # One turn of the loop settles every check that needs no model call.
            await asyncio.sleep(0)
            if not probing.done() and not _agent_tools_enabled(spec):
                context = asyncio.create_task(choose_context(
                    agent=False, agentic_budget_enabled=agentic_budget is not None))
                ahead = (context, asyncio.create_task(draft_ahead(context)))
            long_plan, long_trace = await probing
            if long_plan is not None and ahead is not None:
                if await _drop_tasks(ahead[1], ahead[0]):
                    calls.append({"unit": f"{unit_prefix}doc", "status": "cancelled"})
                ahead = None
        except BaseException as exc:
            await _drop_tasks(probing, *(reversed(ahead) if ahead is not None else ()))
            if not isinstance(exc, Exception):
                raise
            stage_trace.stage_end(LONG_LIST_PLAN.name, status="failed", reason=type(exc).__name__)
            raise
        stage_trace.stage_end(LONG_LIST_PLAN.name)
    elif catalog is not None:
        long_trace = {"status": "skipped_catalog"}
    # 工具循环只用于没有长清单分段计划的第一遍；长清单路径及其失败退回路径保持原样。
    agent_tools = long_plan is None and _agent_tools_enabled(spec)

    stage_trace.stage_start("choose_pages")
    try:
        if long_plan is not None:
            # 有计划时取整份上下文：不调规划词，预算不小于整份原文，不做窗口预检。
            units, selected, trace = await choose_context(whole=True)
        elif ahead is not None:
            units, selected, trace = await ahead[0]
        else:
            units, selected, trace = await choose_context(
                agent=agent_tools, agentic_budget_enabled=agentic_budget is not None)
    except BaseException as exc:
        await _drop_tasks(*(reversed(ahead) if ahead is not None else ()))
        stage_trace.stage_end("choose_pages", status="failed", reason=type(exc).__name__)
        raise
    stage_trace.stage_end("choose_pages")
    trace["long_lists"] = long_trace
    unit = units[0]
    # The tools reach source the first pass cannot see; with the whole document in view there is none.
    # ADR-0043: a catalog is also out of view, so a request with one keeps the loop even over the
    # whole document (lookup only; the document tools join when some source is not in view).
    # ADR-0045: the Agentic budget also keeps the loop over the whole source.
    agent_tools = agent_tools and (trace["mode"] != "whole" or agentic_budget is not None or catalog is not None)
    if agent_tools:
        _, full_blocks = render_document_source_with_blocks(parse_data.get("pages") or [])
        unit["workspace"] = SourceWorkspace(parse_data, full_blocks, sent=unit["visible_blocks"],
                                            catalog=catalog,
                                            allow_whole_source_tools=agentic_budget is not None)

    list_lines: Dict[str, List[int]] = {}
    numbered_source = None
    stage_trace.stage_start("first_pass")
    if long_plan is not None:
        unit.update(source=long_plan["source"], transcripts=[],
                    output_tokens=long_plan["output_tokens"])
        try:
            payload, evidence = await first_pass(long_plan["schema"], unit)
            pieces = await collect_list_records(
                unit=unit, schema=spec["data_schema"], fields=long_plan["fields"],
                pages=long_plan["pages"], payload=payload,
                job_id=job_id, invoke=invoke_llm, request_gate=request_gate, deadline=deadline,
                calls=calls, fold_enum_values=fold_enum_values, unit_prefix=unit_prefix,
            )
            payload.update(pieces["records"])
            errors = validate_output(spec["target"], spec["data_schema"], payload)
            if errors:
                raise LongListsError("merged_validation_failed", str(errors[0]))
        except (ExtractFailure, LongListsError) as exc:
            # The plain first pass needs quota and the claim as well, so those two end the job.
            if isinstance(exc, ExtractFailure) and (_fatal_control_failure(exc) or _quota_exhausted(exc)):
                raise
            long_trace.update(status="failed", stop_reason=exc.reason)
            # 分段失败退回原流程：重选上下文，前面得到的 units/selected/trace/unit 全部换成这次选出来的。
            units, selected, trace = await choose_context()
            trace["long_lists"] = long_trace
            unit = units[0]
        else:
            evidence = {path: entry for path, entry in evidence.items()
                        if _evidence_owner(path) not in long_plan["fields"]}
            list_lines, numbered_source = pieces["lines"], unit["source"]
            trace["long_lists"].update(status="completed", fields=pieces["trace_fields"])
        # 分段路径结束（成功或失败）：unit 上不留分段的预留与对话。
        unit.pop("transcripts", None)
        unit.pop("output_tokens", None)
    if ahead is not None:
        try:
            payload, evidence = await ahead[1]
        except BaseException:
            await _drop_tasks(ahead[1])
            raise
    elif not list_lines:
        payload, evidence = await first_pass(spec["data_schema"], unit)
    stage_trace.stage_end("first_pass")
    if agent_tools:
        # What the tools returned was read like the given source: from here on (verbatim alignment,
        # proof checks, rereads) every step sees the source the answer came from. Reading order keeps it stable.
        workspace = unit.pop("workspace")
        read = [block_id for block_id in full_blocks
                if (block_id in workspace.sent or block_id in workspace.shown)
                and block_id not in unit["visible_blocks"]]
        unit["visible_blocks"].update({block_id: full_blocks[block_id] for block_id in read})
        read_pages = sorted({full_blocks[block_id]["page_no"] for block_id in read})
        if read_pages:
            source_pages = {int(page["page_no"]): page for page in (parse_data.get("pages") or [])}
            pages = {int(page["page_no"]): page for page in selected["pages"]}
            pages.update({number: source_pages[number] for number in read_pages})
            selected = {**selected, "pages": [pages[number] for number in sorted(pages)]}
            selected["markdown"] = render_document_source(selected["pages"])
        trace["agent"] = {
            "version": SOURCE_TOOLS_VERSION,
            **unit.pop("agent"),
            "read_blocks": sum(1 for block_id in read if block_id in workspace.sent),
            "shown_blocks": sum(1 for block_id in read if block_id not in workspace.sent),
            "read_pages": compact_page_ranges(read_pages),
        }
    decoded = unit.pop("range_decoded", {})
    range_failed = unit.pop("range_failed", [])
    raw_payload = deepcopy(payload)
    for key, item in decoded.items():  # 审计留模型的原话:块范围,不是平台切出的正文
        if isinstance(raw_payload, dict) and key in raw_payload:
            raw_payload[key] = dict(item["answer"])
    stage_trace.stage_start("finalize")
    payload, verbatim_stats = finalize_extraction(spec, payload, selected, job_id=job_id, decoded=decoded)
    verbatim_stats["failed"].extend(range_failed)
    stage_trace.stage_end("finalize")
    proof_payload, evidence = _keep_verbatim_proof(raw_payload, payload, evidence, verbatim_stats)
    evidence = project_task_evidence(proof_payload, payload, evidence)
    _, full_blocks = render_document_source_with_blocks(parse_data.get("pages") or [])
    consumed_blocks = dict(unit["visible_blocks"])
    coverage = _source_coverage(parse_data, full_blocks, consumed_blocks)
    draft_evidence = deepcopy(evidence)
    # `__from__` records are a fallback: program location still runs first and wins. They stay in
    # draft_evidence so a bad block id reads as a failed source to cite, not as an unwritten one.
    record_evidence = {
        path: {key: value for key, value in entry.items() if key != "from_record"}
        for path, entry in evidence.items()
        if isinstance(entry, Mapping) and entry.get("from_record")
    }
    for entry in draft_evidence.values():
        if isinstance(entry, dict):
            entry.pop("from_record", None)
    evidence = {path: entry for path, entry in evidence.items() if path not in record_evidence}
    located_before = set(evidence)
    # Values copied verbatim from the source need no model source: locate them back into the read blocks.
    stage_trace.stage_start("locate")
    evidence = locate_task_evidence(spec["data_schema"], payload, evidence, consumed_blocks)
    stage_trace.stage_end("locate")
    located_by_program = sum(
        1 for path, entry in evidence.items()
        if path not in located_before and isinstance(entry, Mapping) and entry.get("supports")
    )
    if list_lines:
        # The model named the line each record starts on; that line backs the values not copied from the source.
        evidence = record_line_evidence(
            spec["data_schema"], payload, evidence, list_lines, numbered_source, consumed_blocks)
    record_sourced: set[str] = set()
    for path, entry in record_evidence.items():
        if path not in evidence:
            evidence[path] = entry
            record_sourced.add(path)
    # ADR-0043 目录校验：最终 payload 组好之后、出处核验清空之前。
    # 没带目录但 schema 标了 catalog-key 时同样清掉这些字段（catalog 为空目录）。
    catalog_keys = catalog_key_columns(spec["data_schema"])
    catalog_cleared: set[str] = set()
    if catalog is not None or catalog_keys:
        catalog_cleared.update(_apply_catalog_check(spec, payload, evidence, catalog))
        trace["catalog"] = {
            "records": len(catalog) if catalog is not None else 0,
            "lookup_calls": (trace.get("agent") or {}).get("tools", {}).get("lookup", 0),
            "key_cleared": sorted(catalog_cleared),
        }
    evidence, issues = verify_task_evidence(
        spec["data_schema"], payload, evidence, consumed_blocks, coverage=coverage,
    )
    if not cite_sources:
        issues = [issue for issue in issues if issue["reason"] == "schema"]
    sourced_by_record = sum(
        1 for path in record_sourced
        if isinstance(evidence.get(path), Mapping) and evidence[path].get("state") == "supported"
    )
    # Values without a source get one bounded citation step before the reread.
    stage_trace.stage_start("cite")
    asked_unresolved = set()
    if not cite_sources:
        trace["cite"] = {"version": CITE_VERSION, "status": "skipped_not_requested"}
    else:
        try:
            cite = await cite_task_evidence(
                spec["data_schema"], payload, evidence, draft_evidence, issues, consumed_blocks,
                invoke=invoke_llm, request_gate=request_gate, timeout=_remaining_seconds(deadline), calls=calls,
                coverage=coverage, unit_prefix=unit_prefix,
            )
        except ExtractFailure as exc:
            # An exhausted quota ends optional work only, as it does for the reread.
            if _fatal_control_failure(exc):
                raise
            trace["cite"] = {"version": CITE_VERSION, "status": "failed", "stop_reason": exc.reason}
        else:
            evidence, issues, asked_unresolved = cite["evidence"], cite["issues"], cite["asked_unresolved"]
            trace["cite"] = cite["trace"]
    stage_trace.stage_end("cite")
    trace["advisory_issues"] = task_review_issues(spec["data_schema"], payload, evidence)
    issues = task_value_issues(spec["data_schema"], payload, issues)
    reread_issues = [issue for issue in issues if issue["path"] not in asked_unresolved]
    properties = spec["data_schema"].get("properties", {})
    # A reread rewrites whole fields, which is what splitting a long list avoids.
    targets = sorted({_evidence_owner(issue["path"]) for issue in reread_issues
                      if _evidence_owner(issue["path"]) in properties
                      and _evidence_owner(issue["path"]) not in list_lines})
    repair_plan = field_repair_plan(spec["data_schema"], payload, [{"key": key} for key in targets])
    review_schema = task_review_schema(repair_plan["schema"]) if repair_plan else None
    reread = {"rounds": 0, "fields": [], "suspected_fields": targets,
              "triggers": sorted({issue["reason"] for issue in reread_issues}),
              "suspect_causes": task_suspect_causes(reread_issues, draft_evidence, evidence),
              "review_status": "not_completed" if targets else "skipped_no_issues"}
    if targets and review_schema is None:
        reread["stop_reason"] = "field_review_unavailable"
    if review_schema is not None and profile.reread_rounds <= 0:
        review_schema = None
        reread["stop_reason"] = "disabled_by_profile"
    if review_schema is not None:
        review_intro = ("字段定向补读。只核对本轮 Schema 中已发现取值或来源有问题的字段，初稿不能直接沿用。"
                        "每个待核对字段都必须返回，不得省略：值正确时原样返回并逐项给出成员来源，"
                        "值有误时返回完整新值和来源，原文确实没有时返回该字段为null。以下其他字段仅供确认对象关系。\n")
        label = (review_intro
                 + json.dumps(repair_plan["frozen"], ensure_ascii=False)
                 + "\n待核对初稿\n" + json.dumps({
                     "data": {key: payload.get(key) for key in targets},
                     "evidence": {path: entry for path, entry in draft_evidence.items()
                                  if _evidence_owner(path) in targets},
                 }, ensure_ascii=False)
                 + "\n待核对疑点\n" + json.dumps(
                     [issue for issue in issues
                      if issue["path"] not in asked_unresolved
                      or _evidence_owner(issue["path"]) in targets],
                     ensure_ascii=False))
        budget = _source_budget_tokens(
            review_schema, "per_doc", preserve_details=True, task_evidence=True,
            task_review=True, unit_label=label, thinking=spec.get("thinking"),
        ) - 16
        queries = task_field_queries(repair_plan["schema"])
        overrides = {key: value for key, value in trace["query_overrides"].items() if key in queries}
        try:
            extra, extra_trace = build_task_context(
                parse_data, repair_plan["schema"], budget_tokens=budget, render_page=render_page_source,
                render_document=render_document_source, estimate_tokens=estimate_tokens,
                query_overrides=overrides,
            )
        except TaskContextError as exc:
            extra, extra_trace = None, None
            reread["stop_reason"] = str(exc)
        if extra is not None:
            repair_unit = _task_unit(extra, extra_trace, review_schema, label=label, unit_id=f"{unit_prefix}task-reread", task_review=True,
                                     thinking=spec.get("thinking"))
            repair_unit["review_value_schema"] = {**repair_plan["schema"], "required": targets}
            repair_unit["required_fields"] = targets
            repair_unit["tool_turns_limit"] = (
                agentic_budget.tool_turns if agentic_budget is not None else profile.tool_turns
            )
            requests_before = usage["requests"]
            try:
                repaired, repaired_evidence = await _run_unit(
                    unit=repair_unit, target="per_doc", schema=review_schema, job_id=job_id,
                    worker_id=worker_id, attempts=attempts, lost=lost, calls=calls, usage=usage, deadline=deadline,
                    parse_data=parse_data, call_trace=call_trace, agentic_budget=agentic_budget,
                )
                reread["reviewed_fields"] = len(targets)
                reread["fields"] = sorted(repaired)
                omitted = [key for key in targets if key not in repaired]
                if omitted:
                    reread["stop_reason"] = "review_incomplete"
                    reread["omitted_fields"] = omitted
                plan = field_repair_plan(spec["data_schema"], payload, [{"key": key} for key in repaired])
                if repaired and plan is None:
                    raise ExtractFailure("field_repair_unavailable", "task-reread")
                if plan is not None:
                    disputed_fields = {
                        _evidence_owner(path): entry["reason"]
                        for path, entry in repaired_evidence.items()
                        if entry.get("reason") in {"conflict", "ambiguous"}
                    }
                    before_final = deepcopy(repaired)
                    repaired = apply_null_policy(plan["schema"], repaired)
                    repaired, repaired_stats = finalize_extraction(
                        {**spec, "data_schema": plan["schema"]}, repaired, extra, job_id=job_id,
                        decoded=repair_unit.pop("range_decoded", None))
                    repaired_stats["failed"].extend(repair_unit.pop("range_failed", []))
                    proof_final, repaired_evidence = _keep_verbatim_proof(before_final, repaired, repaired_evidence, repaired_stats)
                    repaired_evidence = project_task_evidence(proof_final, repaired, repaired_evidence)
                    repaired_evidence = locate_task_evidence(
                        plan["schema"], repaired, repaired_evidence, repair_unit["visible_blocks"])
                    repair_coverage = _source_coverage(parse_data, full_blocks, repair_unit["visible_blocks"])
                    repaired_evidence, _ = verify_task_evidence(
                        plan["schema"], repaired, repaired_evidence, repair_unit["visible_blocks"],
                        coverage=repair_coverage,
                    )
                    merged = merge_field_repair(plan, repaired)
                    # An empty answer over a first-pass value is no verdict that the source lacks it:
                    # keep that value and its first-pass evidence for the source check below to decide.
                    emptied = emptied_task_fields(plan["fields"], payload, merged, skip=disputed_fields)
                    for key in emptied:
                        merged[key] = deepcopy(payload[key])
                    if emptied:
                        reread["preserved_values"] = emptied
                    repaired_evidence = {path: entry for path, entry in repaired_evidence.items()
                                         if _evidence_owner(path) not in emptied}
                    retained = project_task_evidence(payload, merged, evidence)
                    preserved = 0
                    for path, entry in repaired_evidence.items():
                        previous = retained.get(path, {})
                        dispute = disputed_fields.get(_evidence_owner(path))
                        if dispute:
                            entry.update(state="unresolved", reason=dispute)
                        elif (entry["state"] == "unresolved" and entry["reason"] in {"insufficient", "not_read"}
                                and previous.get("state") == "supported"):
                            repaired_evidence[path] = previous
                            preserved += 1
                    if preserved:
                        reread["preserved_proof_count"] = preserved
                    payload = merged
                    evidence = {key: entry for key, entry in evidence.items()
                                if _evidence_owner(key) not in plan["fields"] or _evidence_owner(key) in emptied}
                    evidence.update(repaired_evidence)
                reread["review_status"] = "not_completed" if omitted else "completed"
            except FieldRepairError as exc:
                raise ExtractFailure("final_validation_failed", str(exc)) from exc
            except ExtractFailure as exc:
                if _fatal_control_failure(exc) or exc.reason == "final_validation_failed":
                    raise
                reread["stop_reason"] = exc.reason
            finally:
                if usage["requests"] > requests_before:
                    reread["rounds"] = 1
                    consumed_blocks.update(repair_unit["visible_blocks"])
                    pages = {int(page["page_no"]): page for page in selected["pages"]}
                    pages.update({int(page["page_no"]): page for page in extra["pages"]})
                    selected = {**selected, "pages": [pages[number] for number in sorted(pages)]}
                    selected["markdown"] = render_document_source(selected["pages"])
                    units.append(repair_unit)
                    reread["selected_pages"] = extra_trace["selected_pages"]
    if catalog is not None or catalog_keys:
        # 补读可能改写了 catalog-key 字段：重新校验一遍，只补记新置空的路径。
        catalog_cleared.update(_apply_catalog_check(spec, payload, evidence, catalog))
        trace["catalog"]["key_cleared"] = sorted(catalog_cleared)
    coverage = _source_coverage(parse_data, full_blocks, consumed_blocks)
    evidence, issues = verify_task_evidence(spec["data_schema"], payload, evidence, consumed_blocks, coverage=coverage)
    if not cite_sources:
        issues = [issue for issue in issues if issue["reason"] == "schema"]
    # 原文没写到日的完整日期按原文精度交付（YYYY-MM 或 YYYY）；只作用于没有年月约定的字段，不另调模型
    date_precision = task_date_precision(spec["data_schema"], payload, evidence, consumed_blocks)
    for path, value in date_precision.items():
        _set_task_value(payload, path, value)
        evidence[path] = locate_task_value(evidence[path], value, consumed_blocks)
    unresolved = {}
    for issue in task_value_issues(spec["data_schema"], payload, issues):
        if _evidence_owner(issue["path"]) in properties:
            unresolved.setdefault(issue["path"], issue["reason"])
    # A required, non-nullable member property cannot be cleared without failing the whole result: drop the member.
    for path, reason in list(unresolved.items()):
        member = task_member_to_remove(spec["data_schema"], path)
        if member is not None:
            del unresolved[path]
            unresolved.setdefault(member, reason)
    removed_members, removed_counts = {}, {}
    for path, reason in sorted(unresolved.items(), key=lambda item: -item[0].count("/")):
        entry = {"state": "unresolved", "reason": reason, "supports": [], "context": []}
        evidence = {key: value for key, value in evidence.items()
                    if key != path and not key.startswith(f"{path}/")}
        if _clear_task_value(payload, path):
            parent = path.rsplit("/", 1)[0]
            removed_counts[parent] = removed_counts.get(parent, 0) + 1
            removed_members[parent] = {**entry, "removed_members": removed_counts[parent]}
        else:
            evidence[path] = entry
    before_null = deepcopy(payload)
    payload = apply_null_policy(spec["data_schema"], payload)
    evidence = project_task_evidence(before_null, payload, evidence)
    evidence.update(removed_members)
    final_errors = validate_output(spec["target"], spec["data_schema"], payload)
    if final_errors:
        raise ExtractFailure("final_validation_failed", str(final_errors[0]))
    if agentic_budget is not None:
        trace["agentic_budget"] = agentic_budget_usage(agentic_budget, calls)
    trace.update(version="task-context-v2", reread=reread, coverage=coverage,
                 located_by_program=located_by_program,
                 sourced_by_record=sourced_by_record,
                 read_state=context_read_state(
                     trace, set(consumed_blocks), full_blocks,
                     whole_source=_whole_document_parsed(parse_data)),
                 consumed_block_ids=sorted(consumed_blocks),
                 actual_source_sha256=fingerprint([item["source"] for item in units]),
                 consumed_pages=sorted({block["page_no"] for block in consumed_blocks.values()}))
    trace["run_trace"] = stage_trace.to_dict()
    routing = {"mode": "whole" if coverage == "full" else "fill", "selected_pages": trace["consumed_pages"],
               "context": {"version": "task-context-v2", "coverage": coverage, "reread": reread,
                           "cite": dict(trace["cite"]),
                           "long_lists": trace["long_lists"],
                           "run_trace": trace.get("run_trace"),
                           "source_parse_sha256": trace["source_parse_sha256"],
                           "actual_source_sha256": trace["actual_source_sha256"],
                           "renderer_version": "render_document_v1", "trace_sha256": fingerprint({**trace, "run_trace": stage_trace.stable_dict()}),
                           "read_state": trace["read_state"]}}
    if trace.get("planning_failure"):
        routing["context"]["planning_failure"] = trace["planning_failure"]
    if date_precision:
        routing["context"]["date_precision_from_source"] = sorted(date_precision)
    if agent_tools:
        routing["context"]["agent"] = trace["agent"]
    if "catalog" in trace:
        routing["context"]["catalog"] = trace["catalog"]
    if agentic_budget is not None:
        routing["context"]["agentic_budget"] = trace["agentic_budget"]
    if not cite_sources:
        evidence = {}
    return {"payload": payload, "raw_payload": raw_payload, "evidence": evidence,
            "source_data": selected, "context_trace": trace, "units": units,
            "routing": routing, "verbatim_stats": verbatim_stats,
            "call_trace": call_trace}


async def run_per_page_task_extraction(*, spec, parse_data, job_id, worker_id, attempts,
                                       lost, usage, deadline, request_gate, calls):
    """per_page under the task contract: each page runs as a one-page document, assembled in page order."""
    pages = parse_data.get("pages") or []
    if not pages:
        raise ExtractFailure("no_units")
    schema = spec["data_schema"]
    cite_sources = spec.get("cite_sources", True) is not False
    page_spec = {**spec, "target": "per_doc"}
    # ADR-0045 Agentic 预算只作用于顶层 per_doc；per_page 的每页调用保持原路径（无预算）。
    semaphore = asyncio.Semaphore(max(1, int(settings.EXTRACT_UNIT_CONCURRENCY)))
    results: List[Optional[Dict[str, Any]]] = [None] * len(pages)
    page_calls: List[List[Dict[str, Any]]] = [[] for _ in pages]
    first_failure: Optional[ExtractFailure] = None

    async def run_one(index: int, page: Dict[str, Any]) -> None:
        nonlocal first_failure
        if not render_document_source_with_blocks([page])[1]:
            return  # 空白页没有可读的块：不调用模型
        async with semaphore:
            try:
                if lost.is_set():
                    raise ExtractFailure("claim_lost")
                results[index] = await run_task_extraction(
                    spec=page_spec, parse_data={**parse_data, "pages": [page]}, job_id=job_id,
                    worker_id=worker_id, attempts=attempts, lost=lost, usage=usage, deadline=deadline,
                    request_gate=request_gate, calls=page_calls[index],
                    unit_prefix=f"p{page.get('page_no')}-", agentic_budget_enabled=False,
                )
            except ExtractFailure as exc:
                if first_failure is None:
                    first_failure = exc
                raise

    try:
        async with asyncio.TaskGroup() as group:
            for index, page in enumerate(pages):
                group.create_task(run_one(index, page))
    except BaseExceptionGroup:
        calls.extend(entry for entries in page_calls for entry in entries)
        if first_failure is not None:
            raise first_failure from None
        raise

    payload: List[Any] = []
    evidence: Dict[str, Any] = {}
    consumed: Dict[int, Dict[str, Any]] = {}
    blank_pages: List[int] = []
    rounds = 0
    partial = False
    verbatim_stats = {"verbatim_fields": 0, "sliced": 0, "failed": [], "snapped": 0, "coverage": {}}
    for index, (page, result) in enumerate(zip(pages, results)):
        if result is None:
            blank_pages.append(int(page["page_no"]))
            payload.append(apply_null_policy(schema, {key: None for key in schema.get("properties", {})}))
            page_evidence = {
                "/" + key.replace("~", "~0").replace("/", "~1"):
                    {"state": "unresolved", "reason": "insufficient", "supports": [], "context": []}
                for key in schema.get("properties", {})
            }
        else:
            payload.append(result["payload"])
            page_evidence = result["evidence"]
            rounds += result["routing"]["context"]["reread"]["rounds"]
            partial = partial or result["routing"]["context"]["coverage"] != "full"
            for consumed_page in result["source_data"].get("pages") or []:
                consumed[int(consumed_page["page_no"])] = consumed_page
            stats = result["verbatim_stats"]
            verbatim_stats["verbatim_fields"] = max(verbatim_stats["verbatim_fields"], stats["verbatim_fields"])
            verbatim_stats["sliced"] += stats["sliced"]
            verbatim_stats["snapped"] += stats.get("snapped", 0)
            verbatim_stats["failed"].extend(stats["failed"])
        evidence.update({f"/{index}{path}": entry for path, entry in page_evidence.items()})
    final_errors = validate_output("per_page", schema, payload)
    if final_errors:
        raise ExtractFailure("final_validation_failed", str(final_errors[0]))
    calls.extend(entry for entries in page_calls for entry in entries)
    source_pages = [consumed[number] for number in sorted(consumed)]
    context = {"version": "task-context-v2", "coverage": "partial" if partial else "full",
               "reread": {"rounds": rounds}}
    if blank_pages:
        context["blank_pages"] = compact_page_ranges(blank_pages)
    if not cite_sources:
        evidence = {}
    return {"payload": payload, "evidence": evidence,
            "source_data": {**parse_data, "pages": source_pages, "markdown": render_document_source(source_pages)},
            "routing": {"mode": "per_page", "selected_pages": [int(page["page_no"]) for page in pages],
                        "context": context},
            "verbatim_stats": verbatim_stats}


def _unit_fits(messages: List[Dict[str, str]], thinking: Optional[str] = None,
               output_tokens: Optional[int] = None) -> bool:
    return fits_context(
        _prompt_text(messages),
        context_window=settings.LLM_CONTEXT_WINDOW_TOKENS,
        max_output_tokens=(output_reserve_tokens(thinking) if output_tokens is None else output_tokens),
    )


def _ensure_unit_fits(messages: List[Dict[str, str]], unit_id: str, thinking: Optional[str] = None,
                      output_tokens: Optional[int] = None) -> None:
    if not _unit_fits(messages, thinking=thinking, output_tokens=output_tokens):
        raise ExtractFailure("context_exceeded", unit_id)


def _ensure_execution_window(
    lost: asyncio.Event,
    deadline: Optional[datetime],
    unit_id: str,
) -> Optional[float]:
    return ensure_execution_window(
        lost, deadline, unit_id,
        failure=ExtractFailure, remaining=lambda value: _remaining_seconds(value),
    )


async def _await_with_deadline(
    awaitable: Awaitable[Any], deadline: Optional[datetime]
) -> Any:
    return await await_with_deadline(
        awaitable, deadline, remaining=lambda value: _remaining_seconds(value)
    )


def _job_execution(
    job_id: str,
    worker_id: str,
    attempts: int,
    *,
    lost: Optional[asyncio.Event] = None,
    deadline: Optional[datetime] = None,
    usage: Optional[Dict[str, int]] = None,
) -> JobExecution:
    """把散落的认领/窗口参数收拢为 Lifecycle Kernel 的 JobExecution。

    store 绑定本模块的全局名：renew_job_claim / consume_extract_request / commit_extract_job
    在调用时解析，既有的测试 patch 点（services.extract_service.<fn>）不随迁移失效。
    """
    return JobExecution(
        Claim(job_id, worker_id, attempts),
        capability="extract",
        store=sys.modules[__name__],
        lost=lost, deadline=deadline, usage=usage,
        failure=ExtractFailure,
        remaining=lambda value: _remaining_seconds(value),
    )


class RequestGate:
    """Shared budget gate for one Extract execution: claim/deadline window
    and atomic request RPC."""

    def __init__(
        self,
        job_id: str,
        worker_id: str,
        attempts: int,
        lost: asyncio.Event,
        deadline: Optional[datetime],
        usage: Dict[str, int],
    ):
        self._execution = _job_execution(
            job_id, worker_id, attempts, lost=lost, deadline=deadline, usage=usage
        )

    async def __call__(self, stage: str) -> None:
        await self._execution.request_gate(stage)


def _is_retryable_transport_error(error: Exception) -> bool:
    return is_retryable_transport_error(error)


def _evidence_owner(path):
    return path.split("/", 2)[1].replace("~1", "/").replace("~0", "~") if path.startswith("/") else None


def _clear_task_value(payload, path):
    """Null one unresolved value and report whether it is an array member the null policy removes."""
    return _set_task_value(payload, path, None)


def _set_task_value(payload, path, value):
    """Set the value at a task path and report whether it is an array member."""
    tokens = [token.replace("~1", "/").replace("~0", "~") for token in path.split("/")[1:]]
    parent = payload
    for token in tokens[:-1]:
        parent = parent[int(token)] if isinstance(parent, list) else parent[token]
    is_member = isinstance(parent, list)
    parent[int(tokens[-1]) if is_member else tokens[-1]] = value
    return is_member


def _apply_catalog_check(spec, payload, evidence, catalog) -> set:
    """目录校验（ADR-0043）：catalog-key 字段的值去掉首尾空白后必须等于目录某条记录该列的值。

    不通过（或请求没有目录）的值置 null（后面的 null 政策决定省略或保留）；
    通过的值出处改写成目录支撑（supported / catalog:<列名>）。请求带目录时，
    catalog-derived 字段（ADR-0043 5a）不与目录比对、不置空，非 null 值的出处
    改写成目录支撑（supported / catalog）。两类字段在对象数组成员里都沿用成员的
    来源块和页。返回本次置空的路径集合；再次调用只报告新置空的路径。
    """
    has_catalog = catalog is not None
    catalog = catalog if isinstance(catalog, list) else []
    cleared: set = set()
    column_values: Dict[str, set] = {}

    def member_supports(path: str) -> list:
        if catalog_member_path(spec["data_schema"], path):
            entry = evidence.get(path)
            if isinstance(entry, Mapping) and isinstance(entry.get("supports"), list):
                return list(entry["supports"])
        return []

    for path, column, value in catalog_key_leaves(spec["data_schema"], payload):
        if value is None:
            continue
        if column not in column_values:
            column_values[column] = {
                record.get(column)
                for record in catalog
                if isinstance(record, dict) and isinstance(record.get(column), str)
            }
        if not isinstance(value, str) or value.strip() not in column_values[column]:
            cleared.add(path)
            _set_task_value(payload, path, None)
            # 置空的值在原文里确实可能存在，出处不再有意义：标记为目录里没有。
            evidence[path] = {"state": "no_support", "reason": None, "supports": [], "context": []}
            continue
        evidence[path] = {"state": "supported", "reason": f"catalog:{column}",
                          "supports": member_supports(path), "context": []}
    if has_catalog:
        for path, value in catalog_derived_leaves(spec["data_schema"], payload):
            if value is None:
                continue
            evidence[path] = {"state": "supported", "reason": "catalog",
                              "supports": member_supports(path), "context": []}
    return cleared


def _agent_read_sources(workspace, unit, *, schema, target, cite_sources):
    """收尾请求和修复可带的工具带回的内容，按优先顺序：[(标记, tool_text, repair_source, read_base), ...]。

    每项的 tool_text 由原文段（整块读到的和片段露出的块）和目录段（lookup 查到的记录）组成。
    第一项带原文段和目录段（"with_read"）；两种原文都有时，第二项只带整块读到的（"without_snippets"）；
    有目录记录时追加只带目录段的 "catalog_only"。
    既没有读到任何首轮没给出的块也没有目录记录时返回 []。
    """
    visible = unit["visible_blocks"]
    read_ids = [block_id for block_id in workspace.order
                if block_id in workspace.sent and block_id not in visible]
    shown_ids = [block_id for block_id in workspace.order
                 if block_id in workspace.shown and block_id not in workspace.sent
                 and block_id not in visible]
    picked = []
    if read_ids or shown_ids:
        wanted = set(read_ids) | set(shown_ids)
        picked.append(("with_read", [block_id for block_id in workspace.order if block_id in wanted]))
    if read_ids and shown_ids:
        picked.append(("without_snippets", read_ids))
    catalog_text = workspace.render_looked_up()
    catalog_segment = AGENT_CATALOG_SEEN + "\n" + catalog_text if catalog_text else ""
    if catalog_text:
        picked.append(("catalog_only", []))
    sources = []
    for marker, block_ids in picked:
        read_text = workspace.render_read(block_ids)
        source_segment = AGENT_READ_SOURCE + "\n" + read_text if read_text else ""
        tool_text = "\n\n".join(part for part in (source_segment, catalog_segment) if part)
        repair_source = unit["source"] + "\n\n" + tool_text
        read_base = build_extract_messages(
            schema=schema,
            target=target,
            source_text=repair_source,
            unit_label=unit["label"],
            preserve_details=True,
            task_evidence=True, task_review=bool(unit.get("task_review")),
            navigation=unit.get("navigation"),
            cite_sources=cite_sources,
        )
        sources.append((marker, tool_text, repair_source, read_base))
    return sources


async def _run_unit(
    *,
    unit: Dict[str, Any],
    target: str,
    schema: Dict[str, Any],
    job_id: str,
    worker_id: str,
    attempts: int,
    lost: asyncio.Event,
    calls: List[Dict[str, Any]],
    usage: Dict[str, int],
    deadline: datetime,
    cite_sources: bool = True,
    parse_data: Optional[Dict[str, Any]] = None,
    call_trace: Optional[List[Dict[str, Any]]] = None,
    agentic_budget: Optional[AgenticBudget] = None,
) -> Any:
    messages = build_extract_messages(
        schema=schema,
        target=target,
        source_text=unit["source"],
        unit_label=unit["label"],
        preserve_details=True,
        task_evidence=True, task_review=bool(unit.get("task_review")),
        navigation=unit.get("navigation"),
        cite_sources=cite_sources,
    )
    # 长清单第一遍带计划里的预留；没有时用常规预留。
    unit_output_tokens = unit.get("output_tokens")
    _ensure_unit_fits(messages, unit["id"], unit.get("thinking"), output_tokens=unit_output_tokens)
    value_schema = unit.get("review_value_schema") if unit.get("task_review") else None

    frozen_thinking = unit.get("thinking")
    thinking_mode, reasoning_effort = resolve_thinking(
        settings.EXTRACT_THINKING if frozen_thinking is None else frozen_thinking
    )
    thinking_budget = thinking_budget_tokens(thinking_mode, reasoning_effort)
    # Reasoning counts against the cap, so a thinking call gets the whole reserved output.
    # A capped two-pass call needs the answer allowance on top of the thinking cap.
    if frozen_thinking is None and thinking_budget == 0:
        output_cap = settings.LLM_MAX_OUTPUT_TOKENS
    else:
        output_cap = output_reserve_tokens(frozen_thinking)
    if isinstance(unit_output_tokens, int):
        output_cap = unit_output_tokens
    # 第一遍工具循环：unit 带 workspace（SourceWorkspace）时启用；不带时行为与之前完全一致。
    workspace = unit.get("workspace")
    # 工具循环优先：限长思考会拆成两次调用、带不了 tools；带 workspace 的 unit 不传限长（output_cap 已按原预算算）。
    if workspace is not None:
        thinking_budget = 0
    budget_left = MAX_REQUESTS_PER_UNIT
    repair_sent = False
    protocol_retry_used = False
    repair_plan = None
    frozen_evidence = {}
    required_fields = unit.get("required_fields") or ()

    agent_done = workspace is None
    tool_turns = 0
    tool_turns_limit = unit.get("tool_turns_limit", AGENT_MAX_TOOL_TURNS)
    model_turns = 0  # every reply with tool calls: each next request is a new logical call
    agent_status = None
    agent_final = None
    agent_fallback = None
    tool_counts: Dict[str, int] = {}
    # ADR-0043：带目录且 schema 有目录字段时，工具循环里没查过 lookup 就作答要退回一次。
    lookup_gate = (workspace is not None and workspace.has_catalog
                   and bool(catalog_key_columns(schema) or catalog_derived_paths(schema)))
    lookup_first = False
    # 已执行过的（工具名 + 规范化参数）：整轮都是旧调用时不执行、直接收尾。
    executed_calls = set()
    base_messages = list(messages)
    # 工具读到的原文（整块读到的和片段露出的），按优先顺序；空表示没有读到首轮没给出的块。
    read_sources = []
    agent_repair = None
    repair_tools = False
    repair_fallback = None
    repair_reason = None
    # 从首轮重来的修复；带工具的修复请求仍调用工具时改发它。
    restart_messages = base_messages
    restart_repair = None

    def _agent_final_request():
        """收尾请求：第一遍消息原样保留，追加读到的块和作答指令；不带工具调用记录和 tools。"""
        for marker, tool_text, _, _ in read_sources:
            content = tool_text + "\n\n" + AGENT_ANSWER_NOW
            messages = [*base_messages, {"role": "user", "content": content}]
            if _unit_fits(messages, unit.get("thinking"), output_tokens=unit_output_tokens):
                return messages, marker
        if not read_sources:
            return [*base_messages, {"role": "user", "content": AGENT_ANSWER_NOW}], "nothing_read"
        # 读到的块放不下：只发作答指令。
        return [*base_messages, {"role": "user", "content": AGENT_ANSWER_NOW}], "without_read"

    def _restart_repair(previous_output, errors):
        """从首轮重来的修复：读到的原文放得下时按优先顺序带上，都放不下时在第一遍消息上修复。"""
        for marker, _, _, read_base in read_sources:
            candidate = build_repair_messages(read_base, previous_output, errors)
            if _unit_fits(candidate, unit.get("thinking"), output_tokens=unit_output_tokens):
                return candidate, marker
        return (build_repair_messages(base_messages, previous_output, errors),
                "without_read" if read_sources else "nothing_read")

    def _prepare_repair(answered, previous_output, errors, reasoning_content=None):
        """整体修复：接着产生这份答案的那次请求发（工具定义不变，服务端前缀缓存才能命中）。

        放不下或退回时从首轮重来；返回 (messages, 标记)，重来的版本留作带工具的修复请求再调用工具时改发。
        """
        nonlocal repair_tools, repair_fallback, restart_messages, restart_repair
        if workspace is None:
            return build_repair_messages(answered, previous_output, errors), agent_repair
        restart_messages, restart_repair = _restart_repair(previous_output, errors)
        continued = build_repair_messages(
            answered, previous_output, errors,
            reasoning_content=reasoning_content if with_tools else None)
        if with_tools:
            room = fits_context(_agent_prompt_text(continued),
                                context_window=settings.LLM_CONTEXT_WINDOW_TOKENS,
                                max_output_tokens=output_cap)
        else:
            room = _unit_fits(continued, unit.get("thinking"), output_tokens=unit_output_tokens)
        if room:
            repair_tools = with_tools
            return continued, "conversation" if with_tools else "final_request"
        repair_fallback = "no_room"
        return restart_messages, restart_repair

    while True:
        remaining = _ensure_execution_window(lost, deadline, unit["id"])
        if budget_left <= 0:
            raise ExtractFailure("unit_failed", unit["id"])

        try:
            consumed = await _await_with_deadline(
                consume_extract_request(job_id, worker_id, attempts), deadline
            )
        except asyncio.TimeoutError as exc:
            raise ExtractFailure("deadline_exceeded", unit["id"]) from exc
        remaining = _ensure_execution_window(lost, deadline, unit["id"])
        if not consumed.get("allowed"):
            raise ExtractFailure(
                f"budget_{consumed.get('reason') or 'denied'}", unit["id"]
            )
        budget_left -= 1
        used = consumed.get("requests_used")
        usage["requests"] = int(used) if isinstance(used, int) else usage["requests"] + 1

        # 发送前决定这次请求的形状：工具轮和跟带工具的修复都带工具，其余不带。
        with_tools = (not agent_done) or repair_tools
        prompt_sha256 = fingerprint(messages)
        request_output_tokens = (
            _agentic_request_output_tokens(messages, output_cap)
            if agentic_budget is not None else output_cap
        )
        # Per-call trace：仅工具循环（有 workspace）要逐条写；不传 call_trace 的调用方保持原样。
        call_record = None
        call_started = time.monotonic()
        if call_trace is not None and workspace is not None:
            call_record = {
                "seq": len(call_trace) + 1,
                "turn": model_turns,
                "started_at": datetime.now(timezone.utc).isoformat(),
                "with_tools": with_tools,
                "repair": repair_tools,
                "agent_done": agent_done,
                "prompt_sha256": prompt_sha256,
                "prompt_estimated_tokens": estimate_tokens(_agent_prompt_text(messages)),
                "context_window_tokens": settings.LLM_CONTEXT_WINDOW_TOKENS,
                "output_token_limit": request_output_tokens,
                "tool_turns": tool_turns,
            }
        try:
            result: LLMResult = await _await_with_deadline(
                invoke_llm(
                    messages,
                    json_mode=not with_tools,
                    max_output_tokens=request_output_tokens,
                    timeout=remaining,
                    temperature=settings.EXTRACT_TEMPERATURE,
                    thinking=thinking_mode,
                    reasoning_effort=reasoning_effort,
                    **({"thinking_budget": thinking_budget} if thinking_budget else {}),
                    # 工具循环期间带 workspace 给出的工具列表（ADR-0043 的目录加入 lookup）；
                    # 接续产生答案那次请求的修复照带（历史里也有 tool 消息）。
                    **({"tools": workspace.agent_tools()} if with_tools else {}),
                    # 稳定 logical call id：同一 unit 的 attempt/传输重试复用，
                    # 避免同一逻辑调用被重复记账（仅 Relay 路径使用）。工具循环里
                    # 不同轮次用不同后缀，否则 Relay 会把它们当成同一次调用。
                    logical_call_id=(
                        f"{job_id}:unit:{unit.get('id')}:turn{model_turns}"
                        if not agent_done else
                        # 与探测同时发出的第一遍可能被取消，再走分段路径时不能共用同一个 id。
                        f"{job_id}:unit:{unit.get('id')}{':ahead' if unit.get('ahead') else ''}"
                    ),
                ),
                deadline,
            )
        except asyncio.TimeoutError as exc:
            raise ExtractFailure("deadline_exceeded", unit["id"]) from exc
        except Exception as exc:
            if (
                not _is_retryable_transport_error(exc)
                or repair_sent
                or budget_left <= 0
            ):
                raise ExtractFailure("request_failed", f"{unit['id']}: {exc}") from exc
            logger.warning(f"Extract 请求异常，额度内重试: unit={unit['id']} error={exc}")
            delay = min(2 ** (MAX_REQUESTS_PER_UNIT - budget_left), 10)
            await _within_extract_deadline(asyncio.sleep(delay), deadline, "transport_retry")
            continue

        _ensure_execution_window(lost, deadline, unit["id"])

        calls.append(
            {
                "unit": unit["id"],
                "prompt_sha256": prompt_sha256,
                "model": result.model,
                "finish_reason": result.finish_reason,
                "input_tokens": result.input_tokens,
                "output_tokens": result.output_tokens,
                "reasoning_tokens": result.reasoning_tokens,
                "cached_input_tokens": result.cached_input_tokens,
                "request_id": result.request_id,
                "seconds": round(time.monotonic() - call_started, 6),
            }
        )
        if call_record is not None:
            call_record.update({
                "duration_ms": round((time.monotonic() - call_started) * 1000, 1),
                "model": result.model,
                "finish_reason": result.finish_reason,
                "input_tokens": result.input_tokens,
                "output_tokens": result.output_tokens,
                "reasoning_tokens": result.reasoning_tokens,
                "cached_input_tokens": result.cached_input_tokens,
                "request_id": result.request_id,
                "content_chars": len(result.content or ""),
                "reasoning_chars": len(result.reasoning_content or ""),
            })
            call_trace.append(call_record)

        if result.refusal:
            raise ExtractFailure("response_refused", unit["id"])
        if result.content_invalid:
            raise ExtractFailure("response_content_invalid", unit["id"])
        cost_budget_spent = agentic_budget is not None and agentic_budget_exhausted(agentic_budget, calls)

        if with_tools and result.tool_calls:
            if repair_tools:
                # 带工具的修复请求里模型仍调用工具：不执行、不计数、不占额度，改发重来修复。
                calls[-1]["tool_calls"] = len(result.tool_calls)
                if call_record is not None:
                    call_record["outcome"] = "repair_tool_calls"
                budget_left += 1
                messages, agent_repair = restart_messages, restart_repair
                repair_fallback = "tool_calls"
                repair_tools = False
                _ensure_unit_fits(messages, unit["id"], unit.get("thinking"), output_tokens=unit_output_tokens)
                continue
            model_turns += 1
            calls[-1]["tool_calls"] = len(result.tool_calls)
            # 工具轮不占单元级的 3 次额度，作业级额度照常扣。
            budget_left += 1
            if agent_status is None and cost_budget_spent:
                # ADR-0045：Agentic 预算花完后的工具调用不再执行，改发无工具收尾请求立即作答。
                agent_status = "cost_budget"
                agent_fallback = "cost_budget"
                if call_record is not None:
                    call_record["outcome"] = "cost_budget"
                read_sources = _agent_read_sources(
                    workspace, unit, schema=schema, target=target, cite_sources=cite_sources)
                messages, agent_final = _agent_final_request()
                agent_done = True
                continue
            if agent_status is not None:
                # 对话内作答请求里模型仍调用工具：这些调用不执行、不计入工具轮数和工具计数，改发收尾请求。
                agent_fallback = "tool_calls"
                if call_record is not None:
                    call_record["outcome"] = "tool_calls_after_answer"
                messages, agent_final = _agent_final_request()
                agent_done = True
                continue
            # 规范化参数照 workspace 的去重键：字符串先解析，参数可能已是对象（workspace 也接受），
            # 按 sort_keys 序列化；解析失败用原串。
            normalized = []
            for call in result.tool_calls:
                function = call.get("function") or {}
                raw = function.get("arguments") or "{}"
                try:
                    arguments = json.dumps(json.loads(raw) if isinstance(raw, str) else raw,
                                           sort_keys=True, ensure_ascii=False)
                except (TypeError, ValueError):
                    arguments = str(raw)
                normalized.append((function.get("name"), arguments))
            if normalized and all(call in executed_calls for call in normalized):
                # 整轮都是已执行过的调用：同样的调用只会返回同样的结果，不执行，直接收尾。
                agent_status = "repeat"
                if call_record is not None:
                    call_record["outcome"] = "repeat"
            else:
                executed_calls.update(normalized)
                assistant = {"role": "assistant", "content": result.content,
                             "tool_calls": result.tool_calls}
                # 思考模式的工具请求要求每条 assistant 消息回传自己的 reasoning_content。
                if result.reasoning_content:
                    assistant["reasoning_content"] = result.reasoning_content
                tool_turns += 1
                sent_before = set(workspace.sent)
                shown_before = set(workspace.shown)
                looked_up_before = list(workspace.looked_up)
                tool_messages = []
                tool_records = []
                for call in result.tool_calls:
                    function = call.get("function") or {}
                    name = function.get("name")
                    raw_arguments = function.get("arguments") or "{}"
                    sent_this_call = set(workspace.sent)
                    shown_this_call = set(workspace.shown)
                    tool_started_at = datetime.now(timezone.utc).isoformat()
                    tool_started = time.monotonic()
                    text = workspace.call(name, raw_arguments)
                    elapsed_ms = round((time.monotonic() - tool_started) * 1000, 1)
                    tool_messages.append({"role": "tool", "tool_call_id": call.get("id"),
                                         "content": text})
                    tool_counts[name] = tool_counts.get(name, 0) + 1
                    if call_record is not None:
                        tool_records.append(build_tool_call_trace(
                            call=call, name=name, raw_arguments=raw_arguments,
                            text=text, elapsed_ms=elapsed_ms, workspace=workspace,
                            sent_before=sent_this_call, shown_before=shown_this_call,
                            started_at=tool_started_at,
                        ))
                if call_record is not None:
                    call_record["tool_calls"] = tool_records
                if not fits_context(_agent_prompt_text([*messages, assistant, *tool_messages]),
                                    context_window=settings.LLM_CONTEXT_WINDOW_TOKENS,
                                    max_output_tokens=output_cap):
                    # 这一轮的工具结果没交给模型：不算读过，归还 sent、shown 和 looked_up。
                    workspace.sent = sent_before
                    workspace.shown = shown_before
                    workspace.looked_up = looked_up_before
                    agent_status = "context_full"
                    if call_record is not None:
                        call_record["outcome"] = "context_full"
                else:
                    for tool_record in tool_records:
                        tool_record["delivered"] = True
                    messages = [*messages, assistant, *tool_messages]
                    if tool_turns < tool_turns_limit:
                        if call_record is not None:
                            call_record["outcome"] = "tool_calls"
                        continue
                    agent_status = "turn_limit"
                    if call_record is not None:
                        call_record["outcome"] = "turn_limit"
            # 模型自己给出答案之前循环就结束了（轮数用完、上下文放不下或整轮重复）：
            # 先在原对话里要答案（与工具轮完全同形，前缀命中服务端缓存）；模型仍调用工具或放不下时才改发收尾请求。
            read_sources = _agent_read_sources(
                workspace, unit, schema=schema, target=target, cite_sources=cite_sources)
            answer_request = [*messages, {"role": "user", "content": AGENT_ANSWER_NOW}]
            if fits_context(_agent_prompt_text(answer_request),
                            context_window=settings.LLM_CONTEXT_WINDOW_TOKENS,
                            max_output_tokens=output_cap):
                # 对话内作答：tools 照带、不设 tool_choice、不开 json_mode，前缀与工具轮一致。
                agent_final = "conversation"
                messages = answer_request
                continue
            # 作答请求在原对话里放不下：直接改发收尾请求。
            agent_fallback = "no_room"
            messages, agent_final = _agent_final_request()
            agent_done = True
            continue

        kind = classify_finish(result.finish_reason)
        if kind == "truncated":
            raise ExtractFailure("response_truncated", unit["id"])
        if kind == "filtered":
            raise ExtractFailure("response_filtered", unit["id"])
        if kind == "unknown":
            if protocol_retry_used or repair_sent or budget_left <= 0:
                raise ExtractFailure("completion_unknown", unit["id"])
            protocol_retry_used = True
            continue
        # ADR-0043：目录字段要以 lookup 结果为准；模型在工具循环里没查过目录就作答时，
        # 把这次回复作为 assistant 消息留下、追加提示，退回一次让它先查目录再作答。
        bounced = None
        if (lookup_gate and with_tools and agent_status is None and not repair_sent
                and not lookup_first and tool_counts.get("lookup", 0) == 0):
            assistant = {"role": "assistant", "content": result.content}
            if result.reasoning_content:
                assistant["reasoning_content"] = result.reasoning_content
            bounced = [*messages, assistant, {"role": "user", "content": AGENT_LOOKUP_FIRST}]
            # 带上这次回复后放不下时不退回，照常接受。
            if not fits_context(_agent_prompt_text(bounced), context_window=settings.LLM_CONTEXT_WINDOW_TOKENS,
                                max_output_tokens=output_cap):
                bounced = None
        if bounced is not None:
            lookup_first = True
            model_turns += 1
            messages = bounced
            # 退回的回复不占单元级额度，作业级额度照常扣。
            budget_left += 1
            if call_record is not None:
                call_record["outcome"] = "answered_without_lookup"
            continue
        # 收到无工具调用的回答：工具循环结束，后续请求回到 json_mode + 无 tools。
        if not agent_done:
            # 工具读到的块如果首轮没给出，拼进修复用原文（不动 unit；第一遍之后的合并照旧）。
            read_sources = _agent_read_sources(
                workspace, unit, schema=schema, target=target, cite_sources=cite_sources)
        agent_done = True
        if workspace is not None and agent_status is None:
            agent_status = "answered"

        try:
            # 带工具的请求没开 JSON 模式，回答可能把 JSON 夹在说明文字里。
            parse = json_in_text if with_tools else strict_json_loads
            try:
                value = parse(result.content, allow_unescaped_whitespace=True)
            except StrictJSONError:
                fixed = close_member_marker(result.content or "")
                if fixed == result.content:
                    raise
                # A slip in our own key: fixing it here saves writing the whole answer again.
                value = parse(fixed, allow_unescaped_whitespace=True)
            value, unit_evidence = split_task_draft(value, cite_sources=cite_sources)
        except (StrictJSONError, ValueError) as exc:
            if repair_sent or budget_left <= 0:
                raise ExtractFailure("invalid_json", f"{unit['id']}: {exc}") from exc
            errors = [{"json_path": "$", "message": str(exc)}]
            repair_reason = {"kind": "json", "message": str(exc)[:200]}
            messages, agent_repair = _prepare_repair(
                messages, result.content, errors, result.reasoning_content)
            repair_sent = True
            if not repair_tools:
                _ensure_unit_fits(messages, unit["id"], unit.get("thinking"), output_tokens=unit_output_tokens)
            continue
        # The member markers are model-side only; strip them before validation, merging and projection.
        if not unit.get("task_review"):
            value, unit_evidence = split_task_member_sources(
                repair_plan["schema"] if repair_plan is not None else schema, value, unit_evidence)
        # Block ranges are model-side too: the text is sliced here, so validation, null policy, repair and
        # merging only ever see the final form; finalize_extraction records the span as the field's source.
        # A range may only point at blocks this unit actually showed the model (source text or tool reads).
        seen = set(unit.get("visible_blocks") or {})
        if workspace is not None:
            seen |= set(workspace.sent) | set(workspace.shown)
        decoded, not_sliced = decode_range_answers(
            repair_plan["schema"] if repair_plan is not None else schema, value, unit_evidence, parse_data,
            visible_blocks=seen or None)
        if decoded:
            unit.setdefault("range_decoded", {}).update(decoded)
        # A range that could not be checked against the source is asked for once more as plain text.
        recopy = [item["key"] for item in not_sliced] if not repair_sent and budget_left > 0 else []
        if not_sliced:
            unit.setdefault("range_failed", []).extend({**item, "recopied": bool(recopy)} for item in not_sliced)
        # Long-list parts continue this conversation; re-serializing the answer would miss the prefix cache.
        if "transcripts" in unit:
            unit["transcripts"].append([*messages, {"role": "assistant", "content": result.content}])

        if repair_plan is not None:
            repaired = fold_enum_values(value_schema or repair_plan["schema"], value)
            before_repair_null = repaired
            repaired = apply_null_policy(value_schema or repair_plan["schema"], repaired)
            unit_evidence = project_task_evidence(before_repair_null, repaired, unit_evidence)
            try:
                value = merge_field_repair(repair_plan, repaired)
            except FieldRepairError as exc:
                raise ExtractFailure("schema_validation_failed", str(exc)) from exc
            unit_evidence = {
                **frozen_evidence,
                **{key: entry for key, entry in unit_evidence.items()
                   if _evidence_owner(key) in repair_plan["fields"]},
            }

        value = fold_enum_values(value_schema or schema, value)

        before_null = value
        value = apply_null_policy(value_schema or schema, value)
        unit_evidence = project_task_evidence(before_null, value, unit_evidence)
        omitted = [key for key in required_fields if not (isinstance(value, dict) and key in value)]
        errors = validate_value(schema, value)
        # A suspected field left out of a review is no verdict to keep its draft: that draft's value or source already failed.
        # Ask for it once; what is still missing afterwards is reported by the caller.
        if omitted and not repair_sent and budget_left > 0:
            errors = [{"json_path": f"$.{key}", "message": REVIEW_FIELD_OMITTED} for key in omitted] + errors
        errors = [{"json_path": f"$.{key}", "message": VERBATIM_COPY_TEXT} for key in recopy] + errors
        if errors:
            if repair_sent or budget_left <= 0:
                raise ExtractFailure("schema_validation_failed", f"{unit['id']}: {errors[0]}")
            repair_reason = {"kind": "schema",
                             "message": f"{errors[0]['json_path']}: {errors[0]['message']}"[:200]}
            repair_plan = field_repair_plan(
                schema, value, [{"key": key} for key in dict.fromkeys([*omitted, *recopy])] or None,
            )
            for key in recopy if repair_plan is not None else []:
                repair_plan["schema"]["properties"][key].pop("x-neoflow-verbatim", None)
            if repair_plan is None:
                messages, agent_repair = _prepare_repair(
                    messages, result.content, errors, result.reasoning_content)
            else:
                frozen_evidence = {key: entry for key, entry in unit_evidence.items()
                                   if _evidence_owner(key) not in repair_plan["fields"]}
                label = (
                    f"{unit['label']}\n字段修复。本轮只输出 Schema 中的待修字段。"
                    "以下已通过字段仅作为实体关联上下文，待修字段取值仍以原文为据。\n"
                    + json.dumps(repair_plan["frozen"], ensure_ascii=False)
                    + "\n待修问题\n" + json.dumps(errors, ensure_ascii=False)
                )
                messages = build_extract_messages(
                    schema=repair_plan["schema"], target=target,
                    source_text=unit["source"], unit_label=label,
                    preserve_details=True,
                    task_evidence=True, task_review=bool(unit.get("task_review")),
                    navigation=unit.get("navigation"),
                    cite_sources=cite_sources,
                )
                # 字段修复同样按优先顺序带上读到的原文，都放不下退回首轮原文。
                agent_repair = "nothing_read" if workspace is not None else None
                for marker, _, repair_source, _ in read_sources:
                    candidate = build_extract_messages(
                        schema=repair_plan["schema"], target=target,
                        source_text=repair_source, unit_label=label,
                        preserve_details=True,
                        task_evidence=True, task_review=bool(unit.get("task_review")),
                        navigation=unit.get("navigation"),
                        cite_sources=cite_sources,
                    )
                    if _unit_fits(candidate, unit.get("thinking"), output_tokens=unit_output_tokens):
                        messages = candidate
                        agent_repair = marker
                        break
                else:
                    if read_sources:
                        agent_repair = "without_read"
            repair_sent = True
            if not repair_tools:
                _ensure_unit_fits(messages, unit["id"], unit.get("thinking"), output_tokens=unit_output_tokens)
            continue

        if workspace is not None:
            agent = {"tool_turns": tool_turns, "tools": tool_counts, "status": agent_status,
                     "repair": agent_repair, "final": agent_final, "fallback": agent_fallback,
                     "repair_fallback": repair_fallback, "repair_reason": repair_reason}
            if lookup_gate:
                agent["lookup_first"] = lookup_first
            unit["agent"] = agent
        return value, unit_evidence


def _sum_tokens(calls: List[Dict[str, Any]], field: str) -> int:
    """Sum reported tokens while keeping public usage fields integer-valued."""
    return sum(
        value for item in calls
        if isinstance(value := item.get(field), int) and not isinstance(value, bool)
    )


def _model_request_count(calls: List[Dict[str, Any]]) -> int:
    """Ledger entries that reached the model; a cached probe answer did not."""
    return sum(1 for call in calls if call.get("status") != "cached")


def _usage_summary(calls: List[Dict[str, Any]]) -> Dict[str, int]:
    input_tokens = _sum_tokens(calls, "input_tokens")
    output_tokens = _sum_tokens(calls, "output_tokens")
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
        "model_requests": _model_request_count(calls),
    }


def finalize_extraction(spec, payload, source_data, *, evidence_blocks=None, job_id=None, decoded=None):
    """Apply the same source-based normalization and final checks in every executor."""
    payload, verbatim_stats = apply_verbatim_fields(
        spec["data_schema"], payload, source_data,
        evidence_blocks=evidence_blocks, decoded=decoded,
    )
    final_errors = validate_output(spec["target"], spec["data_schema"], payload)
    if final_errors:
        raise ExtractFailure("final_validation_failed", str(final_errors[0]))
    return payload, verbatim_stats


def _engine_runtime_bytes(engine: Dict[str, Any]) -> bytes:
    """Serialize runtime metadata; evidence has its own limit and is measured separately."""
    return json.dumps(
        {key: value for key, value in engine.items() if key != "evidence_by_path"},
        ensure_ascii=False,
    ).encode("utf-8")


def build_engine(
    spec: Dict[str, Any],
    calls: List[Dict[str, Any]],
    attempts: int,
    requests: Optional[int] = None,
    routing: Optional[Dict[str, Any]] = None,
    evidence: Optional[Dict[str, Any]] = None,
    evidence_status: Optional[str] = None,
    verbatim_stats: Optional[Dict[str, Any]] = None,
    quality_input: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    try:
        profile = resolve_strategy_profile(spec)
    except StrategyProfileError as exc:
        raise ExtractFailure("strategy_profile_invalid", str(exc)) from exc
    trace = RunTrace(profile=profile.envelope())
    trace.mark("calls_total", _model_request_count(calls))
    trace.mark("requests", requests if requests is not None else _model_request_count(calls))
    if routing is not None:
        trace.mark("routing_mode", routing.get("mode"))
    engine: Dict[str, Any] = {
        "name": "neoflow-extract",
        "target": spec["target"],
        "extraction_strategy": spec.get("extraction_strategy", FULL_DOCUMENT_STRATEGY),
        "schema_hash": schema_hash(spec["data_schema"]),
        "schema_source": spec["schema_source"],
        "prompt_version": "v10+task-evidence-v3",
        "thinking": (spec["thinking"] if "thinking" in spec else settings.EXTRACT_THINKING) or None,
        "strategy_profile": profile.envelope(),
        "run_trace": trace.to_dict(),
        "execution_profile": execution_profile(settings, thinking=spec.get("thinking")),
        "attempts": attempts,
        "usage": {
            "requests": requests if requests is not None else len(calls),
            **_usage_summary(calls),
            "calls": calls[:ENGINE_MAX_CALLS],
        },
    }
    if routing is not None:
        engine["routing"] = routing
    if quality_input is not None:
        engine["quality_input"] = quality_input
    if evidence:
        engine["evidence_by_path"] = compact_task_evidence(evidence)
        engine["evidence_by_path_format"] = "json_pointer_task_v1"
    if evidence_status:
        engine["evidence_status"] = evidence_status
    if verbatim_stats and (verbatim_stats.get("verbatim_fields") or verbatim_stats.get("coverage")):
        engine["verbatim"] = {
            "fields": verbatim_stats["verbatim_fields"],
            "sliced": verbatim_stats["sliced"],
            "failed": verbatim_stats["failed"][:16],
            "snapped": verbatim_stats.get("snapped", 0),
            "coverage": verbatim_stats.get("coverage") or {},
        }
    evidence_bytes = (
        len(json.dumps(engine["evidence_by_path"], ensure_ascii=False).encode("utf-8"))
        if "evidence_by_path" in engine else 0
    )
    if evidence_bytes > EVIDENCE_MAX_BYTES:
        engine["evidence_dropped"] = True
        engine.pop("evidence_by_path", None)
    # Runtime metadata is trimmed on its own: optional provenance first, then calls
    # from the end; evidence was already checked against EVIDENCE_MAX_BYTES above.
    serialized = _engine_runtime_bytes(engine)
    if len(serialized) > ENGINE_MAX_BYTES:
        engine.pop("execution_profile", None)
        engine["usage"]["calls"] = [
            {k: v for k, v in call.items() if k != "prompt_sha256"}
            for call in engine["usage"]["calls"]
        ]
        serialized = _engine_runtime_bytes(engine)
    while len(serialized) > ENGINE_MAX_BYTES and engine["usage"]["calls"]:
        engine["usage"]["calls"] = engine["usage"]["calls"][:-1]
        serialized = _engine_runtime_bytes(engine)
    if len(serialized) > ENGINE_MAX_BYTES:
        raise ExtractFailure("engine_metadata_too_large")
    return engine


async def _fetch_extract_result(job_id: str) -> Optional[Dict[str, Any]]:
    rows = await result_service.list_results(
        job_id=job_id,
        sample_key=EXTRACT_SAMPLE_KEY,
        limit=1,
    )
    return rows[0] if rows else None


async def _submit_success(
    job_id: str,
    worker_id: str,
    attempts: int,
    payload: Any,
    engine: Dict[str, Any],
) -> Optional[CommitStatus]:
    return await _job_execution(job_id, worker_id, attempts).commit(
        "ok", extract_data=payload, engine=engine
    )


async def _read_confirmed_success(job_id: str) -> Optional[Any]:
    fresh = await get_job(job_id)
    existing = await _fetch_extract_result(job_id)
    if fresh and fresh.get("status") == "completed" and existing:
        return existing.get("data")
    return None


async def _stored_success(job_id: str) -> Optional[Any]:
    """RPC 回 already_committed 时读取已交卷的 Extraction Result。"""
    existing = await _fetch_extract_result(job_id)
    return existing.get("data") if existing else None


async def _commit_failure(
    job_id: str,
    worker_id: str,
    attempts: int,
    failure: ExtractFailure,
    calls: Optional[List[Dict[str, Any]]] = None,
) -> None:
    message = f"{failure.reason}: {failure.message}".strip(": ")
    await _job_execution(job_id, worker_id, attempts).commit_failure(
        message, engine={"usage": _usage_summary(calls or [])}
    )


async def _commit_success(
    job_id: str,
    worker_id: str,
    attempts: int,
    payload: Any,
    engine: Dict[str, Any],
) -> Any:
    """成功交卷；响应丢失时回读确认或重试同一交卷，绝不盲目标失败。"""
    return await _job_execution(job_id, worker_id, attempts).commit_success(
        payload,
        submit=lambda: _submit_success(job_id, worker_id, attempts, payload, engine),
        confirm=lambda: _read_confirmed_success(job_id),
        existing=lambda: _stored_success(job_id),
    )


async def handle_extract_job(
    job: Dict[str, Any],
    revision: Optional[Dict[str, Any]] = None,
    configuration: Optional[Dict[str, Any]] = None,
) -> Any:
    claim = Claim.from_job(job)
    if claim is None:
        logger.error(
            "Extract Job 缺少认领信息，跳过执行且不写终态: "
            f"job_id={job.get('job_id')} worker={job.get('locked_by')} attempts={job.get('attempts')}"
        )
        return None
    job_id, worker_id, attempts = claim.job_id, claim.worker_id, claim.attempts

    calls: List[Dict[str, Any]] = []
    usage = {"requests": 0}
    try:
        spec = resolve_extract_spec(job, revision, configuration)
        cite_sources = spec.get("cite_sources", True) is not False
        if spec.get("context_policy") != TASK_CONTEXT_POLICY:
            raise ExtractFailure(
                "context_policy_retired",
                f"{spec.get('context_policy') or 'legacy'}：该抽取方式已下线，请重新提交任务",
            )
        document_ids = [str(item) for item in (job.get("document_ids") or []) if item]
        if len(document_ids) != 1:
            raise ExtractFailure("document_count_invalid")
        document = await supabase_service.get_document(document_ids[0])
        if not document or not document.get("file_path"):
            raise ExtractFailure("document_unavailable")
        tenant_id = str(job.get("tenant_id") or document.get("tenant_id") or "")
        if not tenant_id:
            raise ExtractFailure("tenant_missing")
        parse_params = execution_parse_params(spec, revision, configuration)
        budget = await ensure_extract_budget(
            job_id,
            worker_id,
            attempts,
            settings.EXTRACT_MAX_REQUESTS_PER_JOB,
            settings.EXTRACT_TIMEOUT_SECONDS,
        )
        if budget.get("status") in ("not_found", "stale_token"):
            raise ExtractFailure(f"budget_{budget.get('status')}")
        deadline = _parse_deadline(budget.get("deadline"))
        if deadline is None:
            raise ExtractFailure("budget_uninitialized")

        try:
            profile = resolve_strategy_profile(spec).envelope()
        except StrategyProfileError as exc:
            raise ExtractFailure("strategy_profile_invalid", str(exc)) from exc
        frozen_profile = await ensure_extract_strategy_profile(
            job_id, worker_id, attempts, profile
        )
        if frozen_profile.get("status") not in ("initialized", "existing"):
            raise ExtractFailure(
                "strategy_profile_" + str(frozen_profile.get("status") or "unconfirmed")
            )
        frozen_envelope = frozen_profile.get("profile")
        if not isinstance(frozen_envelope, dict):
            raise ExtractFailure("strategy_profile_missing")
        try:
            frozen = resolve_strategy_profile({"strategy_profile": frozen_envelope})
        except StrategyProfileError as exc:
            raise ExtractFailure("strategy_profile_invalid", str(exc)) from exc
        spec["strategy_profile"] = frozen.envelope()

        stop = asyncio.Event()
        lost = asyncio.Event()
        interval = max(30.0, float(settings.DOC_WORKER_STALE_LOCK_SECONDS) / 3.0)
        heartbeat = asyncio.create_task(
            _heartbeat_until(
                stop,
                lost,
                job_id=job_id,
                worker_id=worker_id,
                attempts=attempts,
                interval=interval,
            )
        )
        try:
            request_gate = RequestGate(job_id, worker_id, attempts, lost, deadline, usage)

            plan = await _within_extract_deadline(_plan_source_and_bind(
                spec=spec,
                job=job,
                document=document,
                tenant_id=tenant_id,
                worker_id=worker_id,
                attempts=attempts,
                lost=lost,
                deadline=deadline,
                request_gate=request_gate,
                parse_params=parse_params,
                calls=calls,
            ), deadline, "source_plan")
            parse_row = plan.parse_row
            run_task = run_per_page_task_extraction if spec["target"] == "per_page" else run_task_extraction
            task_result = await run_task(
                spec=spec, parse_data=parse_row.get("data") or {}, job_id=job_id,
                worker_id=worker_id, attempts=attempts, lost=lost, usage=usage,
                deadline=deadline, request_gate=request_gate, calls=calls,
            )
            payload, evidences = task_result["payload"], task_result["evidence"]
            source_data = task_result["source_data"]
            routing = {**plan.routing, **task_result["routing"]}
            verbatim_stats = task_result["verbatim_stats"]
            evidence_status = "verified_source_references" if cite_sources else "not_requested"
            # Bind quality evaluation to the actual in-memory source consumed by this execution.
            # This is diagnostic metadata only; it never changes extraction instructions.
            quality_input = {
                "content_sha256": fingerprint({"pages": source_data.get("pages", []), "markdown": source_data.get("markdown", "")}),
                "selected_pages": sorted(set(routing.get("selected_pages", []))),
            }
            engine = build_engine(
                spec,
                calls,
                attempts,
                usage["requests"],
                routing=routing,
                evidence=evidences if cite_sources else None,
                evidence_status=evidence_status,
                verbatim_stats=verbatim_stats or None,
                quality_input=quality_input,
            )
            try:
                _ensure_execution_window(lost, deadline, "commit")
            except ExtractFailure:
                logger.warning(
                    f"Extract 认领或 deadline 已失效，跳过交卷: job_id={job_id}"
                )
                raise
            result = await _commit_success(job_id, worker_id, attempts, payload, engine)
        finally:
            stop.set()
            if not heartbeat.done():
                await heartbeat

        if result is not None:
            await store_extract_trace(
                job_id=job_id,
                tenant_id=tenant_id,
                document_id=document_ids[0],
                attempt=attempts,
                context_trace=task_result.get("context_trace"),
                call_trace=task_result.get("call_trace") or [],
            )
            logger.info(
                f"Extract 完成: job_id={job_id} target={spec['target']} "
                f"schema_source={spec['schema_source']} requests={engine['usage']['requests']}"
            )
        return result
    except ExtractFailure as exc:
        logger.error(f"Extract 失败: job_id={job_id} reason={exc.reason} message={exc.message}")
        await _commit_failure(job_id, worker_id, attempts, exc, calls)
        return None
    except Exception as exc:
        logger.opt(exception=exc).error(f"Extract 执行异常: job_id={job_id}")
        await _commit_failure(
            job_id,
            worker_id,
            attempts,
            ExtractFailure("internal_error", str(exc) or type(exc).__name__),
            calls,
        )
        return None
