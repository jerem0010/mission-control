"""Cached, explicitly projected local telemetry routes."""

from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from threading import Condition
from time import monotonic
from typing import Annotated, Literal, Protocol, TypeVar
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from .collectors.collection import NativeCollector, NativeSnapshot, Retention
from .collectors.tokens import TokenUsageByScope
from .telemetry import Agent, TelemetryRecord, Turn

_PROJECT = ("id", "name", "roots")
_SESSION = (
    "id", "project_id", "inferred_project_id", "title", "cwd",
    "root_agent_id", "started_at", "ended_at",
)
_AGENT = (
    "id", "session_id", "thread_id", "instance_name", "specialization", "model",
    "reasoning_effort", "lifecycle_status", "cwd", "reported_tokens_used",
)
_EDGE = ("id", "parent_agent_id", "child_agent_id", "relationship_status")
_TURN = ("id", "agent_id", "native_id", "status", "started_at", "ended_at", "duration_ms")
_ACTIVITY = (
    "id", "agent_id", "turn_id", "native_id", "kind", "occurred_at",
    "related_agent_ids", "operation", "status", "model", "reasoning_effort",
)
_COMMUNICATION = (
    "id", "sender_agent_id", "recipient_agent_id", "turn_id", "kind", "occurred_at",
    "trigger_turn",
)
_TOTALS = (
    "input_tokens", "cached_input_tokens", "uncached_input_tokens", "cache_write_input_tokens",
    "output_tokens", "reasoning_output_tokens", "total_tokens",
)
_TOKENS = (
    "id", "agent_id", "thread_id", "turn_id", "response_id", "scope", "observed_at",
    *_TOTALS,
)

_EARLIEST = datetime.min.replace(tzinfo=timezone.utc)
TokenScope = Literal["response", "turn", "thread"]
CollectionMode = Literal["read", "refresh", "live"]
Identifier = Annotated[str, Query(min_length=1)]
OptionalIdentifier = Annotated[str | None, Query(min_length=1)]
Record = TypeVar("Record", bound=TelemetryRecord)


class Collector(Protocol):
    def collect(self) -> NativeSnapshot: ...


def _project(record, allowed: tuple[str, ...]) -> dict:
    return {name: getattr(record, name) for name in allowed}


def _recent(
    records: Iterable[Record], date: Callable[[Record], datetime | None]
) -> list[Record]:
    def date_key(record: Record) -> tuple[bool, datetime]:
        value = date(record)
        return value is not None, value or _EARLIEST

    return sorted(sorted(records, key=lambda record: record.id), key=date_key, reverse=True)


@dataclass(frozen=True)
class Page:
    offset: int
    limit: int

    def of(self, records: list, allowed: tuple[str, ...]) -> dict:
        end = self.offset + self.limit
        return {
            "items": [_project(record, allowed) for record in records[self.offset:end]],
            "total": len(records),
            "next_offset": end if end < len(records) else None,
        }


def _page(
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=200)] = 40,
) -> Page:
    return Page(offset, limit)


Pagination = Annotated[Page, Depends(_page)]


