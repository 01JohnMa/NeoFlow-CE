"""Bounded, credential-free diagnostics for comparing Extract executions.

These fingerprints identify inputs/settings, not a reproducible model or code
artifact. Provider revisions, failed calls and agent tool turns are not captured.
"""
import hashlib
import json


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":")).encode("utf-8")).hexdigest()


def execution_profile(settings, thinking=None):
    # Explicit allowlist: never serialize Settings, connection URLs or credentials.
    profile = {
        "format_version": "1",
        "temperature": settings.EXTRACT_TEMPERATURE,
        "thinking": (settings.EXTRACT_THINKING if thinking is None else thinking) or None,
        "context_window_tokens": settings.LLM_CONTEXT_WINDOW_TOKENS,
        "max_output_tokens": settings.LLM_MAX_OUTPUT_TOKENS,
        "output_reserve_tokens": settings.EXTRACT_OUTPUT_RESERVE_TOKENS,
        "thinking_budget_tokens": settings.EXTRACT_THINKING_BUDGET_TOKENS,
        "min_source_budget_tokens": settings.EXTRACT_MIN_SOURCE_BUDGET_TOKENS,
        "unit_concurrency": settings.EXTRACT_UNIT_CONCURRENCY,
        "max_requests_per_job": settings.EXTRACT_MAX_REQUESTS_PER_JOB,
        "timeout_seconds": settings.EXTRACT_TIMEOUT_SECONDS,
    }
    return {**profile, "sha256": fingerprint(profile)}
