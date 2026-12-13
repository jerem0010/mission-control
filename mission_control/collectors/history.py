"""Normalize execution and activity metadata from Codex thread history."""

import json
import sqlite3
from pathlib import Path

from mission_control.telemetry import ActivityEvent, CommunicationEvent, SourceRef, Turn

from .common import Collection, count, scoped_id, text, timestamp, turn_id
from .sqlite_support import RowWindow, columns, select_rows, snapshot

SOURCE = "history_sqlite"
TURN_FIELDS = {
    "thread_id": ("thread_id",),
    "turn_id": ("turn_id", "id"),
    "status": ("status",),
    "started_at": ("started_at",),
    "started_at_ms": ("started_at_ms",),
    "ended_at": ("completed_at", "ended_at"),
    "ended_at_ms": ("completed_at_ms", "ended_at_ms"),
    "duration_ms": ("duration_ms",),
}
ITEM_FIELDS = {
    "thread_id": ("thread_id",),
    "turn_id": ("turn_id",),
    "item_id": ("item_id", "id"),
    "kind": ("item_type",),
    "created_at_ms": ("created_at_ms",),
    "started_at_ms": ("started_at_ms",),
    "occurred_at": ("occurred_at",),
}
ITEM_METADATA = {
    "sender": "senderThreadId",
    "receivers": "receiverThreadIds",
    "operation": "tool",
    "status": "status",
    "model": "model",
    "reasoning_effort": "reasoningEffort",
    "target": "threadId",
}
STATUS = {
    "running": "running",
    "inProgress": "running",
    "in_progress": "running",
    "completed": "completed",
    "failed": "failed",
    "cancelled": "cancelled",
    "canceled": "cancelled",
    "interrupted": "interrupted",
}
OPERATION = {
    "sendInput": "send_input",
    "send_input": "send_input",
    "spawnAgent": "spawn_agent",
    "spawn_agent": "spawn_agent",
    "wait": "wait",
    "waitAgent": "wait",
    "wait_agent": "wait",
    "closeAgent": "close_agent",
    "close_agent": "close_agent",
    "resumeAgent": "resume_agent",
    "resume_agent": "resume_agent",
}
ACTIVITY_KINDS = {
    "subAgentActivity": "sub_agent_activity",
    "collabAgentToolCall": "collab_agent_tool_call",
    "commandExecution": "command_execution",
    "agentMessage": "agent_message",
}


def _source_ref(record_type: str, key: str, version: str) -> SourceRef:
    return SourceRef(source=SOURCE, record_type=record_type, record_key=key, schema_version=version)


def _collect_turns(connection: sqlite3.Connection, result: Collection, window: RowWindow | None) -> None:
    available = columns(connection, "thread_turns")
    if "thread_id" not in available or not ({"turn_id", "id"} & available):
        result.issue(SOURCE, "unsupported_schema")
        return
    version = "history-v1" if "turn_id" in available else "synthetic-v1"
    seen: set[str] = set()
    for row in select_rows(connection, "thread_turns", available, TURN_FIELDS, window=window):
        thread = text(row["thread_id"])
        native_id = text(row["turn_id"])
        if not thread or not native_id:
            result.issue(SOURCE, "invalid_row")
            continue
        identity = turn_id(thread, native_id)
        if identity in seen:
            result.issue(SOURCE, "invalid_row")
            continue
        seen.add(identity)
        started = (
            timestamp(row["started_at_ms"], "ms")
            or timestamp(row["started_at"], "s")
            or timestamp(row["started_at"], "iso")
        )
        ended = (
            timestamp(row["ended_at_ms"], "ms")
            or timestamp(row["ended_at"], "s")
            or timestamp(row["ended_at"], "iso")
        )
        result.turns.append(
            Turn(
                id=identity,
                agent_id=thread,
                native_id=native_id,
                status=STATUS.get(text(row["status"])),
                started_at=started,
                ended_at=ended,
                duration_ms=count(row["duration_ms"]),
                sources=(_source_ref("thread_turns", identity, version),),
            )
        )


