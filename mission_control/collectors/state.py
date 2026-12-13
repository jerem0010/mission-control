"""Normalize projects, native threads and parent links from Codex state."""

import json
import sqlite3
from collections import defaultdict
from pathlib import Path

from mission_control.telemetry import Agent, AgentEdge, Project, Session, SourceRef

from .common import Collection, count, scoped_id, text, timestamp
from .sqlite_support import RowWindow, columns, select_rows, snapshot

SOURCE = "state_sqlite"
THREAD_FIELDS = {
    "id": ("id",),
    "project_id": ("project_id",),
    "name": ("name",),
    "title": ("title",),
    "nickname": ("agent_nickname",),
    "role": ("agent_role", "specialization"),
    "created_at_ms": ("created_at_ms",),
    "created_at": ("created_at",),
    "model": ("model",),
    "reasoning_effort": ("reasoning_effort",),
    "cwd": ("cwd",),
    "tokens_used": ("tokens_used",),
    "source": ("source",),
    "thread_source": ("thread_source",),
    "rollout_path": ("rollout_path",),
}
EDGE_FIELDS = {
    "id": ("id",),
    "parent": ("parent_thread_id",),
    "child": ("child_thread_id",),
    "status": ("status",),
}


def _source_ref(record_type: str, key: str, version: str) -> SourceRef:
    return SourceRef(source=SOURCE, record_type=record_type, record_key=key, schema_version=version)


def _collect_projects(connection: sqlite3.Connection, result: Collection, window: RowWindow | None) -> None:
    root_columns = columns(connection, "project_roots")
    roots_supported = "project_id" in root_columns and bool({"path", "root_path"} & root_columns)
    roots: dict[str, dict[str, SourceRef]] = defaultdict(dict)
    unknown_roots: set[str] = set()
    if roots_supported:
        root_fields = {
            "id": ("id",),
            "path": ("path", "root_path"),
            "project_id": ("project_id",),
            "position": ("position",),
        }
        version = "state-v5" if "path" in root_columns else "synthetic-v1"
        for row in select_rows(
            connection, "project_roots", root_columns, root_fields,
            order=("position", "id"), window=window,
        ):
            project_id = text(row["project_id"])
            directory = text(row["path"])
            if not project_id or not directory:
                if project_id:
                    unknown_roots.add(project_id)
                result.issue(SOURCE, "invalid_row")
                continue
            position = count(row["position"])
            root_key = text(row["id"])
            if root_key is None and position is not None:
                root_key = scoped_id(project_id, str(position))
            roots[project_id][directory] = SourceRef(
                source=SOURCE, record_type="project_roots", record_key=root_key, schema_version=version
            )
    else:
        result.issue(SOURCE, "unsupported_schema")

    project_columns = columns(connection, "projects")
    if "id" not in project_columns:
        result.issue(SOURCE, "unsupported_schema")
        return
    project_fields = {"id": ("id",), "name": ("name",)}
    version = "state-v5" if "position" in project_columns else "synthetic-v1"
    roots_complete = roots_supported and not any(
        issue.code == "project_roots_window_limited" for issue in result.issues
    )
    for row in select_rows(connection, "projects", project_columns, project_fields, window=window):
        project_id = text(row["id"])
        if not project_id:
            result.issue(SOURCE, "invalid_row")
            continue
        directories = roots.get(project_id, {})
        result.projects.append(
            Project(
                id=project_id,
                name=text(row["name"]),
                roots=tuple(directories) if roots_complete and project_id not in unknown_roots else None,
                sources=(_source_ref("projects", project_id, version), *directories.values()),
            )
        )


def _subagent_source(value: object) -> tuple[bool, dict]:
    if not isinstance(value, str) or not value.lstrip().startswith("{"):
        return False, {}
    try:
        source = json.loads(value)
    except (ValueError, RecursionError):
        return False, {}
    if not isinstance(source, dict) or "subagent" not in source:
        return False, {}
    subagent = source["subagent"]
    spawn = subagent.get("thread_spawn") if isinstance(subagent, dict) else None
    return True, spawn if isinstance(spawn, dict) else {}