class Snapshot:
    """Index immutable normalized records once per collection."""

    def __init__(self, native: NativeSnapshot) -> None:
        data = native.telemetry
        self.issues = tuple(
            _project(issue, ("source", "code", "count"))
            for issue in sorted(data.issues, key=lambda issue: (issue.source, issue.code))
        )
        usage = native.usage
        self.usage = TokenUsageByScope(
            dict(usage.responses), dict(usage.turns), dict(usage.threads), dict(usage.sessions)
        )
        self.projects = {record.id: record for record in sorted(
            data.projects, key=lambda record: (record.name is None, (record.name or "").casefold(), record.id)
        )}
        self.sessions = {
            record.id: record for record in _recent(data.sessions, lambda record: record.started_at)
        }
        self.agents = {record.id: record for record in sorted(data.agents, key=lambda record: record.id)}
        self.agents_by_thread = {record.thread_id: record.id for record in data.agents if record.thread_id}

        self.affiliations = {record.id: record.session_id for record in data.agents}
        self.agents_by_session = defaultdict(list)
        for record in self.agents.values():
            self.agents_by_session[record.session_id].append(record)

        self.edges_by_session = defaultdict(list)
        for edge in sorted(data.agent_edges, key=lambda record: record.id):
            parent = self.affiliations.get(edge.parent_agent_id)
            child = self.affiliations.get(edge.child_agent_id)
            if parent and child and parent != child:
                continue
            if session_id := (parent or child):
                self.edges_by_session[session_id].append(edge)

        self.turn_agency = {record.id: record.agent_id for record in data.turns}
        self.turns_by_session = defaultdict(list)
        for record in _recent(data.turns, lambda record: record.ended_at or record.started_at):
            self.turns_by_session[self.affiliations.get(record.agent_id)].append(record)
        self.latest_turns: dict[str, Turn] = {}
        for record in _recent(data.turns, lambda record: record.started_at or record.ended_at):
            if record.started_at is not None or record.ended_at is not None:
                self.latest_turns.setdefault(record.agent_id, record)

        self.activities_by_session = defaultdict(list)
        for record in _recent(data.activity_events, lambda record: record.occurred_at):
            agent_id = record.agent_id or self.turn_agency.get(record.turn_id)
            self.activities_by_session[self.affiliations.get(agent_id)].append((agent_id, record))

        self.communications_by_session = defaultdict(list)
        for record in _recent(data.communication_events, lambda record: record.occurred_at):
            participants = frozenset((
                record.sender_agent_id, record.recipient_agent_id, self.turn_agency.get(record.turn_id)
            )) - {None}
            sessions = {self.affiliations.get(agent_id) for agent_id in participants} & self.sessions.keys()
            for session_id in sessions or {None}:
                self.communications_by_session[session_id].append((participants, record))

        self.tokens_by_session = defaultdict(list)
        for scope, observations in (
            ("response", self.usage.responses.values()),
            ("turn", self.usage.turns.values()),
            ("thread", self.usage.threads.values()),
        ):
            for record in _recent(observations, lambda record: record.observed_at):
                agent_id = (
                    record.agent_id or self.agents_by_thread.get(record.thread_id)
                    or self.turn_agency.get(record.turn_id)
                )
                self.tokens_by_session[scope, self.affiliations.get(agent_id)].append((agent_id, record))

    def agent_view(self, agent: Agent) -> dict:
        latest = self.latest_turns.get(agent.id)
        return {**_project(agent, _AGENT), "latest_turn": _project(latest, _TURN) if latest else None}

    def require_session(self, session_id: str, agent_id: str | None = None) -> None:
        if session_id not in self.sessions:
            raise HTTPException(404, "Session inconnue.")
        if agent_id is not None and self.affiliations.get(agent_id) != session_id:
            raise HTTPException(404, "Agent inconnu dans cette session.")


def _snapshot_key(native: NativeSnapshot) -> tuple:
    data = native.telemetry
    records = (
        data.projects, data.sessions, data.agents, data.agent_edges, data.turns,
        data.activity_events, data.communication_events, data.token_usage,
    )
    usage = native.usage
    # Copy the containers so a collector can reuse its own buffers. Normalized
    # records and the per-session token totals are immutable.
    return (
        *({record.id: record for record in collection} for collection in records),
        frozenset((issue.source, issue.code, issue.count) for issue in data.issues),
        dict(usage.responses), dict(usage.turns), dict(usage.threads), dict(usage.sessions),
    )


@dataclass(frozen=True)
class PublishedSnapshot:
    data: Snapshot
    key: tuple
    revision: str
    collected_at: datetime

    def status(self) -> dict:
        return {"collected_at": self.collected_at, "issues": self.data.issues}


@dataclass
class CollectionAttempt:
    mode: CollectionMode
    finished: bool = False
    result: PublishedSnapshot | None = None


class SnapshotStore:
    def __init__(self, collector: Collector | None, live_interval: float) -> None:
        self._collector = collector
        self._live_interval = live_interval
        self._published: PublishedSnapshot | None = None
        self._active: CollectionAttempt | None = None
        self._next_live_at = float("-inf")
        self._last_failed = False
        self._condition = Condition()

    @staticmethod
    def _result(publication: PublishedSnapshot | None) -> PublishedSnapshot:
        if publication is None:
            raise HTTPException(503, "Collecte locale indisponible.")
        return publication

    def get(self, mode: CollectionMode = "read") -> PublishedSnapshot:
        with self._condition:
            if mode == "read" and self._published is not None:
                return self._published
            while (active := self._active) is not None:
                self._condition.wait_for(lambda: active.finished)
                # An explicit manual refresh stays serialized behind earlier
                # manual refreshes. Other overlapping requests share results.
                if mode == "refresh" and active.mode == "refresh":
                    continue
                return self._result(active.result)
            if mode == "live" and monotonic() < self._next_live_at:
                return self._result(None if self._last_failed else self._published)
            previous = self._published
            attempt = self._active = CollectionAttempt(mode)

        publication = None
        try:
            if self._collector is None:
                self._collector = NativeCollector(retention=Retention())
            native = self._collector.collect()
            key = _snapshot_key(native)
            if previous is not None and previous.key == key:
                publication = PublishedSnapshot(
                    previous.data, previous.key, previous.revision, datetime.now(timezone.utc)
                )
            else:
                publication = PublishedSnapshot(Snapshot(native), key, uuid4().hex, datetime.now(timezone.utc))
        except Exception:
            raise HTTPException(503, "Collecte locale indisponible.") from None
        finally:
            with self._condition:
                if publication is not None:
                    self._published = publication
                self._next_live_at = monotonic() + self._live_interval
                self._last_failed = publication is None
                attempt.result = publication
                attempt.finished = True
                self._active = None
                self._condition.notify_all()
        return publication


