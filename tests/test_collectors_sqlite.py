import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone

import pytest

from mission_control.collectors.history import collect_history
from mission_control.collectors.state import collect_state


STATE_SCHEMA = """
CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT);
CREATE TABLE project_roots (
    project_id TEXT, position INTEGER, path TEXT, PRIMARY KEY (project_id, position)
);
CREATE TABLE threads (
    id TEXT PRIMARY KEY, rollout_path TEXT, created_at INTEGER, created_at_ms INTEGER,
    source TEXT, cwd TEXT, model TEXT, reasoning_effort TEXT, agent_role TEXT,
    tokens_used INTEGER, project_id TEXT
);
CREATE TABLE thread_spawn_edges (
    parent_thread_id TEXT, child_thread_id TEXT PRIMARY KEY, status TEXT
);
"""

HISTORY_SCHEMA = """
CREATE TABLE thread_turns (
    thread_id TEXT, turn_id TEXT, rollout_ordinal INTEGER, status TEXT,
    started_at INTEGER, completed_at INTEGER, duration_ms INTEGER,
    PRIMARY KEY (thread_id, turn_id)
);
CREATE TABLE thread_items (
    thread_id TEXT, turn_id TEXT, item_id TEXT, rollout_ordinal INTEGER,
    item_type TEXT, created_at_ms INTEGER, item_json TEXT,
    PRIMARY KEY (thread_id, turn_id, item_id)
);
"""

EPOCH_SECONDS = 1_735_689_600
EPOCH_MILLISECONDS = 1_735_689_600_000


@pytest.mark.parametrize("collector", [collect_state, collect_history])
def test_missing_and_incompatible_sqlite_have_diagnostics(tmp_path, collector):
    path = tmp_path / "missing.sqlite"
    missing = collector(path)
    assert missing.issues
    assert not path.exists()

    with closing(sqlite3.connect(path)) as connection:
        connection.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY)")
    incompatible = collector(path)
    assert incompatible.issues
    assert not incompatible.agents
    assert not incompatible.turns


def test_state_tree_keeps_full_native_ids_and_reads_committed_wal(tmp_path):
    path = tmp_path / "state_5.sqlite"
    root_id = "aaaaaaaa-0000-1000-8000-aaaaaaaaaaaa"
    child_id = "aaaaaaaa-0000-1000-8000-bbbbbbbbbbbb"
    rollout = tmp_path / "sessions" / "rollout-example.jsonl"
    with closing(sqlite3.connect(path)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.executescript(STATE_SCHEMA)
        writer.execute("INSERT INTO projects VALUES (?, ?)", ("project-demo", "Synthetic"))
        writer.executemany(
            "INSERT INTO project_roots VALUES (?, ?, ?)",
            [("project-demo", 1, "/synthetic/secondary"), ("project-demo", 0, "/synthetic/main")],
        )
        writer.execute(
            "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                root_id, str(rollout), EPOCH_SECONDS, EPOCH_MILLISECONDS + 123,
                "cli", "/synthetic/main", "synthetic-model", "medium",
                None, 130, "project-demo",
            ),
        )
        writer.execute(
            "INSERT INTO threads(id, source, agent_role) VALUES (?, ?, ?)",
            (child_id, '{"subagent":"other"}', "synthetic-advisor"),
        )
        writer.execute(
            "INSERT INTO thread_spawn_edges VALUES (?, ?, ?)", (root_id, child_id, "open")
        )
        writer.commit()
        writer.execute("INSERT INTO threads(id, source) VALUES ('not-committed', 'cli')")
        before = path.read_bytes()
        wal_path = path.with_name(path.name + "-wal")
        before_wal = wal_path.read_bytes()
        result = collect_state(path)

        assert writer.in_transaction
        assert path.read_bytes() == before
        assert wal_path.read_bytes() == before_wal

    assert {(edge.parent_agent_id, edge.child_agent_id, edge.relationship_status)
            for edge in result.agent_edges} == {(root_id, child_id, "open")}
    assert [(session.id, session.root_agent_id) for session in result.sessions] == [(root_id, root_id)]
    session = result.sessions[0]
    assert session.project_id == "project-demo"
    assert session.started_at == datetime(2025, 1, 1, 0, 0, 0, 123_000, tzinfo=timezone.utc)
    assert session.ended_at is None
    assert set(result.projects[0].roots) == {"/synthetic/main", "/synthetic/secondary"}
    assert result.rollouts[root_id] == rollout
    agents = {agent.id: agent for agent in result.agents}
    assert set(agents) == {root_id, child_id}
    root = agents[root_id]
    assert root.thread_id == root_id
    assert root.model == "synthetic-model"
    assert root.reasoning_effort == "medium"
    assert root.reported_tokens_used == 130
    assert root.cwd == "/synthetic/main"
    child = agents[child_id]
    assert child.session_id == root_id
    assert child.specialization == "synthetic-advisor"
    assert child.reported_tokens_used is None
    assert child.model is None
    assert not result.turns
    assert not result.communication_events


