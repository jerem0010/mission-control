"""Shared types and normalization for the local collectors."""

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from mission_control.telemetry import (
    ActivityEvent,
    Agent,
    AgentEdge,
    CommunicationEvent,
    Project,
    Session,
    TokenUsage,
    Turn,
)

Source = Literal["state_sqlite", "history_sqlite", "session_jsonl"]


@dataclass
class Issue:
    source: Source
    code: str
    count: int = 1


@dataclass
class Collection:
    projects: list[Project] = field(default_factory=list)
    sessions: list[Session] = field(default_factory=list)
    agents: list[Agent] = field(default_factory=list)
    agent_edges: list[AgentEdge] = field(default_factory=list)
    turns: list[Turn] = field(default_factory=list)
    activity_events: list[ActivityEvent] = field(default_factory=list)
    communication_events: list[CommunicationEvent] = field(default_factory=list)
    token_usage: list[TokenUsage] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)
    rollouts: dict[str, Path] = field(default_factory=dict, repr=False)

    def issue(self, source: Source, code: str, count: int = 1) -> None:
        for item in self.issues:
            if item.source == source and item.code == code:
                item.count += count
                return
        self.issues.append(Issue(source, code, count))


def text(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return value


def count(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def timestamp(
    value: object, unit: Literal["ms", "s", "iso"] | None = None
) -> datetime | None:
    try:
        if isinstance(value, str) and unit in (None, "iso"):
            parsed = datetime.fromisoformat(
                value[:-1] + "+00:00" if value.endswith("Z") else value
            )
            return parsed.astimezone(timezone.utc) if parsed.utcoffset() is not None else None
        if type(value) in (int, float) and unit in ("ms", "s"):
            return datetime.fromtimestamp(value / (1000 if unit == "ms" else 1), timezone.utc)
    except (ValueError, OverflowError, OSError):
        pass
    return None


def scoped_id(*parts: str) -> str:
    return json.dumps(parts, ensure_ascii=True, separators=(",", ":"))


def turn_id(thread_id: str, native_id: str) -> str:
    return scoped_id(thread_id, native_id)
