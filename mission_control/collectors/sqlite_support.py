"""Read-only snapshots and column projections for known SQLite schemas."""

import os
import sqlite3
import stat
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from .common import Collection, Source


@dataclass(frozen=True)
class RowWindow:
    limit: int
    result: Collection
    source: Source


def _regular(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("not a regular file")
    return True


def _path_problem(path: Path) -> str | None:
    if path.name.lower() == "auth.json" or path.parent.is_symlink():
        return "unsafe_path"
    if not _regular(path):
        return "missing_file"
    companions = {
        suffix: _regular(path.with_name(path.name + suffix))
        for suffix in ("-journal", "-wal", "-shm")
    }
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        header = handle.read(100)
    if len(header) != 100 or not header.startswith(b"SQLite format 3\0"):
        return "unreadable_file"
    if 2 in header[18:20] and not (companions["-wal"] and companions["-shm"]):
        return "wal_sidecars_unavailable"
    return None


@contextmanager
def snapshot(path: Path, result: Collection, source: Source) -> Iterator[sqlite3.Connection | None]:
    """Use SQLite's WAL-aware snapshot without creating a missing WAL or SHM."""

    path = path.absolute()
    try:
        problem = _path_problem(path)
    except ValueError:
        problem = "unsafe_path"
    except OSError:
        problem = "unreadable_file"
    if problem:
        result.issue(source, problem)
        yield None
        return

    try:
        connection = sqlite3.connect(
            path.as_uri() + "?mode=ro", uri=True, timeout=0.2
        )
    except sqlite3.Error:
        result.issue(source, "unreadable_file")
        yield None
        return
    with closing(connection):
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA query_only=ON")
            connection.execute("PRAGMA trusted_schema=OFF")
            connection.execute("BEGIN")
            yield connection
        except sqlite3.Error:
            result.issue(source, "unreadable_file")


def columns(connection: sqlite3.Connection, table: str) -> set[str]:
    definition = connection.execute(
        "SELECT sql FROM sqlite_master WHERE name = ? AND type = 'table'", (table,)
    ).fetchone()
    if not definition or not definition[0].lstrip().upper().startswith("CREATE TABLE"):
        return set()
    return {row[0] for row in connection.execute("SELECT name FROM pragma_table_info(?)", (table,))}


def select_rows(
    connection: sqlite3.Connection,
    table: str,
    available: set[str],
    projection: Mapping[str, tuple[str, ...]],
    *,
    order: tuple[str, ...] = (),
    extra_sql: tuple[str, ...] = (),
    window: RowWindow | None = None,
) -> Iterator[sqlite3.Row]:
    """Project only allowlisted identifiers from an adapter's schema definitions."""

    expressions = []
    for alias, candidates in projection.items():
        actual = next((candidate for candidate in candidates if candidate in available), None)
        expression = f'"{actual}"' if actual is not None else "NULL"
        expressions.append(f'{expression} AS "{alias}"')
    expressions.extend(extra_sql)
    ordering = ", ".join(f'"{name}"' for name in order if name in available)
    query = f'SELECT {", ".join(expressions)} FROM "{table}"'
    if window is not None and not ordering and "_rowid_" not in available:
        # A reverse rowid walk can stop at the window without scanning older rows.
        try:
            connection.execute(f'SELECT _rowid_ FROM "{table}" LIMIT 0')
        except sqlite3.OperationalError:
            pass  # WITHOUT ROWID layouts retain the adapter's normal order.
        else:
            ordering = "_rowid_ DESC"
    if ordering:
        query += f" ORDER BY {ordering}"
    if window is None:
        yield from connection.execute(query)
        return
    rows = connection.execute(query + " LIMIT ?", (window.limit + 1,))
    for index, row in enumerate(rows):
        if index == window.limit:
            window.result.issue(window.source, f"{table}_window_limited")
            return
        yield row