def test_state_handles_deep_tree_and_cycle_without_inventing_roots(tmp_path):
    path = tmp_path / "state_5.sqlite"
    depth = 1_500
    nodes = [f"node-{index}" for index in range(depth + 1)]
    with closing(sqlite3.connect(path)) as connection:
        connection.executescript(STATE_SCHEMA)
        connection.executemany(
            "INSERT INTO threads(id, source) VALUES (?, ?)",
            [(nodes[0], "cli")]
            + [(node, '{"subagent":"other"}') for node in (*nodes[1:], "cycle-a", "cycle-b")],
        )
        connection.executemany(
            "INSERT INTO thread_spawn_edges VALUES (?, ?, 'open')",
            [*zip(nodes, nodes[1:]), ("cycle-a", "cycle-b"), ("cycle-b", "cycle-a")],
        )
        connection.commit()

    result = collect_state(path)
    assert {session.id for session in result.sessions} == {nodes[0]}
    assert len(result.agent_edges) == depth + 2
    agents = {agent.id: agent for agent in result.agents}
    assert agents[nodes[-1]].session_id == nodes[0]
    assert agents["cycle-a"].session_id is None
    assert agents["cycle-b"].session_id is None
    assert any("cycle" in issue.code for issue in result.issues)


def test_state_keeps_available_projects_when_threads_are_incompatible(tmp_path):
    path = tmp_path / "state_5.sqlite"
    with closing(sqlite3.connect(path)) as connection:
        connection.executescript("""
            CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT);
            INSERT INTO projects VALUES ('project-demo', 'Synthetic');
            CREATE TABLE threads (unrecognized INTEGER);
        """)
    result = collect_state(path)
    assert [project.id for project in result.projects] == ["project-demo"]
    assert result.projects[0].roots is None
    assert not result.agents
    assert result.issues


def test_state_does_not_follow_symlink_to_sqlite_file(tmp_path):
    database = tmp_path / "actual.db"
    link = tmp_path / "state_5.sqlite"
    with closing(sqlite3.connect(database)) as connection:
        connection.executescript(STATE_SCHEMA)
        connection.execute("INSERT INTO threads(id, source) VALUES ('root-thread', 'cli')")
        connection.commit()
    link.symlink_to(database)

    result = collect_state(link)
    assert not result.agents
    assert any("unsafe" in issue.code for issue in result.issues)


def test_idle_wal_does_not_create_sqlite_sidecars(tmp_path):
    path = tmp_path / "state_5.sqlite"
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        connection.executescript(STATE_SCHEMA)
        connection.execute("INSERT INTO threads(id, source) VALUES ('root-thread', 'cli')")
        connection.commit()

    before = set(tmp_path.iterdir())
    assert before == {path}
    result = collect_state(path)
    assert set(tmp_path.iterdir()) == before
    assert result.agents or result.issues


