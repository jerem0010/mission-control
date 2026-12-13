"""Incremental, read-only normalization of Codex rollout JSONL files."""

import errno
import hashlib
import heapq
import itertools
import json
import os
import stat
from collections import Counter
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import BinaryIO

from mission_control.telemetry import (
    ActivityEvent,
    Agent,
    AgentEdge,
    CommunicationEvent,
    Session,
    SourceRef,
    TokenUsage,
    Turn,
)

from .common import Collection, count, scoped_id, text, timestamp, turn_id

_SOURCE = "session_jsonl"
_COUNTERS = (
    "input_tokens",
    "cached_input_tokens",
    "uncached_input_tokens",
    "cache_write_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
    "total_tokens",
)
_SCOPES = {
    "usage": "usage",
    "turn_token_usage": "turn",
    "thread_token_usage": "thread",
}
_TURN_EVENTS = {
    "task_started": "running",
    "turn_started": "running",
    "task_complete": "completed",
    "turn_complete": "completed",
    "turn_completed": "completed",
    "turn_aborted": "interrupted",
}
_EVENT_KINDS = {
    "task_started": "turn_started",
    "task_complete": "turn_completed",
    "turn_complete": "turn_completed",
    "turn_aborted": "turn_interrupted",
    "thread_settings_applied": "thread_settings_applied",
    "item_started": "item_started",
    "item_completed": "item_completed",
    "collab_agent_spawn_end": "sub_agent_activity",
    "collab_agent_interaction_end": "sub_agent_activity",
    "agent_message": "agent_message",
}
_RESPONSE_KINDS = {
    "message": "message",
    "agent_message": "agent_message",
    "reasoning": "reasoning",
    "function_call": "function_call",
    "function_call_output": "function_call_output",
    "custom_tool_call": "custom_tool_call",
    "custom_tool_call_output": "custom_tool_call_output",
    "configuration_update": "configuration_update",
    "additional_tools": "additional_tools",
}
_COMMUNICATION_KINDS = {"delegate", "send_input", "message", "notification"}


