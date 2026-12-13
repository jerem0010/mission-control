import json
import sqlite3
from contextlib import closing

from mission_control.collectors.collection import NativeCollector, Retention
from mission_control.collectors.rollout import RolloutCollector
from mission_control.collectors import rollout


def _line(kind, payload):
    return json.dumps({"type": kind, "payload": payload}).encode() + b"\n"


def _meta(thread):
    return _line("session_meta", {"id": thread, "session_id": thread})


def _token(index):
    return _line("token_usage_record", {
        "response_id": f"response-{index}",
        "turn_id": "turn-synthetic",
        "usage": {"total_tokens": 10},
        "turn_token_usage": {"total_tokens": 10 * index},
        "thread_token_usage": {"total_tokens": 10 * index},
    })


def test_sqlite_window_is_bounded_and_reloads_status_after_write(tmp_path):
    database = tmp_path / "thread_history_1.sqlite"
    with closing(sqlite3.connect(database)) as connection:
        connection.executescript("""
            CREATE TABLE thread_turns (thread_id TEXT, turn_id TEXT, status TEXT);
            INSERT INTO thread_turns VALUES ('thread', 'old', 'completed');
            INSERT INTO thread_turns VALUES ('thread', 'current', 'inProgress');
        """)
        collector = NativeCollector(tmp_path, retention=Retention(sqlite_rows=1))
        initial = collector.collect().telemetry
        assert [(turn.native_id, turn.status) for turn in initial.turns] == [("current", "running")]
        assert any(issue.code == "thread_turns_window_limited" for issue in initial.issues)

        connection.execute("UPDATE thread_turns SET status = 'completed' WHERE turn_id = 'current'")
        connection.commit()
        updated = collector.collect().telemetry
        assert [(turn.native_id, turn.status) for turn in updated.turns] == [("current", "completed")]


def test_rollout_retention_keeps_a_cursor_and_does_not_add_cumulative_tokens(
    tmp_path, monkeypatch
):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    old = sessions / "rollout-2025-01-01.jsonl"
    newest = sessions / "rollout-2025-02-01.jsonl"
    old.write_bytes(_meta("older"))
    newest.write_bytes(_meta("current") + b"".join(_token(index) for index in range(1, 5)))
    collector = NativeCollector(
        tmp_path, retention=Retention(rollout_files=1, rollout_records=2)
    )

    initial = collector.collect()
    assert {item.id for item in initial.telemetry.sessions} == {"current"}
    assert {response.response_id for response in initial.usage.responses.values()} == {
        "response-3", "response-4",
    }
    assert initial.usage.sessions["current"].totals.total_tokens == 40
    assert {issue.code for issue in initial.telemetry.issues} >= {
        "rollout_files_limited", "rollout_records_limited",
    }

    normalized = []
    parse = rollout._record

    def track_record(stream, row, offset):
        normalized.append(offset)
        parse(stream, row, offset)

    monkeypatch.setattr(rollout, "_record", track_record)
    with newest.open("ab") as handle:
        handle.write(_token(4) + _token(5))
    updated = collector.collect()
    assert len(normalized) == 2
    assert {response.response_id for response in updated.usage.responses.values()} == {
        "response-4", "response-5",
    }
    assert updated.usage.sessions["current"].totals.total_tokens == 50


def test_oversized_rollout_record_is_skipped_after_its_newline(tmp_path):
    path = tmp_path / "rollout-large.jsonl"
    path.write_bytes(_meta("root") + b"x" * 513)
    collector = RolloutCollector(tmp_path, line_limit=512)
    first = collector.collect()
    assert {issue.code for issue in first.issues} == {"incomplete_line"}

    with path.open("ab") as handle:
        handle.write(b"\n" + _token(1))
    next_snapshot = collector.collect()
    assert {issue.code for issue in next_snapshot.issues} == {"oversized_line"}
    assert len(next_snapshot.token_usage) == 3


def test_missing_indexed_path_does_not_evict_a_discovered_rollout(tmp_path):
    tmp_path = tmp_path.resolve()
    live = tmp_path / "rollout-2025-01-01.jsonl"
    live.write_bytes(_meta("current"))
    missing = tmp_path / "rollout-2026-01-01.jsonl"
    collector = RolloutCollector(tmp_path, stream_limit=1)

    result = collector.collect({"missing": missing})

    assert {agent.id for agent in result.agents} == {"current"}
    assert any(issue.code == "rollout_files_limited" for issue in result.issues)
