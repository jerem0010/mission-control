import json
import sqlite3
from contextlib import closing
from pathlib import Path

from mission_control.collectors.collection import NativeCollector, _merge
from mission_control.collectors.common import Collection, turn_id
from mission_control.collectors.tokens import summarize_tokens
from mission_control.telemetry import Agent, Session, TokenUsage, Turn

STATE = {"source": "state_sqlite", "record_type": "threads"}
HISTORY = {"source": "history_sqlite", "record_type": "thread_turns"}
ROLLOUT = {"source": "session_jsonl", "record_type": "token_usage_record"}


def usage(thread, scope, ordinal, total, *, response=None, stream="synthetic-stream"):
    return TokenUsage(
        id=f"{thread}-{scope}-{ordinal}-{stream}",
        sources=(ROLLOUT,),
        thread_id=thread,
        turn_id=turn_id(thread, "turn"),
        response_id=response,
        source_ordinal=ordinal,
        stream_id=stream,
        scope=scope,
        total_tokens=total,
    )


def test_token_summary_never_adds_response_turn_and_thread_views():
    observations = [
        usage("root", "usage", 1, 10, response="response-a"),
        usage("root", "usage", 2, 10, response="response-b"),
        usage("root", "turn", 1, 10),
        usage("root", "turn", 2, 20),
        usage("root", "thread", 1, 10),
        usage("root", "thread", 2, 30),
        usage("child", "thread", 1, 5, stream="child-stream"),
    ]
    sessions = [Session(id="root", root_agent_id="root", sources=(STATE,))]
    child = Agent(id="child", thread_id="child", session_id="root", sources=(STATE,))

    summary = summarize_tokens(reversed(observations), sessions, [child])
    assert {record.total_tokens for record in summary.responses.values()} == {10}
    assert set(summary.responses) == {("root", "response-a"), ("root", "response-b")}
    assert summary.turns[turn_id("root", "turn")].total_tokens == 20
    assert summary.threads["root"].total_tokens == 30
    assert summary.sessions["root"].totals.total_tokens == 35
    assert summary.sessions["root"].totals.cached_input_tokens is None
    assert summary.sessions["root"].known_threads == 2
    assert summary.sessions["root"].threads_with_snapshot == 2


def test_token_summary_keeps_partial_and_conflicting_cumulative_usage_unknown():
    observations = [
        usage("root", "thread", 1, 30),
        usage("root", "thread", 2, 40, stream="alternate-stream"),
        usage("child", "thread", 1, 5),
    ]
    sessions = [Session(id="root", root_agent_id="root", sources=(STATE,))]
    agents = [Agent(id="child", thread_id="child", session_id="root", sources=(STATE,))]

    summary = summarize_tokens(observations, sessions, agents)
    assert "root" not in summary.threads
    assert summary.sessions["root"].known_threads == 2
    assert summary.sessions["root"].threads_with_snapshot == 1
    assert summary.sessions["root"].totals.total_tokens is None


def test_token_summary_rejects_regressing_cumulative_counts():
    observations = [
        usage("root", "thread", 1, 30),
        usage("root", "thread", 2, 20),
    ]
    session = Session(id="root", root_agent_id="root", sources=(STATE,))
    summary = summarize_tokens(observations, [session], [])

    assert "root" not in summary.threads
    assert summary.sessions["root"].totals.total_tokens is None


def test_merge_prefers_history_and_keeps_conflicting_session_unknown():
    identity = turn_id("root", "turn")
    state = Collection(agents=[Agent(id="root", session_id="one", sources=(STATE,))])
    history = Collection(turns=[
        Turn(id=identity, agent_id="root", status="completed", sources=(HISTORY,))
    ])
    rollout = Collection(
        agents=[Agent(id="root", session_id="two", model="example", sources=(ROLLOUT,))],
        turns=[Turn(id=identity, agent_id="root", status="running", duration_ms=500, sources=(ROLLOUT,))],
    )

    merged = _merge(state, history, rollout)
    assert len(merged.agents) == len(merged.turns) == 1
    assert merged.agents[0].session_id is None
    assert merged.agents[0].model == "example"
    assert merged.turns[0].status == "completed"
    assert merged.turns[0].duration_ms == 500
    assert len(merged.turns[0].sources) == 2
    assert merged.issues[0].code == "conflicting_session_affiliation"


def test_sqlite_cache_invalidates_when_wal_changes(tmp_path, monkeypatch):
    state = tmp_path / "state_5.sqlite"
    state.touch()
    queries = []

    def read(path: Path) -> Collection:
        queries.append(path)
        return Collection()

    monkeypatch.setattr("mission_control.collectors.collection.collect_state", read)
    monkeypatch.setattr("mission_control.collectors.collection.collect_history", read)
    collector = NativeCollector(tmp_path)
    collector.collect(rollout_limit=0)
    collector.collect(rollout_limit=0)
    assert queries.count(state) == 1

    (tmp_path / "state_5.sqlite-wal").write_bytes(b"synthetic change")
    collector.collect(rollout_limit=0)
    assert queries.count(state) == 2


def test_native_collection_joins_rollout_response_and_history_turn(tmp_path):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    path = sessions / "rollout-demo.jsonl"
    counters = {"input_tokens": 8, "output_tokens": 2, "total_tokens": 10}
    path.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": "root", "session_id": "root"}})
        + "\n"
        + json.dumps(
            {
                "type": "token_usage_record",
                "payload": {
                    "thread_id": "root",
                    "turn_id": "native-turn",
                    "response_id": "native-response",
                    "usage": counters,
                    "turn_token_usage": counters,
                    "thread_token_usage": counters,
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    with closing(sqlite3.connect(tmp_path / "state_5.sqlite")) as state:
        state.executescript(
            """
            CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, source TEXT);
            CREATE TABLE thread_spawn_edges (parent_thread_id TEXT, child_thread_id TEXT);
            """
        )
        state.execute("INSERT INTO threads VALUES ('root', ?, 'cli')", (str(path),))
        state.commit()
    with closing(sqlite3.connect(tmp_path / "thread_history_1.sqlite")) as history:
        history.executescript(
            """
            CREATE TABLE thread_turns (thread_id TEXT, turn_id TEXT, status TEXT, duration_ms INTEGER);
            INSERT INTO thread_turns VALUES ('root', 'native-turn', 'completed', 100);
            """
        )

    snapshot = NativeCollector(tmp_path).collect()

    assert len(snapshot.telemetry.sessions) == 1
    assert len(snapshot.telemetry.agents[0].sources) == 2
    record = snapshot.usage.responses["root", "native-response"]
    turn = snapshot.telemetry.turns[0]
    assert record.turn_id == turn.id
    assert turn.status == "completed"
    assert snapshot.usage.turns[turn.id].total_tokens == 10
    assert snapshot.usage.sessions["root"].totals.total_tokens == 10