def _object(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _counts(value: object) -> dict[str, int | None]:
    fields = _object(value)
    counters = {key: count(fields.get(key)) for key in _COUNTERS}
    entered = counters["input_tokens"]
    cached = counters["cached_input_tokens"]
    uncached = counters["uncached_input_tokens"]
    if entered is not None and cached is not None:
        if cached > entered:
            counters["cached_input_tokens"] = None
        else:
            # A coherent included-cache count can supply a missing partition.
            if uncached is None:
                counters["uncached_input_tokens"] = entered - cached
            elif uncached != entered - cached:
                counters["uncached_input_tokens"] = None
    uncached = counters["uncached_input_tokens"]
    if entered is not None and uncached is not None and uncached > entered:
        counters["uncached_input_tokens"] = None
    output = counters["output_tokens"]
    reasoning = counters["reasoning_output_tokens"]
    if output is not None and reasoning is not None and reasoning > output:
        counters["reasoning_output_tokens"] = None
    return counters


def _name_digest(relative: Path) -> str:
    return hashlib.sha256(os.fsencode(relative.as_posix())).hexdigest()


def _fingerprint(handle: BinaryIO, end: int) -> bytes:
    span = 256
    digest = hashlib.blake2b(digest_size=16)
    handle.seek(0)
    digest.update(handle.read(min(end, span)))
    if end > span:
        handle.seek(max(span, end - span))
        digest.update(handle.read(end - handle.tell()))
    return digest.digest()


def _source(kind: str, key: str, *, enveloped: bool) -> SourceRef:
    return SourceRef(
        source=_SOURCE,
        record_type=kind,
        record_key=key,
        schema_version="rollout-envelope" if enveloped else "rollout-flat",
    )


def _newer_token(first: TokenUsage, second: TokenUsage) -> TokenUsage:
    if first.stream_id == second.stream_id:
        if (
            first.source_ordinal is not None
            and second.source_ordinal is not None
            and second.source_ordinal > first.source_ordinal
        ):
            return second
    elif first.observed_at and second.observed_at and second.observed_at > first.observed_at:
        return second
    return first


def _conflicting_tokens(first: TokenUsage, second: TokenUsage) -> bool:
    for name in (*_COUNTERS, "turn_id"):
        before = getattr(first, name)
        after = getattr(second, name)
        if before is not None and after is not None and before != after:
            return True
    return False


def _remember_token(
    records: dict[str, TokenUsage],
    rejected: set[str],
    ambiguous: set[str],
    row: TokenUsage,
) -> bool:
    key = row.id
    if key in rejected:
        return False
    previous = records.get(key)
    if previous is None and key not in ambiguous:
        records[key] = row
        return False
    conflict = previous is not None and _conflicting_tokens(previous, row)
    if conflict and row.scope == "usage":
        records.pop(key)
        rejected.add(key)
        return True
    if conflict or key in ambiguous:
        # Keep the cumulative position visible so readers cannot fall back to an
        # older known value and mistake it for the latest snapshot.
        anchor = _newer_token(previous, row) if previous else row
        records[key] = anchor.model_copy(update=dict.fromkeys(_COUNTERS))
        ambiguous.add(key)
    return conflict


@dataclass
class _Stream:
    identity: tuple[int, int]
    stream_id: str
    hint: str | None
    offset: int = 0
    lines: int = 0
    stamp: tuple[int, int, int] | None = None
    fingerprint: bytes = b""
    incomplete: bool = False
    thread: str | None = None
    inherited_threads: set[str] = field(default_factory=set)
    history_start: int | None = None
    active_turn: str | None = None
    agents: dict[str, Agent] = field(default_factory=dict)
    sessions: dict[str, Session] = field(default_factory=dict)
    edges: dict[str, AgentEdge] = field(default_factory=dict)
    turns: dict[str, Turn] = field(default_factory=dict)
    activities: dict[str, ActivityEvent] = field(default_factory=dict)
    communications: dict[str, CommunicationEvent] = field(default_factory=dict)
    tokens: dict[str, TokenUsage] = field(default_factory=dict)
    legacy: dict[str, TokenUsage] = field(default_factory=dict)
    legacy_totals: dict[str, dict[str, int | None]] = field(default_factory=dict)
    token_conflicts: set[str] = field(default_factory=set)
    ambiguous_totals: set[str] = field(default_factory=set)
    issues: Counter = field(default_factory=Counter)

    def token(self, row: TokenUsage, *, legacy: bool = False) -> None:
        target = self.legacy if legacy else self.tokens
        if _remember_token(target, self.token_conflicts, self.ambiguous_totals, row):
            self.issues["conflicting_observation"] += 1

    def keep_latest(self, limit: int) -> None:
        windows = (
            (self.agents, limit),
            (self.sessions, limit),
            (self.edges, limit),
            (self.turns, limit),
            (self.activities, limit),
            (self.communications, limit),
            (self.tokens, 3 * limit),
            (self.legacy, 2 * limit),
            (self.legacy_totals, limit),
        )
        for records, capacity in windows:
            while len(records) > capacity:
                key = next(iter(records))
                del records[key]
                if records is self.tokens or records is self.legacy:
                    self.ambiguous_totals.discard(key)
                self.issues["rollout_records_limited"] = 1
        for remembered in (self.token_conflicts, self.inherited_threads):
            while len(remembered) > limit:
                remembered.pop()
                self.issues["rollout_records_limited"] = 1


@dataclass(frozen=True)
class _Record:
    kind: str
    body: dict
    thread: str | None
    native_turn: str | None
    occurred: datetime | None
    ordinal: int
    key: str
    native_id: str | None
    enveloped: bool

    @property
    def source(self) -> SourceRef:
        return _source(self.kind, self.key, enveloped=self.enveloped)

    @property
    def turn(self) -> str | None:
        return turn_id(self.thread, self.native_turn) if self.thread and self.native_turn else None


def _meta(stream: _Stream, record: _Record) -> None:
    data = record.body
    native = text(data.get("id")) or text(data.get("thread_id"))
    if not native:
        stream.issues["missing_thread_id"] += 1
        return
    if stream.thread is not None and stream.thread != native:
        if native not in stream.inherited_threads:
            stream.issues["conflicting_thread_id"] += 1
        return
    if stream.hint and stream.hint != native and stream.thread is None:
        stream.issues["conflicting_thread_id"] += 1
    stream.thread = native
    source = (record.source,)
    spawn = _object(_object(_object(data.get("source")).get("subagent")).get("thread_spawn"))
    parent = text(data.get("parent_thread_id"))
    spawn_parent = text(spawn.get("parent_thread_id"))
    if parent and spawn_parent and parent != spawn_parent:
        stream.issues["conflicting_parent"] += 1
        parent = None
    else:
        parent = parent or spawn_parent
    session = text(data.get("session_id"))
    if parent == native or (parent and session == native):
        stream.issues["conflicting_parent"] += 1
        if parent == native:
            parent = None
        session = None
    for inherited in (parent, text(data.get("forked_from_id")), session):
        if inherited and inherited != native:
            stream.inherited_threads.add(inherited)
    history_start = count(data.get("subagent_history_start_ordinal"))
    if stream.history_start is None:
        stream.history_start = history_start
    stream.agents[native] = Agent(
        id=native,
        sources=source,
        thread_id=native,
        session_id=session,
        instance_name=text(data.get("agent_nickname")) or text(spawn.get("agent_nickname")),
        specialization=text(data.get("agent_role")) or text(spawn.get("agent_role")),
        cwd=text(data.get("cwd")),
    )
    if session == native:
        stream.sessions[native] = Session(
            id=native,
            sources=source,
            root_agent_id=native,
            started_at=timestamp(data.get("timestamp")) or record.occurred,
        )
    if parent:
        edge_id = scoped_id(parent, native)
        stream.edges[edge_id] = AgentEdge(
            id=edge_id, sources=source, parent_agent_id=parent, child_agent_id=native
        )


def _usage(
    stream: _Stream,
    record: _Record,
    values: dict[str, int | None],
    scope: str,
    *,
    legacy: bool = False,
) -> None:
    if all(value is None for value in values.values()):
        return
    response = None if legacy else text(record.body.get("response_id"))
    identity = scoped_id("response", response) if response else record.key
    row = TokenUsage(
        id=scoped_id(
            "legacy" if legacy else "native", record.thread or stream.stream_id, identity, scope
        ),
        sources=(record.source,),
        thread_id=record.thread,
        agent_id=record.thread,
        turn_id=record.turn,
        response_id=response,
        source_ordinal=record.ordinal,
        stream_id=stream.stream_id,
        scope=scope,
        observed_at=record.occurred,
        **values,
    )
    stream.token(row, legacy=legacy)


def _legacy_usage(stream: _Stream, record: _Record) -> None:
    info = _object(record.body.get("info"))
    total = _counts(info.get("total_token_usage"))
    if all(value is None for value in total.values()):
        return
    key = record.thread or ""
    previous = stream.legacy_totals.get(key)
    if previous == total:
        return
    stream.legacy_totals[key] = total
    _usage(stream, record, total, "thread", legacy=True)
    last = _counts(info.get("last_token_usage"))
    before = previous.get("total_tokens") if previous is not None else None
    after = total.get("total_tokens")
    last_total = last.get("total_tokens")
    if previous is None or (
        before is not None and after is not None and after > before and after - before == last_total
    ):
        # After the first observed point, require evidence of a new contribution.
        _usage(stream, record, last, "usage", legacy=True)


def _turn_event(stream: _Stream, record: _Record, status: str) -> None:
    if not record.thread or not record.native_turn:
        return
    data = record.body
    key = turn_id(record.thread, record.native_turn)
    previous = stream.turns.get(key)
    started = timestamp(data.get("started_at"), "s") or timestamp(data.get("started_at"))
    ended = timestamp(data.get("completed_at"), "s") or timestamp(data.get("completed_at"))
    duration = count(data.get("duration_ms"))
    if status == "completed" and data.get("error") is not None:
        status = "failed"
    source = record.source
    sources = previous.sources if previous else (source,)
    if source not in sources:
        # A turn can be reported repeatedly even when the history window is full.
        sources = (sources[0], source)
    stream.turns[key] = Turn(
        id=key,
        native_id=record.native_turn,
        sources=sources,
        agent_id=record.thread,
        status=status,
        started_at=started or (previous.started_at if previous else None),
        ended_at=ended or (previous.ended_at if previous else None),
        duration_ms=duration if duration is not None else previous.duration_ms if previous else None,
    )
    if status == "running":
        stream.active_turn = record.native_turn
    elif stream.active_turn == record.native_turn:
        stream.active_turn = None


def _communication(stream: _Stream, record: _Record) -> None:
    data = record.body
    sender = text(data.get("sender_thread_id"))
    recipients = data.get("recipient_thread_ids")
    if isinstance(recipients, list):
        parties = sorted({value for entry in recipients if (value := text(entry)) is not None})
    else:
        parties = []
    if not parties:
        parties = [text(data.get("recipient_thread_id"))]
    kind = text(data.get("kind"))
    trigger = data.get("trigger_turn")
    for recipient in parties:
        key = scoped_id(record.thread or stream.stream_id, record.key, recipient or "")
        stream.communications.setdefault(
            key,
            CommunicationEvent(
                id=key,
                sources=(record.source,),
                sender_agent_id=sender,
                recipient_agent_id=recipient,
                turn_id=record.turn,
                kind=kind if kind in _COMMUNICATION_KINDS else None,
                occurred_at=record.occurred,
                trigger_turn=trigger if type(trigger) is bool else None,
            ),
        )


def _record(stream: _Stream, row: dict, line_offset: int) -> None:
    kind = text(row.get("type"))
    if kind not in {
        "session_meta", "token_usage_record", "event_msg", "response_item",
        "inter_agent_communication_metadata", "turn_context",
    }:
        return
    enveloped = isinstance(row.get("payload"), dict)
    payload = _object(row.get("payload"))
    # Flat logs put identifiers and counters alongside the type, sometimes with an
    # additional payload describing the event. Enveloped logs keep them together.
    data = {**row, **payload}
    native_id = text(row.get("id")) or text(payload.get("id"))
    explicit_ordinal = count(row.get("ordinal"))
    if (
        kind != "session_meta"
        and explicit_ordinal is not None
        and stream.history_start is not None
        and explicit_ordinal < stream.history_start
    ):
        return
    ordinal = explicit_ordinal if explicit_ordinal is not None else stream.lines
    thread = text(data.get("thread_id")) or stream.thread or stream.hint
    subtype = text(payload.get("type")) or text(row.get("event_type"))
    # A terminal event cannot be safely assigned to the last active turn when
    # a different native turn has already started.
    native_turn = text(data.get("turn_id"))
    if native_turn is None and kind != "turn_context" and subtype not in _TURN_EVENTS:
        native_turn = stream.active_turn
    if kind == "session_meta":
        key = scoped_id("meta", native_id or text(data.get("thread_id")) or stream.stream_id)
    elif native_id:
        key = scoped_id(kind, "id", native_id)
    elif explicit_ordinal is not None:
        key = scoped_id(kind, "ordinal", stream.stream_id, str(explicit_ordinal))
    else:
        key = scoped_id(kind, "offset", stream.stream_id, str(line_offset))
    record = _Record(
        kind, data, thread, native_turn, timestamp(row.get("timestamp") or payload.get("timestamp")),
        ordinal, key, native_id, enveloped,
    )
    if kind == "session_meta":
        _meta(stream, record)
    elif kind == "turn_context":
        if native_turn:
            stream.active_turn = native_turn
    elif kind == "token_usage_record":
        for field, scope in _SCOPES.items():
            _usage(stream, record, _counts(data.get(field)), scope)
    elif kind == "event_msg" and subtype == "token_count":
        _legacy_usage(stream, record)
    elif kind == "inter_agent_communication_metadata":
        _communication(stream, record)
    else:
        if kind == "event_msg" and subtype in _TURN_EVENTS:
            _turn_event(stream, record, _TURN_EVENTS[subtype])
        kinds = _EVENT_KINDS if kind == "event_msg" else _RESPONSE_KINDS
        activity_id = scoped_id(thread or stream.stream_id, key)
        stream.activities.setdefault(
            activity_id,
            ActivityEvent(
                id=activity_id,
                native_id=native_id,
                sources=(record.source,),
                agent_id=thread,
                turn_id=record.turn,
                kind=kinds.get(subtype, kind),
                occurred_at=record.occurred,
            ),
        )


@contextmanager
def _open(root: Path, relative: Path):
    """Open only regular files, refusing symlinks at each step under root."""
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(root, dir_flags)
    try:
        for part in relative.parts[:-1]:
            child = os.open(part, dir_flags, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(
            relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
        )
        with os.fdopen(fd, "rb") as handle:
            status = os.fstat(handle.fileno())
            if not stat.S_ISREG(status.st_mode):
                raise ValueError("rollout is not a regular file")
            yield handle, status
    finally:
        os.close(directory)


class RolloutCollector:
    """Keep one in-memory cursor and normalized observations per rollout."""

    def __init__(
        self, sessions_root: Path, *, stream_limit: int | None = None,
        record_limit: int | None = None, line_limit: int | None = None,
    ):
        path = Path(sessions_root).expanduser().absolute()
        self._requested_root = path
        self._root = path if path.parent.is_symlink() else path.parent.resolve() / path.name
        self._streams: dict[Path, _Stream] = {}
        self._stream_limit = stream_limit
        self._record_limit = record_limit
        self._line_limit = line_limit

    def _relative(self, candidate: Path) -> Path | None:
        if not candidate.is_absolute():
            candidate = self._root / candidate
        try:
            relative = candidate.relative_to(self._root)
        except ValueError:
            try:
                relative = candidate.relative_to(self._requested_root)
            except ValueError:
                return None
        if ".." in relative.parts or relative.suffix != ".jsonl":
            return None
        return relative

    def _read(self, relative: Path, hint: str | None) -> _Stream:
        with _open(self._root, relative) as (handle, status):
            identity = (status.st_dev, status.st_ino)
            stamp = (status.st_size, status.st_mtime_ns, status.st_ctime_ns)
            stream = self._streams.get(relative)
            if stream is not None and stream.identity == identity and stream.hint == hint:
                if stream.stamp == stamp:
                    return stream
                if status.st_size < stream.offset or (
                    stream.offset and _fingerprint(handle, stream.offset) != stream.fingerprint
                ):
                    stream = None
            else:
                stream = None
            if stream is None:
                stream = _Stream(identity, _name_digest(relative), hint)
            handle.seek(stream.offset)
            stream.incomplete = False
            # Stop at the size observed when opening the file, including if the
            # writer appends during this call. Only complete lines are committed.
            while stream.offset < status.st_size:
                offset = stream.offset
                remaining = status.st_size - offset
                read_length = remaining if self._line_limit is None else min(remaining, self._line_limit + 1)
                line = handle.readline(read_length)
                too_long = self._line_limit is not None and len(line) > self._line_limit
                end = line
                if too_long:
                    while not end.endswith(b"\n") and handle.tell() < status.st_size:
                        end = handle.readline(min(read_length, status.st_size - handle.tell()))
                        if not end:
                            break
                if not end.endswith(b"\n"):
                    stream.incomplete = True
                    break
                stream.lines += 1
                stream.offset = handle.tell()
                if too_long:
                    stream.issues["oversized_line"] += 1
                    continue
                try:
                    row = json.loads(line)
                    if not isinstance(row, dict):
                        raise ValueError("rollout record is not an object")
                except (ValueError, RecursionError):
                    stream.issues["invalid_json"] += 1
                    continue
                _record(stream, row, offset)
                if self._record_limit is not None:
                    stream.keep_latest(self._record_limit)
            stream.stamp = stamp
            stream.fingerprint = _fingerprint(handle, stream.offset)
            self._streams[relative] = stream
            return stream

    def collect(
        self, rollouts: Mapping[str, Path] | None = None, *, discover: bool = True
    ) -> Collection:
        """Read appended JSONL records and return the current normalized snapshot."""
        result = Collection()
        if self._requested_root.parent.is_symlink() or self._root.is_symlink():
            result.issue(_SOURCE, "unsafe_path")
            self._streams.clear()
            return result
        if not self._root.is_dir():
            result.issue(_SOURCE, "missing_source")
            self._streams.clear()
            return result

        candidates: dict[Path, str | None] = {}
        for native_thread, path in (rollouts or {}).items():
            relative = self._relative(Path(path))
            if relative is None:
                result.issue(_SOURCE, "unsafe_path")
            elif relative in candidates and candidates[relative] != native_thread:
                candidates[relative] = None
                result.issue(_SOURCE, "conflicting_thread_id")
            else:
                candidates[relative] = native_thread
        def discovered_paths():
            def inaccessible(_: OSError) -> None:
                result.issue(_SOURCE, "source_unreadable")

            if not discover:
                return
            for directory, dirs, files in os.walk(self._root, onerror=inaccessible):
                dirs[:] = sorted(name for name in dirs if not (Path(directory) / name).is_symlink())
                for name in sorted(files):
                    if name.startswith("rollout-") and name.endswith(".jsonl"):
                        yield (Path(directory) / name).relative_to(self._root)

        if self._stream_limit is None:
            selected = candidates
            for path in discovered_paths():
                selected.setdefault(path, None)
        else:
            files_seen = 0
            def prioritized_candidates():
                nonlocal files_seen
                for path in discovered_paths():
                    files_seen += 1
                    yield True, path, candidates.pop(path, None)
                for path, hint in candidates.items():
                    files_seen += 1
                    yield False, path, hint

            retained = heapq.nlargest(
                self._stream_limit,
                prioritized_candidates(),
                key=lambda item: (item[0], item[1].name, item[1].as_posix()),
            )
            selected = {path: hint for _, path, hint in retained}
            if files_seen > len(selected):
                result.issue(_SOURCE, "rollout_files_limited", files_seen - len(selected))
        if discover or self._stream_limit is not None:
            self._streams = {key: value for key, value in self._streams.items() if key in selected}

        streams = []
        missing_hints: Counter[str | None] = Counter()
        for relative, hint in selected.items():
            try:
                stream = self._read(relative, hint)
            except FileNotFoundError:
                missing_hints[hint] += 1
                self._streams.pop(relative, None)
                continue
            except (NotADirectoryError, ValueError):
                result.issue(_SOURCE, "unsafe_path")
                self._streams.pop(relative, None)
                continue
            except OSError as error:
                code = "unsafe_path" if error.errno == errno.ELOOP else "source_unreadable"
                result.issue(_SOURCE, code)
                self._streams.pop(relative, None)
                continue
            if stream.incomplete:
                result.issue(_SOURCE, "incomplete_line")
            for code, total in stream.issues.items():
                result.issue(_SOURCE, code, total)
            streams.append(stream)

        attested_threads = {stream.thread for stream in streams if stream.thread is not None}
        for hint, total in missing_hints.items():
            code = "stale_rollout_reference" if hint in attested_threads else "missing_file"
            result.issue(_SOURCE, code, total)

        native_threads = {token.thread_id for stream in streams for token in stream.tokens.values()}
        unique_tokens: dict[str, TokenUsage] = {}
        conflict_ids = {key for stream in streams for key in stream.token_conflicts}
        ambiguous_totals = {key for stream in streams for key in stream.ambiguous_totals}
        for stream in streams:
            result.agents.extend(stream.agents.values())
            result.sessions.extend(stream.sessions.values())
            result.agent_edges.extend(stream.edges.values())
            result.turns.extend(stream.turns.values())
            result.activity_events.extend(stream.activities.values())
            result.communication_events.extend(stream.communications.values())
            for token in itertools.chain(stream.tokens.values(), stream.legacy.values()):
                if token.id in stream.legacy and token.thread_id in native_threads:
                    continue
                if _remember_token(unique_tokens, conflict_ids, ambiguous_totals, token):
                    result.issue(_SOURCE, "conflicting_observation")
        result.token_usage.extend(unique_tokens.values())
        return result