def _check_origin(request: Request) -> None:
    origins = request.headers.getlist("origin")
    expected = str(request.base_url).rstrip("/")
    fetch_site = request.headers.get("sec-fetch-site")
    if (origins and origins != [expected]) or fetch_site not in (None, "none", "same-origin"):
        raise HTTPException(403, "Origine du rafraîchissement refusée.")


def create_router(collector: Collector | None, live_interval: float) -> APIRouter:
    router = APIRouter(prefix="/api/v1")
    store = SnapshotStore(collector, live_interval)

    @router.get("/snapshot")
    def snapshot() -> dict:
        return store.get().status()

    @router.post("/refresh")
    def refresh(request: Request) -> dict:
        _check_origin(request)
        return store.get("refresh").status()

    @router.post("/live")
    def live(request: Request) -> dict:
        _check_origin(request)
        current = store.get("live")
        return {**current.status(), "revision": current.revision, "interval_seconds": live_interval}

    @router.get("/projects")
    def projects() -> dict:
        return {"items": [_project(record, _PROJECT) for record in store.get().data.projects.values()]}

    @router.get("/sessions")
    def sessions(project_id: OptionalIdentifier = None, unassigned: bool = False) -> dict:
        if project_id is not None and unassigned:
            raise HTTPException(422, "Filtres de projet incompatibles.")
        current = store.get().data
        if project_id is not None and project_id not in current.projects:
            raise HTTPException(404, "Projet inconnu.")
        items = []
        for record in current.sessions.values():
            assigned = record.project_id or record.inferred_project_id
            if (project_id is None or assigned == project_id) and (not unassigned or assigned is None):
                items.append(_project(record, _SESSION))
        return {"items": items}

    @router.get("/topology")
    def topology(session_id: Identifier) -> dict:
        current = store.get().data
        current.require_session(session_id)
        return {
            "session": _project(current.sessions[session_id], _SESSION),
            "agents": [current.agent_view(record) for record in current.agents_by_session.get(session_id, ())],
            "edges": [_project(record, _EDGE) for record in current.edges_by_session.get(session_id, ())],
        }

    @router.get("/agent")
    def agent(agent_id: Identifier) -> dict:
        current = store.get().data
        if agent_id not in current.agents:
            raise HTTPException(404, "Agent inconnu.")
        return current.agent_view(current.agents[agent_id])

    @router.get("/turns")
    def turns(session_id: Identifier, page: Pagination, agent_id: OptionalIdentifier = None) -> dict:
        current = store.get().data
        current.require_session(session_id, agent_id)
        records = current.turns_by_session.get(session_id, [])
        return page.of(
            records if agent_id is None else [record for record in records if record.agent_id == agent_id],
            _TURN,
        )

    @router.get("/activities")
    def activities(session_id: Identifier, page: Pagination, agent_id: OptionalIdentifier = None) -> dict:
        current = store.get().data
        current.require_session(session_id, agent_id)
        records = current.activities_by_session.get(session_id, ())
        return page.of([record for owner, record in records if agent_id is None or owner == agent_id], _ACTIVITY)

    @router.get("/communications")
    def communications(
        page: Pagination, session_id: OptionalIdentifier = None,
        agent_id: OptionalIdentifier = None, unassigned: bool = False,
    ) -> dict:
        if (unassigned and (session_id is not None or agent_id is not None)) or (
            not unassigned and session_id is None
        ):
            raise HTTPException(422, "Périmètre de communication invalide.")
        current = store.get().data
        if session_id is not None:
            current.require_session(session_id, agent_id)
        records = current.communications_by_session.get(session_id, ())
        return page.of(
            [record for participants, record in records if agent_id is None or agent_id in participants],
            _COMMUNICATION,
        )

    @router.get("/tokens")
    def tokens(session_id: Identifier, agent_id: OptionalIdentifier = None) -> dict:
        current = store.get().data
        current.require_session(session_id, agent_id)
        session_usage = current.usage.sessions.get(session_id)
        agent_usage = None
        if agent_id is not None:
            selected = current.agents[agent_id]
            thread = current.usage.threads.get(selected.thread_id)
            agent_usage = {
                "thread": _project(thread, _TOKENS) if thread is not None else None,
                "reported_tokens_used": selected.reported_tokens_used,
            }
        return {
            "session": {
                "known_threads": session_usage.known_threads,
                "threads_with_snapshot": session_usage.threads_with_snapshot,
                "totals": _project(session_usage.totals, _TOTALS),
            } if session_usage is not None else None,
            "agent": agent_usage,
        }

    @router.get("/token-observations")
    def token_observations(
        session_id: Identifier, scope: TokenScope, page: Pagination, agent_id: OptionalIdentifier = None
    ) -> dict:
        current = store.get().data
        current.require_session(session_id, agent_id)
        records = current.tokens_by_session.get((scope, session_id), ())
        return page.of([record for owner, record in records if agent_id is None or owner == agent_id], _TOKENS)

    return router
