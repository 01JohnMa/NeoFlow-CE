"""Small typed stage contracts used while the extraction pipeline is split incrementally."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Generic, Optional, TypeVar

T = TypeVar("T")


class StageKind(str, Enum):
    ESSENTIAL = "essential"
    BOUNDED_OPTIONAL = "bounded_optional"
    CONTROL = "control"


@dataclass(frozen=True)
class StageSpec:
    name: str
    kind: StageKind


@dataclass(frozen=True)
class StageResult(Generic[T]):
    spec: StageSpec
    value: Optional[T] = None
    status: str = "completed"
    reason: Optional[str] = None

    @property
    def is_degraded(self) -> bool:
        return self.status in {"degraded", "failed"}


SOURCE_PLAN = StageSpec("source_plan", StageKind.ESSENTIAL)
CHOOSE_PAGES = StageSpec("choose_pages", StageKind.BOUNDED_OPTIONAL)
PARSE_BIND = StageSpec("parse_bind", StageKind.CONTROL)
LONG_LIST_PLAN = StageSpec("long_list_plan", StageKind.BOUNDED_OPTIONAL)
FIRST_PASS = StageSpec("first_pass", StageKind.ESSENTIAL)
FINALIZE = StageSpec("finalize", StageKind.ESSENTIAL)
LOCATE = StageSpec("locate", StageKind.ESSENTIAL)
CITE = StageSpec("cite", StageKind.BOUNDED_OPTIONAL)
REREAD = StageSpec("reread", StageKind.BOUNDED_OPTIONAL)
SETTLE = StageSpec("settle", StageKind.ESSENTIAL)
