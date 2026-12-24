"""Versioned extraction strategy policy, independent of runtime observations."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from typing import Any, Mapping

from config.settings import settings

PROFILE_VERSION = "strategy-profile-v1"
SUPPORTED_PROFILE_VERSIONS = frozenset({PROFILE_VERSION})
AGENTIC_TOOL_STRATEGIES = frozenset({"source_page_routed", "agentic_source_page_routed"})
POLICY_FIELDS = (
    "thinking", "page_agent", "first_pass_tools", "tool_turns",
    "tool_reserve_tokens", "long_lists", "reread_rounds",
)


class StrategyProfileError(ValueError):
    """Raised when a frozen strategy profile is missing or unknown."""


@dataclass(frozen=True)
class StrategyProfile:
    version: str
    strategy: str
    thinking: str
    page_agent: bool
    first_pass_tools: bool
    tool_turns: int
    tool_reserve_tokens: int
    long_lists: bool
    reread_rounds: int

    def __post_init__(self) -> None:
        if self.version not in SUPPORTED_PROFILE_VERSIONS:
            raise StrategyProfileError(f"unknown strategy profile: {self.version}")
        if not isinstance(self.strategy, str) or not self.strategy:
            raise StrategyProfileError("strategy profile requires strategy")
        if not isinstance(self.thinking, str):
            raise StrategyProfileError("strategy profile thinking must be a string")
        for name in ("page_agent", "first_pass_tools", "long_lists"):
            if not isinstance(getattr(self, name), bool):
                raise StrategyProfileError(f"strategy profile {name} must be a boolean")
        for name in ("tool_turns", "tool_reserve_tokens", "reread_rounds"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise StrategyProfileError("strategy profile limits must be non-negative integers")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def digest(self) -> str:
        payload = json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def envelope(self) -> dict[str, Any]:
        return {"version": self.version, "sha256": self.digest(), "policy": self.to_dict()}


def _first_pass_tools(strategy: str, target: Any, settings_obj: Any) -> bool:
    """ADR-0040: tools belong to the two Agentic tiers and are independent of thinking."""
    return (
        bool(getattr(settings_obj, "EXTRACT_AGENT_TOOLS", False))
        and target == "per_doc"
        and strategy in AGENTIC_TOOL_STRATEGIES
    )


def resolve_strategy_profile(
    spec: Mapping[str, Any],
    *,
    settings_obj: Any = settings,
) -> StrategyProfile:
    """Resolve the current behavior into one versioned policy object.

    Runtime window, output cap, temperature and model identity intentionally stay
    outside this object; they describe the deployment that actually ran.
    """
    frozen = spec.get("strategy_profile")
    if isinstance(frozen, Mapping):
        version = str(frozen.get("version") or "")
        if version not in SUPPORTED_PROFILE_VERSIONS:
            raise StrategyProfileError(f"unknown strategy profile: {version}")
        policy = frozen.get("policy")
        if not isinstance(policy, Mapping):
            raise StrategyProfileError("strategy profile policy is missing")
        strategy = policy.get("strategy")
        if not isinstance(strategy, str) or not strategy:
            raise StrategyProfileError("strategy profile strategy is missing")
        if policy.get("version") not in (None, version):
            raise StrategyProfileError("strategy profile version mismatch")
        expected = StrategyProfile(version=version, strategy=strategy, **_policy_values(policy))
        supplied_hash = frozen.get("sha256")
        if not isinstance(supplied_hash, str) or supplied_hash != expected.digest():
            raise StrategyProfileError("strategy profile hash mismatch")
        return expected

    params = spec.get("effective_params") if isinstance(spec.get("effective_params"), Mapping) else spec
    strategy = params.get("extraction_strategy", "full_document")
    thinking = params.get("thinking", getattr(settings_obj, "EXTRACT_THINKING", "auto"))
    if thinking is None:
        thinking = getattr(settings_obj, "EXTRACT_THINKING", "auto")
    if not isinstance(thinking, str):
        raise StrategyProfileError("strategy profile thinking must be a string")
    strategy = str(strategy)
    return StrategyProfile(
        version=PROFILE_VERSION,
        strategy=strategy,
        **_policy_values({
            "thinking": thinking,
            "page_agent": True,
            "first_pass_tools": _first_pass_tools(strategy, params.get("target", "per_doc"), settings_obj),
            "tool_turns": 6,
            "tool_reserve_tokens": 24_000,
            "long_lists": True,
            "reread_rounds": 1,
        }),
    )


def _policy_values(policy: Mapping[str, Any]) -> dict[str, Any]:
    missing = [key for key in POLICY_FIELDS if key not in policy]
    if missing:
        raise StrategyProfileError(f"strategy profile missing: {', '.join(missing)}")
    extra = sorted(set(policy) - set(POLICY_FIELDS) - {"strategy", "version"})
    if extra:
        raise StrategyProfileError(f"strategy profile has unknown fields: {', '.join(extra)}")
    return {key: policy[key] for key in POLICY_FIELDS}
