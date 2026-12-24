"""The Agentic per-document budget for the shared extract agent loop (ADR-0045).

Only Agentic (source_page_routed) has this budget. It keeps the Agentic tool loop
on a whole document, bounded by a shared allowance for tool turns, model calls and
tokens. Normal (full_document) and Agentic Plus (agentic_source_page_routed) stay
on their ADR-0040 paths.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, List, Mapping, Optional

AGENTIC_BUDGET_VERSION = "agentic-budget-v1"


class AgenticBudgetError(ValueError):
    """Raised when an Agentic budget definition is malformed."""


@dataclass(frozen=True)
class AgenticBudget:
    strategy: str
    tool_turns: int
    max_calls: int
    max_tokens: int

    def __post_init__(self) -> None:
        for field_name in ("tool_turns", "max_calls", "max_tokens"):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise AgenticBudgetError(f"agentic budget {field_name} must be a non-negative integer")


# ADR-0045: Agentic has a budget. Normal and Agentic Plus have no entry.
AGENTIC_BUDGETS = {
    "source_page_routed": AgenticBudget("source_page_routed", 3, 8, 200_000),
}


def agentic_budget_for_strategy(strategy: Optional[str]) -> Optional[AgenticBudget]:
    """Return the Agentic budget for a strategy, or None for any other strategy."""
    if not isinstance(strategy, str):
        return None
    return AGENTIC_BUDGETS.get(strategy)


def _sum_tokens(calls: List[Mapping[str, Any]], field: str) -> int:
    return sum(
        value for item in calls
        if isinstance(value := item.get(field), int) and not isinstance(value, bool)
    )


def agentic_budget_exhausted(budget: AgenticBudget, calls: List[Mapping[str, Any]]) -> bool:
    """True once the attempt reached either budget. Further tool turns stop.

    The budget stops only the tool loop: it does not stop answering, citations or
    the reread.
    """

    return len(calls) >= budget.max_calls or (
        _sum_tokens(calls, "input_tokens") + _sum_tokens(calls, "output_tokens")
    ) >= budget.max_tokens


def agentic_budget_usage(budget: AgenticBudget, calls: List[Mapping[str, Any]]) -> dict[str, Any]:
    """Public, JSON-safe attribution of what the budget allowed and what was spent."""
    input_tokens = _sum_tokens(calls, "input_tokens")
    output_tokens = _sum_tokens(calls, "output_tokens")
    total_tokens = input_tokens + output_tokens
    exhausted_by: List[str] = []
    if len(calls) >= budget.max_calls:
        exhausted_by.append("calls")
    if total_tokens >= budget.max_tokens:
        exhausted_by.append("tokens")
    return {
        "version": AGENTIC_BUDGET_VERSION,
        "strategy": budget.strategy,
        "limits": {
            "tool_turns": budget.tool_turns,
            "max_calls": budget.max_calls,
            "max_tokens": budget.max_tokens,
        },
        "used": {
            "calls": len(calls),
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": total_tokens,
        },
        "exhausted": bool(exhausted_by),
        "exhausted_by": exhausted_by,
    }
