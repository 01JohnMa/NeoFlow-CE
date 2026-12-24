"""Bounded per-run trace for extraction stages and control outcomes."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

TRACE_MAX_STAGES = 32


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class RunTrace:
    profile: Optional[dict[str, Any]] = None
    stages: list[dict[str, Any]] = field(default_factory=list)
    flags: dict[str, Any] = field(default_factory=dict)
    truncated: bool = False

    def stage_start(self, name: str) -> None:
        if len(self.stages) >= TRACE_MAX_STAGES:
            self.truncated = True
            return
        self.stages.append({"name": name, "started_at": _now()})

    def stage_end(self, name: str, *, status: str = "completed", reason: Optional[str] = None) -> None:
        for stage in reversed(self.stages):
            if stage.get("name") == name and "finished_at" not in stage:
                stage["finished_at"] = _now()
                stage["status"] = status
                if reason:
                    stage["reason"] = reason
                return
        self.flags.setdefault("unmatched_stage_end", []).append(name)

    def mark(self, name: str, value: Any = True) -> None:
        self.flags[name] = value

    def to_dict(self) -> dict[str, Any]:
        body: dict[str, Any] = {"stages": self.stages, "flags": self.flags}
        if self.profile is not None:
            body["profile"] = self.profile
        if self.truncated:
            body["truncated"] = True
        return body

    def stable_dict(self) -> dict[str, Any]:
        """Digest input without wall-clock fields: the same execution hashes the same."""
        body = self.to_dict()
        body["stages"] = [
            {key: value for key, value in stage.items() if key not in ("started_at", "finished_at")}
            for stage in self.stages
        ]
        return body