def test_history_keeps_native_turn_ids_and_normalizes_known_metadata(tmp_path):
    path = tmp_path / "thread_history_1.sqlite"
    with closing(sqlite3.connect(path)) as connection:
        connection.executescript(HISTORY_SCHEMA)
        connection.executemany(
            "INSERT INTO thread_turns VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                ("agent-first", "turn-native", 1, "completed", EPOCH_SECONDS,
                 EPOCH_SECONDS + 1, 1_234),
                ("agent-first", "turn-next", 2, "unknown-future-status", None, None, None),
                ("agent-second", "turn-native", 1, "inProgress", EPOCH_SECONDS, None, None),
            ],
        )
        connection.executemany(
            "INSERT INTO thread_items VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                ("agent-first", "turn-native", "command-native", 1, "commandExecution",
                 EPOCH_MILLISECONDS + 99, json.dumps({"command": "CANARY_NOT_TELEMETRY"})),
                ("agent-first", "turn-native", "reply-native", 2, "agentMessage",
                 EPOCH_MILLISECONDS + 100, json.dumps({"text": "CANARY_NOT_TELEMETRY"})),
            ],
        )
        connection.commit()

    result = collect_history(path)
    turns = {(turn.agent_id, turn.native_id): turn for turn in result.turns}
    assert len({turn.id for turn in turns.values()}) == 3
    first = turns["agent-first", "turn-native"]
    assert first.status == "completed"
    assert first.started_at == datetime(2025, 1, 1, tzinfo=timezone.utc)
    assert first.ended_at == datetime(2025, 1, 1, 0, 0, 1, tzinfo=timezone.utc)
    assert first.duration_ms == 1_234
    assert turns["agent-second", "turn-native"].status == "running"
    assert turns["agent-first", "turn-next"].status is None
    assert turns["agent-first", "turn-next"].duration_ms is None
    activities = {event.kind: event for event in result.activity_events}
    assert set(activities) == {"command_execution", "agent_message"}
    assert activities["command_execution"].turn_id == first.id
    assert activities["command_execution"].occurred_at.microsecond == 99_000
    assert "CANARY_NOT_TELEMETRY" not in repr(result)
    assert not result.communication_events


def test_history_distinguishes_collaboration_activity_and_observed_sends(tmp_path):
    path = tmp_path / "thread_history_1.sqlite"
    activity = {
        "type": "subAgentActivity",
        "id": "activity-native",
        "agentPath": "synthetic/worker",
        "model": "synthetic-model",
        "reasoningEffort": "low",
    }
    wait = {
        "type": "collabAgentToolCall",
        "id": "wait-native",
        "tool": "wait",
        "status": "completed",
        "senderThreadId": "sender-native",
        "receiverThreadIds": ["receiver-native"],
    }
    send = {
        "type": "collabAgentToolCall",
        "id": "send-native",
        "tool": "sendInput",
        "status": "completed",
        "senderThreadId": "sender-native",
        "receiverThreadIds": ["receiver-native", "second-receiver-native"],
        "prompt": "CANARY_NOT_TELEMETRY",
    }
    failed = {**send, "id": "failed-native", "status": "failed"}
    with closing(sqlite3.connect(path)) as connection:
        connection.executescript(HISTORY_SCHEMA)
        connection.executemany(
            "INSERT INTO thread_items VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                ("sender-native", "turn-native", item["id"], index, item["type"],
                 EPOCH_MILLISECONDS, json.dumps(item))
                for index, item in enumerate((activity, wait, send, failed))
            ],
        )
        connection.commit()

    result = collect_history(path)
    assert sorted(event.kind for event in result.activity_events) == [
        "collab_agent_tool_call",
        "collab_agent_tool_call",
        "collab_agent_tool_call",
        "sub_agent_activity",
    ]
    activities = {event.native_id: event for event in result.activity_events}
    assert activities["activity-native"].model == "synthetic-model"
    assert activities["activity-native"].reasoning_effort == "low"
    assert activities["wait-native"].operation == "wait"
    assert activities["failed-native"].status == "failed"
    assert len(result.communication_events) == 2
    assert {
        (event.sender_agent_id, event.recipient_agent_id) for event in result.communication_events
    } == {
        ("sender-native", "receiver-native"),
        ("sender-native", "second-receiver-native"),
    }
    assert "CANARY_NOT_TELEMETRY" not in repr(result)
