"""Best-effort per-call trace for the Extract agent tool loops (first pass and reread).

The canonical trace lives in its own ``results`` row (sample_key=extract_trace),
not in the 16 KB engine metadata. Every write failure is swallowed: a trace
problem must never turn a completed extraction into a failed job.

Only tool metadata is stored: block ids, sizes, token counts and timings.
Source block bodies are never copied into this trace.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, Mapping, Optional, Sequence

import httpx
from loguru import logger

from config.settings import settings
from services.result_service import result_service
from services.source_tools import DUPLICATE_RESULT_TEXT

EXTRACT_TRACE_SAMPLE_KEY = "extract_trace"
EXTRACT_TRACE_VERSION = "extract-trace-v1"

_BLOCK_MARKER = re.compile(r"\[([^\[\]\n]{1,200})\]")


def _block_summary(block: Any) -> Dict[str, Any]:
    return {
        "id": block.id,
        "page_no": block.page_no,
        "type": block.type,
        "chars": len(block.body or ""),
    }


def _returned_block_ids(text: str, blocks: Mapping[str, Any]) -> list[str]:
    """Block id mentions in a tool result, intersected with real workspace blocks."""
    found: list[str] = []
    seen: set[str] = set()
    for match in _BLOCK_MARKER.finditer(text or ""):
        candidate = match.group(1).split("|", 1)[0].strip()
        if candidate in blocks and candidate not in seen:
            seen.add(candidate)
            found.append(candidate)
    return found


def _arguments_for_trace(raw: Any) -> Any:
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            return raw
    return raw


def _tool_status(text: str) -> str:
    if text == DUPLICATE_RESULT_TEXT:
        return "duplicate"
    if text.startswith("没有这个工具："):
        return "unknown_tool"
    if text.startswith("参数有误："):
        return "invalid_arguments"
    if text.startswith("工具执行失败"):
        return "tool_error"
    return "ok"


def build_tool_call_trace(*, call: Mapping[str, Any], name: Any, raw_arguments: Any,
                         text: str, elapsed_ms: float, workspace: Any,
                         sent_before: set[str], shown_before: set[str],
                         started_at: Optional[str] = None) -> Dict[str, Any]:
    """Describe one executed tool call without copying the source text it returned."""
    after_sent = set(workspace.sent)
    after_shown = set(workspace.shown)
    new_ids = (after_sent - sent_before) | (after_shown - shown_before)
    ordered_new = [block_id for block_id in workspace.order if block_id in new_ids]
    returned = _returned_block_ids(text, workspace.blocks)
    hit_read = [block_id for block_id in returned if block_id in sent_before]
    return {
        "id": call.get("id"),
        "name": name,
        "arguments": _arguments_for_trace(raw_arguments),
        "started_at": started_at,
        "status": _tool_status(text),
        "duration_ms": elapsed_ms,
        "result_chars": len(text or ""),
        "returned_blocks": [_block_summary(workspace.blocks[block_id])
                            for block_id in returned if block_id in workspace.blocks],
        "new_block_ids": ordered_new,
        "hit_read_block_ids": hit_read,
        "hit_read": bool(hit_read),
        "read_blocks_before": len(sent_before),
        "seen_blocks_before": len(sent_before | shown_before),
        "read_blocks_after": len(after_sent),
        "seen_blocks_after": len(after_sent | after_shown),
        "delivered": False,
    }


def build_extract_trace_data(*, job_id: str, attempt: int,
                             context_trace: Optional[Mapping[str, Any]],
                             call_trace: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    trace = context_trace or {}
    return {
        "version": EXTRACT_TRACE_VERSION,
        "job_id": job_id,
        "attempt": attempt,
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "scope": "agent-tool-loops",
        "call_count": len(call_trace),
        "calls": [dict(call) for call in call_trace],
        "context": {
            "mode": trace.get("mode"),
            "coverage": trace.get("coverage"),
            "selected_pages": trace.get("selected_pages", []),
            "consumed_pages": trace.get("consumed_pages", []),
            "budget_tokens": trace.get("budget_tokens"),
            "selection_tokens": trace.get("selection_tokens"),
            "read_state": trace.get("read_state"),
            "agent": trace.get("agent"),
        },
    }


async def store_extract_trace(*, job_id: str, tenant_id: str,
                              document_id: Optional[str], attempt: int,
                              context_trace: Optional[Mapping[str, Any]],
                              call_trace: Sequence[Mapping[str, Any]]) -> bool:
    """Persist one extract_trace result row per attempt; never raise into the job path."""
    if not settings.EXTRACT_TRACE_ENABLED or not call_trace:
        return False
    try:
        existing = await result_service.list_results(
            tenant_id=tenant_id, job_id=job_id,
            sample_key=EXTRACT_TRACE_SAMPLE_KEY, limit=50,
        )
        if any(isinstance(row.get("data"), dict)
               and row["data"].get("attempt") == attempt for row in existing):
            return False
        trace_data = build_extract_trace_data(
            job_id=job_id, attempt=attempt,
            context_trace=context_trace, call_trace=call_trace,
        )
        row = result_service.build_result_row(
            tenant_id=tenant_id, document_id=document_id,
            data=trace_data,
            sample_key=EXTRACT_TRACE_SAMPLE_KEY, job_id=job_id,
        )
        await result_service.create_result(row)
        logger.info(f"Extract trace 已写入: job_id={job_id} attempt={attempt} calls={len(call_trace)}")
        await export_extract_trace_otel(trace_data)
        return True
    except Exception as exc:
        logger.warning(f"Extract trace 写入失败（不影响结果）: job_id={job_id} attempt={attempt} error={exc}")
        return False

_OTEL_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _otel_attr(key: str, value: Any) -> Dict[str, Any]:
    if isinstance(value, bool):
        wrapped: Dict[str, Any] = {"boolValue": value}
    elif isinstance(value, int):
        wrapped = {"intValue": str(value)}
    elif isinstance(value, float):
        wrapped = {"doubleValue": value}
    elif isinstance(value, (list, tuple)) and all(isinstance(item, str) for item in value):
        wrapped = {"arrayValue": {"values": [{"stringValue": item} for item in value]}}
    else:
        wrapped = {"stringValue": "" if value is None else str(value)}
    return {"key": key, "value": wrapped}


def _otel_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _otel_meta_text(value: Any) -> str:
    return value if isinstance(value, str) else _otel_json(value)


def _otel_metadata_attrs(metadata: Mapping[str, Any]) -> list[Dict[str, Any]]:
    return [
        _otel_attr(f"langfuse.observation.metadata.{key}", _otel_meta_text(value))
        for key, value in metadata.items() if value is not None
    ]


def _otel_unix_nano(value: Any) -> Optional[int]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    delta = parsed.astimezone(timezone.utc) - _OTEL_EPOCH
    return (delta.days * 86400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1000


def _otel_duration_nano(value: Any) -> int:
    try:
        return max(0, int(round(float(value or 0) * 1_000_000)))
    except (TypeError, ValueError):
        return 0


def _otel_id(seed: str, length: int) -> str:
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:length]
    if set(digest) == {"0"}:
        digest = hashlib.sha256((seed + "#nonzero").encode("utf-8")).hexdigest()[:length]
    return digest


def _otel_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _read_state_counts(value: Any) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    if not isinstance(value, Mapping):
        return counts
    for state in value.values():
        if isinstance(state, Mapping):
            label = ":".join(
                str(part) for part in (state.get("coverage"), state.get("reason")) if part
            ) or "unknown"
        elif isinstance(state, str):
            label = state
        else:
            label = "unknown"
        counts[label] = counts.get(label, 0) + 1
    return counts


def _otel_agent_summary(value: Any) -> Dict[str, Any]:
    """Project the agent summary to the metadata that is safe to export.

    repair_reason.message comes from jsonschema and can quote a model value, so
    OTel carries only its kind. The canonical row keeps the message.
    """
    if not isinstance(value, Mapping):
        return {}
    summary = {
        key: value.get(key)
        for key in (
            "tool_turns", "tools", "status", "repair", "final",
            "fallback", "repair_fallback",
        )
        if key in value
    }
    reason = value.get("repair_reason")
    if isinstance(reason, Mapping) and reason.get("kind"):
        summary["repair_reason_kind"] = reason["kind"]
    return summary


def build_otel_payload(trace_data: Mapping[str, Any]) -> Dict[str, Any]:
    """Convert the canonical trace to an OTLP/HTTP JSON request without source text."""
    job_id = str(trace_data.get("job_id") or "")
    attempt = trace_data.get("attempt")
    trace_id = _otel_id(f"neoflow.extract.trace:{job_id}:{attempt}", 32)
    root_span_id = _otel_id(f"{trace_id}:root", 16)
    context = trace_data.get("context")
    if not isinstance(context, Mapping):
        context = {}
    calls = [call for call in (trace_data.get("calls") or []) if isinstance(call, Mapping)]
    agent = context.get("agent")
    if not isinstance(agent, Mapping):
        agent = {}
    agent_summary = _otel_agent_summary(agent)
    recorded_ns = _otel_unix_nano(trace_data.get("recorded_at")) or time.time_ns()

    trace_attrs = [
        _otel_attr("langfuse.trace.name", "neoflow.extract"),
        _otel_attr("langfuse.session.id", job_id),
        _otel_attr("langfuse.trace.metadata.job_id", job_id),
        _otel_attr("langfuse.trace.metadata.attempt", "" if attempt is None else str(attempt)),
        _otel_attr("langfuse.trace.metadata.trace_version", str(trace_data.get("version") or "")),
        _otel_attr(
            "langfuse.trace.tags",
            ["neoflow", "extract"]
            + ([f"mode:{context.get('mode')}"] if context.get("mode") else [])
            + ([f"coverage:{context.get('coverage')}"] if context.get("coverage") else []),
        ),
    ]

    spans: list[Dict[str, Any]] = []
    starts: list[int] = []
    ends: list[int] = []
    for ordinal, call in enumerate(calls, 1):
        seq = call.get("seq")
        if seq is None:
            seq = ordinal
        call_start = _otel_unix_nano(call.get("started_at")) or recorded_ns
        call_end = call_start + max(_otel_duration_nano(call.get("duration_ms")), 1)
        call_span_id = _otel_id(f"{trace_id}:call:{seq}", 16)
        tool_list = [tool for tool in (call.get("tool_calls") or []) if isinstance(tool, Mapping)]

        call_input = {
            "seq": seq,
            "turn": call.get("turn"),
            "with_tools": call.get("with_tools"),
            "repair": call.get("repair"),
            "agent_done": call.get("agent_done"),
            "prompt_sha256": call.get("prompt_sha256"),
            "prompt_estimated_tokens": call.get("prompt_estimated_tokens"),
            "context_window_tokens": call.get("context_window_tokens"),
            "output_token_limit": call.get("output_token_limit"),
            "tool_turns": call.get("tool_turns"),
        }
        call_output = {
            "finish_reason": call.get("finish_reason"),
            "outcome": call.get("outcome"),
            "content_chars": call.get("content_chars"),
            "reasoning_chars": call.get("reasoning_chars"),
            "request_id": call.get("request_id"),
            "tool_calls": [str(tool.get("name") or "") for tool in tool_list],
        }
        usage = {
            "input": _otel_int(call.get("input_tokens")),
            "output": _otel_int(call.get("output_tokens")),
        }
        usage["total"] = usage["input"] + usage["output"]
        if call.get("cached_input_tokens") is not None:
            usage["input_cached_tokens"] = _otel_int(call.get("cached_input_tokens"))
        if call.get("reasoning_tokens") is not None:
            usage["output_reasoning_tokens"] = _otel_int(call.get("reasoning_tokens"))

        call_attrs = trace_attrs + [
            _otel_attr("langfuse.observation.type", "generation"),
            _otel_attr("langfuse.observation.input", _otel_json(call_input)),
            _otel_attr("langfuse.observation.output", _otel_json(call_output)),
            _otel_attr("langfuse.observation.usage_details", _otel_json(usage)),
        ]
        model = call.get("model")
        if model:
            call_attrs.append(_otel_attr("langfuse.observation.model.name", str(model)))
        status_message = call.get("outcome") or call.get("finish_reason")
        if status_message:
            call_attrs.append(_otel_attr("langfuse.observation.status_message", str(status_message)))
        call_meta_keys = (
            "seq", "turn", "with_tools", "repair", "agent_done", "prompt_sha256",
            "prompt_estimated_tokens", "context_window_tokens", "output_token_limit",
            "tool_turns", "duration_ms", "finish_reason", "outcome", "input_tokens",
            "output_tokens", "reasoning_tokens", "cached_input_tokens", "request_id",
            "content_chars", "reasoning_chars",
        )
        call_attrs += _otel_metadata_attrs({key: call.get(key) for key in call_meta_keys})
        spans.append({
            "traceId": trace_id,
            "spanId": call_span_id,
            "parentSpanId": root_span_id,
            "name": f"extract.call.{seq}",
            "kind": 1,
            "startTimeUnixNano": str(call_start),
            "endTimeUnixNano": str(call_end),
            "attributes": call_attrs,
        })
        starts.append(call_start)
        ends.append(call_end)

        fallback_tool_cursor = call_end
        for tool_index, tool in enumerate(tool_list, 1):
            tool_start = _otel_unix_nano(tool.get("started_at"))
            if tool_start is None:
                tool_start = fallback_tool_cursor
            tool_end = tool_start + max(_otel_duration_nano(tool.get("duration_ms")), 1)
            fallback_tool_cursor = tool_end
            tool_name = str(tool.get("name") or "unknown")
            returned_blocks = tool.get("returned_blocks") or []
            tool_output = {
                "status": tool.get("status"),
                "result_chars": tool.get("result_chars"),
                "delivered": tool.get("delivered"),
                "returned_blocks": returned_blocks,
                "new_block_ids": tool.get("new_block_ids") or [],
                "hit_read_block_ids": tool.get("hit_read_block_ids") or [],
            }
            tool_meta = {
                "status": tool.get("status"),
                "duration_ms": tool.get("duration_ms"),
                "delivered": tool.get("delivered"),
                "hit_read": tool.get("hit_read"),
                "result_chars": tool.get("result_chars"),
                "read_blocks_before": tool.get("read_blocks_before"),
                "seen_blocks_before": tool.get("seen_blocks_before"),
                "read_blocks_after": tool.get("read_blocks_after"),
                "seen_blocks_after": tool.get("seen_blocks_after"),
                "new_block_ids": tool.get("new_block_ids") or [],
                "hit_read_block_ids": tool.get("hit_read_block_ids") or [],
                "returned_blocks": returned_blocks,
            }
            tool_attrs = trace_attrs + [
                _otel_attr("langfuse.observation.type", "tool"),
                _otel_attr("langfuse.observation.input", _otel_json(tool.get("arguments"))),
                _otel_attr("langfuse.observation.output", _otel_json(tool_output)),
                _otel_attr("langfuse.observation.status_message", str(tool.get("status") or "")),
            ] + _otel_metadata_attrs(tool_meta)
            spans.append({
                "traceId": trace_id,
                "spanId": _otel_id(f"{trace_id}:call:{seq}:tool:{tool_index}", 16),
                "parentSpanId": call_span_id,
                "name": f"extract.tool.{seq}.{tool_index}.{tool_name}",
                "kind": 1,
                "startTimeUnixNano": str(tool_start),
                "endTimeUnixNano": str(tool_end),
                "attributes": tool_attrs,
            })
            starts.append(tool_start)
            ends.append(tool_end)

    root_input = {
        "job_id": job_id,
        "attempt": attempt,
        "scope": trace_data.get("scope"),
        "mode": context.get("mode"),
        "coverage": context.get("coverage"),
        "budget_tokens": context.get("budget_tokens"),
        "selection_tokens": context.get("selection_tokens"),
        "selected_pages": context.get("selected_pages") or [],
        "consumed_pages": context.get("consumed_pages") or [],
    }
    root_output = dict(agent_summary)
    root_output["call_count"] = len(calls)
    root_meta = {
        "version": trace_data.get("version"),
        "scope": trace_data.get("scope"),
        "job_id": job_id,
        "attempt": attempt,
        "recorded_at": trace_data.get("recorded_at"),
        "call_count": len(calls),
        "mode": context.get("mode"),
        "coverage": context.get("coverage"),
        "budget_tokens": context.get("budget_tokens"),
        "selection_tokens": context.get("selection_tokens"),
        "selected_pages": context.get("selected_pages") or [],
        "consumed_pages": context.get("consumed_pages") or [],
        "read_state_counts": _read_state_counts(context.get("read_state")),
        "agent": agent_summary,
    }
    root_attrs = trace_attrs + [
        _otel_attr("langfuse.observation.type", "agent"),
        _otel_attr("langfuse.observation.input", _otel_json(root_input)),
        _otel_attr("langfuse.observation.output", _otel_json(root_output)),
    ] + _otel_metadata_attrs(root_meta)
    root_start = min(starts) if starts else recorded_ns
    root_end = max([recorded_ns, *ends])
    if root_end <= root_start:
        root_end = root_start + 1
    spans.insert(0, {
        "traceId": trace_id,
        "spanId": root_span_id,
        "name": "extract",
        "kind": 1,
        "startTimeUnixNano": str(root_start),
        "endTimeUnixNano": str(root_end),
        "attributes": root_attrs,
    })

    return {
        "resourceSpans": [{
            "resource": {"attributes": [
                _otel_attr("service.name", "neoflow-extract"),
                _otel_attr("service.version", EXTRACT_TRACE_VERSION),
            ]},
            "scopeSpans": [{
                "scope": {"name": "neoflow.extract.trace", "version": EXTRACT_TRACE_VERSION},
                "spans": spans,
            }],
        }],
    }


def _otel_client(timeout: float) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=timeout)


async def export_extract_trace_otel(trace_data: Mapping[str, Any]) -> bool:
    """Best-effort Langfuse OTLP export after the canonical row was stored."""
    endpoint = (settings.EXTRACT_TRACE_OTEL_ENDPOINT or "").strip()
    if not settings.EXTRACT_TRACE_ENABLED or not endpoint:
        return False
    project_id = (settings.EXTRACT_TRACE_OTEL_PROJECT_ID or "").strip()
    secret_key = (settings.EXTRACT_TRACE_OTEL_SECRET_KEY or "").strip()
    missing = [
        name for name, value in (
            ("EXTRACT_TRACE_OTEL_PROJECT_ID", project_id),
            ("EXTRACT_TRACE_OTEL_SECRET_KEY", secret_key),
        ) if not value
    ]
    if missing:
        logger.warning(f"Extract trace OTel 未导出：缺少 {', '.join(missing)}")
        return False
    try:
        payload = build_otel_payload(trace_data)
        headers = {
            "Authorization": f"Bearer {secret_key}",
            "langfuse-project-id": project_id,
            "x-langfuse-ingestion-version": "4",
        }
        async with _otel_client(settings.EXTRACT_TRACE_OTEL_TIMEOUT_SECONDS) as client:
            response = await client.post(endpoint, headers=headers, json=payload)
            response.raise_for_status()
        logger.info(
            f"Extract trace OTel 已导出: job_id={trace_data.get('job_id')} "
            f"attempt={trace_data.get('attempt')} status={response.status_code}"
        )
        return True
    except Exception as exc:
        logger.warning(
            f"Extract trace OTel 导出失败（不影响结果）: job_id={trace_data.get('job_id')} "
            f"attempt={trace_data.get('attempt')} error={exc}"
        )
        return False