def _collect_edges(
    connection: sqlite3.Connection,
    threads: dict[str, sqlite3.Row],
    spawn_sources: dict[str, dict],
    version: str,
    result: Collection,
    window: RowWindow | None,
) -> tuple[dict[str, set[str]], set[str], bool]:
    available = columns(connection, "thread_spawn_edges")
    supported = {"parent_thread_id", "child_thread_id"} <= available
    complete = supported
    invalid_children: set[str] = set()
    observations: dict[tuple[str, str], AgentEdge] = {}
    if supported:
        edge_version = "synthetic-v1" if "id" in available else "state-v5"
        for row in select_rows(connection, "thread_spawn_edges", available, EDGE_FIELDS, window=window):
            parent = text(row["parent"])
            child = text(row["child"])
            if not parent or not child or parent == child:
                if child:
                    invalid_children.add(child)
                result.issue(SOURCE, "graph_cycle" if parent and parent == child else "invalid_row")
                complete = False
                continue
            identity = scoped_id(parent, child)
            relationship = row["status"] if row["status"] in ("open", "closed") else None
            previous = observations.get((parent, child))
            ref = _source_ref("thread_spawn_edges", text(row["id"]) or identity, edge_version)
            if previous and previous.relationship_status != relationship:
                result.issue(SOURCE, "conflicting_edge_status")
                relationship = None
            observations[(parent, child)] = AgentEdge(
                id=identity,
                parent_agent_id=parent,
                child_agent_id=child,
                relationship_status=relationship,
                sources=(*previous.sources, ref) if previous else (ref,),
            )
    else:
        result.issue(SOURCE, "unsupported_schema")

    for child, spawn in spawn_sources.items():
        parent = text(spawn.get("parent_thread_id"))
        if parent is None:
            continue
        if parent == child:
            invalid_children.add(child)
            result.issue(SOURCE, "graph_cycle")
            continue
        ref = _source_ref("threads", child, version)
        key = (parent, child)
        if existing := observations.get(key):
            observations[key] = existing.model_copy(update={"sources": (*existing.sources, ref)})
        else:
            observations[key] = AgentEdge(
                id=scoped_id(parent, child),
                parent_agent_id=parent,
                child_agent_id=child,
                sources=(ref,),
            )

    parents: dict[str, set[str]] = defaultdict(set)
    for edge in observations.values():
        if edge.parent_agent_id not in threads:
            result.issue(SOURCE, "missing_parent")
        if edge.child_agent_id not in threads:
            result.issue(SOURCE, "missing_child")
        parents[edge.child_agent_id].add(edge.parent_agent_id)
        result.agent_edges.append(edge)
    complete = complete and not any(
        issue.code == "thread_spawn_edges_window_limited" for issue in result.issues
    )
    return parents, invalid_children, complete


def _resolve_roots(
    threads: dict[str, sqlite3.Row],
    parents: dict[str, set[str]],
    root_candidates: set[str],
    invalid_children: set[str],
    result: Collection,
) -> dict[str, str | None]:
    """Resolve each component once using an iterative parent walk."""

    resolved: dict[str, str | None] = {}
    for thread in threads:
        current = thread
        active: set[str] = set()
        root = None
        while current in threads:
            if current in resolved:
                root = resolved[current]
                break
            if current in active:
                result.issue(SOURCE, "graph_cycle")
                break
            active.add(current)
            if current in invalid_children:
                break
            candidates = parents.get(current, ())
            if len(candidates) > 1:
                result.issue(SOURCE, "ambiguous_parent")
                break
            if not candidates:
                if current in root_candidates:
                    root = current
                else:
                    result.issue(SOURCE, "unknown_root")
                break
            current = next(iter(candidates))
        resolved.update(dict.fromkeys(active, root))
    return resolved


def collect_state(path: Path, *, row_limit: int | None = None) -> Collection:
    """Read one SQLite snapshot and retain only normalized State metadata."""

    result = Collection()
    window = RowWindow(row_limit, result, SOURCE) if row_limit is not None else None
    with snapshot(path, result, SOURCE) as connection:
        if connection is None:
            return result
        _collect_projects(connection, result, window)
        available = columns(connection, "threads")
        if "id" not in available:
            result.issue(SOURCE, "unsupported_schema")
            return result
        version = "state-v5" if "source" in available or "created_at_ms" in available else "synthetic-v1"
        threads: dict[str, sqlite3.Row] = {}
        spawn_sources: dict[str, dict] = {}
        subagents: set[str] = set()
        for row in select_rows(connection, "threads", available, THREAD_FIELDS, window=window):
            thread_id = text(row["id"])
            if not thread_id or thread_id in threads:
                result.issue(SOURCE, "invalid_row")
                continue
            threads[thread_id] = row
            subagent, spawn = _subagent_source(row["source"])
            if subagent or row["thread_source"] == "subagent":
                subagents.add(thread_id)
            if spawn:
                spawn_sources[thread_id] = spawn
        parents, invalid_children, edges_complete = _collect_edges(
            connection, threads, spawn_sources, version, result, window
        )
        root_candidates = {
            thread
            for thread, row in threads.items()
            if thread not in subagents
            and (edges_complete or row["thread_source"] == "user")
        }
        roots = _resolve_roots(threads, parents, root_candidates, invalid_children, result)
        for thread_id, row in threads.items():
            sources = (_source_ref("threads", thread_id, version),)
            root = roots[thread_id]
            if root == thread_id:
                started = (
                    timestamp(row["created_at_ms"], "ms")
                    or timestamp(row["created_at"], "s")
                    or timestamp(row["created_at"], "iso")
                )
                result.sessions.append(
                    Session(
                        id=root,
                        project_id=text(row["project_id"]),
                        title=text(row["name"]) or text(row["title"]),
                        cwd=text(row["cwd"]),
                        root_agent_id=root,
                        started_at=started,
                        sources=sources,
                    )
                )
            result.agents.append(
                Agent(
                    id=thread_id,
                    thread_id=thread_id,
                    session_id=root,
                    sources=sources,
                    instance_name=text(row["nickname"])
                    or text(spawn_sources.get(thread_id, {}).get("agent_nickname")),
                    specialization=text(row["role"])
                    or text(spawn_sources.get(thread_id, {}).get("agent_role")),
                    cwd=text(row["cwd"]),
                    model=text(row["model"]),
                    reasoning_effort=text(row["reasoning_effort"]),
                    reported_tokens_used=count(row["tokens_used"]),
                )
            )
            if rollout := text(row["rollout_path"]):
                result.rollouts[thread_id] = Path(rollout)
    return result
