"""Integrate source snapshots without sending them to the HTTP application."""

from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .common import Collection
from .history import collect_history
from .rollout import RolloutCollector
from .state import collect_state
from .tokens import TokenUsageByScope, summarize_tokens


@dataclass(frozen=True)
class NativeSnapshot:
    telemetry: Collection
    usage: TokenUsageByScope


@dataclass(frozen=True)
class Retention:
    """In-memory limits used by the long-running local dashboard."""

    sqlite_rows: int = 16_000
    rollout_files: int = 160
    rollout_records: int = 512
    rollout_line_bytes: int = 8 * 1024 * 1024

    def __post_init__(self) -> None:
        if min(self.sqlite_rows, self.rollout_files, self.rollout_records, self.rollout_line_bytes) < 1:
            raise ValueError("retention limits must be positive")


_COLLECTION_KEYS = {
    "projects": lambda item: item.id,
    "sessions": lambda item: item.id,
    "agents": lambda item: item.id,
    "agent_edges": lambda item: (item.parent_agent_id, item.child_agent_id),
    "turns": lambda item: item.id,
    "activity_events": lambda item: item.id,
    "communication_events": lambda item: item.id,
    "token_usage": lambda item: item.id,
}

_RETRY_SQLITE_ISSUES = {"unreadable_file", "wal_sidecars_unavailable"}


def _merge(*collections: Collection) -> Collection:
    merged = Collection()
    for name, key in _COLLECTION_KEYS.items():
        records = {}
        affiliation_conflicts = set()
        for collection in collections:
            for record in getattr(collection, name):
                identity = key(record)
                previous = records.get(identity)
                if previous is None:
                    records[identity] = record
                    continue
                values = {
                    field: getattr(record, field)
                    for field, value in previous
                    if field != "sources" and value is None and getattr(record, field) is not None
                }
                values["sources"] = tuple(dict.fromkeys(previous.sources + record.sources))
                if name == "agents":
                    if previous.session_id and record.session_id and previous.session_id != record.session_id:
                        affiliation_conflicts.add(identity)
                        merged.issue(record.sources[0].source, "conflicting_session_affiliation")
                    if identity in affiliation_conflicts:
                        values["session_id"] = None
                records[identity] = previous.model_copy(update=values)
        setattr(merged, name, list(records.values()))
    for collection in collections:
        for issue in collection.issues:
            merged.issue(issue.source, issue.code, issue.count)
    return merged


def _sqlite_stamp(path: Path) -> tuple | None:
    signature = []
    for suffix in ("", "-wal", "-shm", "-journal"):
        try:
            stat = path.with_name(path.name + suffix).lstat()
        except FileNotFoundError:
            signature.append(None)
        except OSError:
            return None
        else:
            signature.append((stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
    return tuple(signature)


def _absolute_directory(value: str | None) -> PurePosixPath | None:
    if value is None or "\0" in value:
        return None
    directory = PurePosixPath(value)
    if directory.anchor != "/" or ".." in directory.parts:
        return None
    return directory


def _enrich_session_metadata(result: Collection) -> None:
    projects_by_root: dict[PurePosixPath, set[str]] = defaultdict(set)
    for project in result.projects:
        for root in project.roots or ():
            directory = _absolute_directory(root)
            if directory is not None and directory.parts != ("/",):
                projects_by_root[directory].add(project.id)

    agents_by_id = {agent.id: agent for agent in result.agents}
    for index, session in enumerate(result.sessions):
        root_agent = agents_by_id.get(session.root_agent_id)
        cwd = session.cwd or (root_agent.cwd if root_agent is not None else None)
        inferred = None
        directory = _absolute_directory(cwd)
        if session.project_id is None and directory is not None:
            for parent in (directory, *directory.parents):
                candidates = projects_by_root.get(parent)
                if candidates:
                    if len(candidates) == 1:
                        inferred = next(iter(candidates))
                    break
        if cwd != session.cwd or inferred is not None:
            result.sessions[index] = session.model_copy(
                update={"cwd": cwd, "inferred_project_id": inferred}
            )


class NativeCollector:
    """Reuse unchanged snapshots across calls on one local Codex directory."""

    def __init__(self, codex_dir: Path | None = None, *, retention: Retention | None = None) -> None:
        self.codex_dir = Path(codex_dir) if codex_dir is not None else Path.home() / ".codex"
        self._retention = retention
        if retention is None:
            self._rollouts = RolloutCollector(self.codex_dir / "sessions")
        else:
            self._rollouts = RolloutCollector(
                self.codex_dir / "sessions",
                stream_limit=retention.rollout_files,
                record_limit=retention.rollout_records,
                line_limit=retention.rollout_line_bytes,
            )
        self._sqlite_cache: dict[Path, tuple[tuple, Collection]] = {}

    def _sqlite(self, filename, collect):
        path = self.codex_dir / filename
        signature = _sqlite_stamp(path)
        cached = self._sqlite_cache.get(path)
        if cached is not None and cached[0] == signature:
            return cached[1]

        if self._retention is None:
            result = collect(path)
        else:
            result = collect(path, row_limit=self._retention.sqlite_rows)
        retry = any(issue.code in _RETRY_SQLITE_ISSUES for issue in result.issues)
        if signature is not None and signature == _sqlite_stamp(path) and not retry:
            self._sqlite_cache[path] = (signature, result)
        else:
            self._sqlite_cache.pop(path, None)
        return result

    def collect(self, *, rollout_limit: int | None = None) -> NativeSnapshot:
        """Collect all sources, with an optional cap on indexed files for local diagnostics."""
        if rollout_limit is not None and rollout_limit < 0:
            raise ValueError("rollout_limit must be non-negative")

        state = self._sqlite("state_5.sqlite", collect_state)
        history = self._sqlite("thread_history_1.sqlite", collect_history)
        hints = state.rollouts
        if rollout_limit is not None:
            hints = dict(sorted(hints.items(), key=lambda item: item[1].name, reverse=True)[:rollout_limit])
        rollouts = self._rollouts.collect(hints, discover=rollout_limit is None)
        result = _merge(state, history, rollouts)
        _enrich_session_metadata(result)
        if rollout_limit is not None:
            result.issue("session_jsonl", "rollout_sampling_enabled")
        usage = summarize_tokens(result.token_usage, result.sessions, result.agents)
        return NativeSnapshot(result, usage)