def _item_json_projection(connection: sqlite3.Connection, result: Collection) -> tuple[str, ...]:
    """Push field selection into SQLite so raw messages and command text do not leave it."""

    try:
        connection.execute("SELECT json_valid('{}')").fetchone()
    except sqlite3.OperationalError:
        result.issue(SOURCE, "json_features_unavailable")
        return ()
    eligible = """item_type IN ('subAgentActivity', 'collabAgentToolCall')"""
    valid = f"{eligible} AND json_valid(item_json)"
    return (
        f"CASE WHEN {eligible} THEN json_valid(item_json) END AS valid_metadata",
        *(
            f"""CASE WHEN {valid} THEN json_extract(item_json, '$.{field}') END AS "{alias}" """
            for alias, field in ITEM_METADATA.items()
        ),
    )


def _recipients(value: object) -> tuple[str, ...] | None:
    if not isinstance(value, str):
        return None
    try:
        decoded = json.loads(value)
    except (ValueError, RecursionError):
        return None
    if not isinstance(decoded, list):
        return None
    return tuple(dict.fromkeys(recipient for item in decoded if (recipient := text(item)) is not None))


def _collect_items(connection: sqlite3.Connection, result: Collection, window: RowWindow | None) -> None:
    available = columns(connection, "thread_items")
    if not {"thread_id", "item_type"} <= available or not ({"item_id", "id"} & available):
        result.issue(SOURCE, "unsupported_schema")
        return
    version = "history-v1" if "item_id" in available else "synthetic-v1"
    metadata = _item_json_projection(connection, result) if "item_json" in available else ()
    seen: set[str] = set()
    for row in select_rows(
        connection, "thread_items", available, ITEM_FIELDS, extra_sql=metadata, window=window
    ):
        thread = text(row["thread_id"])
        native_turn = text(row["turn_id"])
        native_item = text(row["item_id"])
        raw_kind = text(row["kind"])
        if not thread or not native_item or not raw_kind:
            result.issue(SOURCE, "invalid_row")
            continue
        identity = scoped_id(thread, native_turn or "", native_item)
        if identity in seen:
            result.issue(SOURCE, "invalid_row")
            continue
        seen.add(identity)
        turn = turn_id(thread, native_turn) if native_turn is not None else None
        observed = (
            timestamp(row["created_at_ms"], "ms")
            or timestamp(row["started_at_ms"], "ms")
            or timestamp(row["occurred_at"], "iso")
        )
        source = (_source_ref("thread_items", identity, version),)
        sender = operation = status = model = effort = None
        related = None
        if metadata and raw_kind in ("subAgentActivity", "collabAgentToolCall"):
            if row["valid_metadata"] == 0:
                result.issue(SOURCE, "invalid_item_metadata")
            sender = text(row["sender"])
            operation = OPERATION.get(text(row["operation"]))
            status = STATUS.get(text(row["status"]))
            model = text(row["model"])
            effort = text(row["reasoning_effort"])
            if raw_kind == "collabAgentToolCall":
                related = _recipients(row["receivers"])
            elif target := text(row["target"]):
                related = (target,)
        result.activity_events.append(
            ActivityEvent(
                id=scoped_id("history", identity),
                agent_id=thread,
                turn_id=turn,
                kind=ACTIVITY_KINDS.get(raw_kind, raw_kind),
                occurred_at=observed,
                native_id=native_item,
                related_agent_ids=related,
                status=status,
                operation=operation,
                model=model,
                reasoning_effort=effort,
                sources=source,
            )
        )
        if raw_kind == "collabAgentToolCall" and operation == "send_input" and status == "completed":
            receivers = related if related is not None else (None,)
            for recipient in receivers:
                result.communication_events.append(
                    CommunicationEvent(
                        id=scoped_id("history", identity, recipient or ""),
                        sender_agent_id=sender,
                        recipient_agent_id=recipient,
                        turn_id=turn,
                        kind=operation,
                        occurred_at=observed,
                        sources=source,
                    )
                )


def collect_history(path: Path, *, row_limit: int | None = None) -> Collection:
    """Read one SQLite snapshot, independently of State availability."""

    result = Collection()
    window = RowWindow(row_limit, result, SOURCE) if row_limit is not None else None
    with snapshot(path, result, SOURCE) as connection:
        if connection is not None:
            _collect_turns(connection, result, window)
            _collect_items(connection, result, window)
    return result
