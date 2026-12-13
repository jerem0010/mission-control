import asyncio
import json
import sqlite3
from contextlib import closing
from threading import Event, Lock

import pytest
from httpx import ASGITransport, AsyncClient

from mission_control.app import create_app
from mission_control.collectors.collection import NativeCollector, NativeSnapshot
from mission_control.collectors.common import Collection
from mission_control.collectors.tokens import summarize_tokens
from mission_control.telemetry import Project


API = "/api/v1"
ORIGIN = "http://127.0.0.1:8000"


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        now = 10.0

        def advance(self, seconds):
            self.now += seconds

    clock = Clock()
    monkeypatch.setattr("mission_control.api.monotonic", lambda: clock.now)
    return clock


def request(app, path, method="GET", **kwargs):
    async def send():
        async with AsyncClient(transport=ASGITransport(app=app), base_url=ORIGIN) as client:
            return await client.request(method, API + path, **kwargs)

    return asyncio.run(send())


class SyntheticCollector:
    def __init__(self):
        self.calls = 0
        self.broken = False
        self.name = "Initial"
        self.issue = None

    def collect(self):
        self.calls += 1
        if self.broken:
            raise RuntimeError("synthetic internal detail")
        data = Collection(projects=[
            Project(id="demo", name=self.name, sources=[{"source": "state_sqlite", "record_type": "projects"}])
        ])
        if self.issue:
            data.issue("session_jsonl", self.issue)
        return NativeSnapshot(data, summarize_tokens([], [], []))


def test_live_uses_default_interval_and_updates_success_time_without_revising_unchanged_data(clock, monkeypatch):
    monkeypatch.delenv("MISSION_CONTROL_LIVE_INTERVAL_SECONDS", raising=False)
    collector = SyntheticCollector()
    app = create_app(collector)
    initial = request(app, "/live", "POST")
    assert initial.status_code == 200
    assert initial.headers["cache-control"] == "no-store"
    first = initial.json()
    assert first["interval_seconds"] == 2
    assert isinstance(first["revision"], str) and first["revision"]
    assert first["issues"] == []
    assert first["collected_at"]
    assert collector.calls == 1

    clock.advance(1.99)
    assert request(app, "/live", "POST").json() == first
    assert collector.calls == 1
    clock.advance(0.02)
    unchanged = request(app, "/live", "POST").json()
    assert unchanged["revision"] == first["revision"]
    assert unchanged["collected_at"] > first["collected_at"]
    assert collector.calls == 2

    collector.name = "Changed"
    clock.advance(2)
    changed = request(app, "/live", "POST").json()
    assert changed["revision"] != first["revision"]
    assert request(app, "/projects").json()["items"][0]["name"] == "Changed"
    collector.issue = "incomplete_line"
    clock.advance(2)
    new_diagnostic = request(app, "/live", "POST").json()
    assert new_diagnostic["revision"] != changed["revision"]
    assert new_diagnostic["issues"] == [{"source": "session_jsonl", "code": "incomplete_line", "count": 1}]


def test_live_interval_can_be_configured_using_environment_and_rejects_invalid_values(monkeypatch):
    monkeypatch.setenv("MISSION_CONTROL_LIVE_INTERVAL_SECONDS", "1.25")
    assert request(create_app(SyntheticCollector()), "/live", "POST").json()["interval_seconds"] == 1.25

    monkeypatch.setenv("MISSION_CONTROL_LIVE_INTERVAL_SECONDS", "nan")
    with pytest.raises(ValueError, match="MISSION_CONTROL_LIVE_INTERVAL_SECONDS"):
        create_app(SyntheticCollector())


def test_live_revision_does_not_change_when_source_rows_are_reordered(clock):
    class ReorderingCollector(SyntheticCollector):
        def collect(self):
            native = super().collect()
            native.telemetry.projects.append(Project(
                id="other", name="Other", sources=[{"source": "state_sqlite", "record_type": "projects"}]
            ))
            if self.calls % 2 == 0:
                native.telemetry.projects.reverse()
            return native

    collector = ReorderingCollector()
    app = create_app(collector, live_interval=2)
    initial = request(app, "/live", "POST").json()
    clock.advance(2)
    reordered = request(app, "/live", "POST").json()
    assert collector.calls == 2
    assert initial["revision"] == reordered["revision"]


def test_live_throttles_failures_preserves_snapshot_and_recovers(clock):
    collector = SyntheticCollector()
    app = create_app(collector, live_interval=3.5)
    previous = request(app, "/live", "POST").json()
    assert previous["interval_seconds"] == 3.5

    collector.broken = True
    clock.advance(3.5)
    failure = request(app, "/live", "POST")
    assert failure.status_code == 503
    assert "synthetic internal detail" not in failure.text
    assert request(app, "/snapshot").json()["collected_at"] == previous["collected_at"]
    assert request(app, "/projects").json()["items"][0]["name"] == "Initial"

    collector.broken = False
    collector.name = "Recovered"
    clock.advance(1)
    assert request(app, "/live", "POST").status_code == 503
    assert collector.calls == 2
    clock.advance(2.5)
    recovered = request(app, "/live", "POST").json()
    assert recovered["revision"] != previous["revision"]
    assert recovered["collected_at"] > previous["collected_at"]
    assert request(app, "/projects").json()["items"][0]["name"] == "Recovered"
    assert collector.calls == 3


@pytest.mark.parametrize(
    ("method", "headers", "status"),
    [
        ("GET", {}, 405),
        ("POST", {"host": "evil.invalid"}, 400),
        ("POST", {"origin": "http://127.0.0.1:8001"}, 403),
        ("POST", {"origin": "null"}, 403),
        ("POST", {"sec-fetch-site": "cross-site"}, 403),
    ],
)
def test_live_rejects_disallowed_method_origin_and_host(method, headers, status):
    collector = SyntheticCollector()
    app = create_app(collector)
    assert request(app, "/live", method, headers=headers).status_code == status
    assert collector.calls == 0


@pytest.mark.parametrize("first_route", ["/live", "/refresh"])
def test_overlapping_live_and_manual_requests_share_collection(first_route):
    started = Event()
    release = Event()
    guard = Lock()
    root_collector = SyntheticCollector()
    active, peak = 0, 0

    class BlockingCollector:
        def collect(self):
            nonlocal active, peak
            with guard:
                active += 1
                peak = max(peak, active)
            try:
                started.set()
                if not release.wait(timeout=3):
                    raise TimeoutError("test failed to release collector")
                return root_collector.collect()
            finally:
                with guard:
                    active -= 1

    async def overlap():
        app = create_app(BlockingCollector())
        async with AsyncClient(transport=ASGITransport(app=app), base_url=ORIGIN) as client:
            first = asyncio.create_task(client.post(API + first_route))
            try:
                assert await asyncio.to_thread(started.wait, 2)
                other = "/refresh" if first_route == "/live" else "/live"
                waiting = [
                    asyncio.create_task(client.post(API + other)),
                    asyncio.create_task(client.post(API + "/live")),
                ]
                await asyncio.sleep(0.04)
            finally:
                release.set()
            return await asyncio.gather(first, *waiting)

    responses = asyncio.run(overlap())
    assert [response.status_code for response in responses] == [200, 200, 200]
    assert len({response.json()["collected_at"] for response in responses}) == 1
    assert root_collector.calls == peak == 1


def rollout_line(kind, ordinal, payload):
    return json.dumps({
        "type": kind,
        "ordinal": ordinal,
        "timestamp": "2025-01-01T00:00:00Z",
        "payload": payload,
    }).encode() + b"\n"


def token_line(index, response, increment, cumulative):
    return rollout_line("token_usage_record", index, {
        "thread_id": "root",
        "turn_id": "turn",
        "response_id": response,
        "usage": {"total_tokens": increment},
        "turn_token_usage": {"total_tokens": cumulative},
        "thread_token_usage": {"total_tokens": cumulative},
    })


def test_live_observes_commits_and_retries_incomplete_rollout_without_duplicate_tokens(tmp_path, clock):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    rollout = sessions / "rollout-synthetic.jsonl"
    rollout.write_bytes(
        rollout_line("session_meta", 0, {"id": "root", "session_id": "root"})
        + token_line(1, "response-1", 12, 12)
    )
    state_path = tmp_path / "state_5.sqlite"
    history_path = tmp_path / "thread_history_1.sqlite"
    params = {"session_id": "root"}
    app = create_app(NativeCollector(tmp_path), live_interval=1)

    with closing(sqlite3.connect(state_path)) as state, closing(sqlite3.connect(history_path)) as history:
        for connection in (state, history):
            assert connection.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
            connection.execute("PRAGMA wal_autocheckpoint=0")
        state.executescript("""
            CREATE TABLE threads(id TEXT PRIMARY KEY, source TEXT, rollout_path TEXT);
            CREATE TABLE thread_spawn_edges(parent_thread_id TEXT, child_thread_id TEXT, status TEXT);
        """)
        state.execute("INSERT INTO threads VALUES ('root', 'cli', ?)", (str(rollout),))
        state.commit()
        history.executescript("""
            CREATE TABLE thread_turns (
                thread_id TEXT, turn_id TEXT, status TEXT, started_at INTEGER, completed_at INTEGER,
                PRIMARY KEY (thread_id, turn_id)
            );
            CREATE TABLE thread_items (
                thread_id TEXT, turn_id TEXT, item_id TEXT, item_type TEXT, created_at_ms INTEGER,
                PRIMARY KEY (thread_id, turn_id, item_id)
            );
            INSERT INTO thread_turns VALUES ('root', 'turn', 'inProgress', 1735689600, NULL);
        """)

        initial = request(app, "/live", "POST").json()
        initial_topology = request(app, "/topology", params=params).json()
        assert len(initial_topology["agents"]) == 1
        assert initial_topology["agents"][0]["latest_turn"]["status"] == "running"

        state.execute("INSERT INTO threads VALUES ('worker', ?, NULL)", (
            json.dumps({"subagent": {"thread_spawn": {"parent_thread_id": "root"}}}),
        ))
        state.execute("INSERT INTO thread_spawn_edges VALUES ('root', 'worker', 'open')")
        state.execute("INSERT INTO threads VALUES ('new-session', 'cli', NULL)")
        history.execute("UPDATE thread_turns SET status='completed', completed_at=1735689601")
        history.execute(
            "INSERT INTO thread_items VALUES ('root', 'turn', 'activity', 'agentMessage', 1735689601000)"
        )
        clock.advance(1)
        assert request(app, "/live", "POST").json()["revision"] == initial["revision"]
        assert request(app, "/topology", params=params).json() == initial_topology
        state.commit()
        history.commit()

        complete = token_line(3, "response-2", 8, 20)
        half = len(complete) // 2
        with rollout.open("ab") as writer:
            writer.write(rollout_line("inter_agent_communication_metadata", 2, {
                "thread_id": "root", "turn_id": "turn", "sender_thread_id": "root", "recipient_thread_id": "worker",
            }))
            writer.write(complete[:half])

        def source_contents():
            paths = [state_path, history_path, rollout]
            paths.extend(path.with_name(path.name + "-wal") for path in (state_path, history_path))
            return {path: path.read_bytes() for path in paths}

        before = source_contents()
        clock.advance(1)
        changed = request(app, "/live", "POST").json()
        assert changed["revision"] != initial["revision"]
        assert source_contents() == before
        assert any(issue["code"] == "incomplete_line" for issue in changed["issues"])
        topology = request(app, "/topology", params=params).json()
        agents = {agent["id"]: agent for agent in topology["agents"]}
        assert set(agents) == {"root", "worker"}
        assert agents["root"]["latest_turn"]["status"] == "completed"
        assert agents["root"]["lifecycle_status"] is None
        assert agents["worker"]["latest_turn"] is None
        assert topology["edges"][0]["relationship_status"] == "open"
        assert {row["id"] for row in request(app, "/sessions").json()["items"]} == {"root", "new-session"}
        activity = request(app, "/activities", params=params).json()["items"]
        assert [item["native_id"] for item in activity] == ["activity"]
        communication = request(app, "/communications", params=params).json()["items"]
        assert [(item["sender_agent_id"], item["recipient_agent_id"]) for item in communication] == [
            ("root", "worker")
        ]
        observations = {**params, "scope": "response"}
        assert request(app, "/token-observations", params=observations).json()["total"] == 1

        with rollout.open("ab") as writer:
            writer.write(complete[half:])
            writer.write(token_line(4, "response-2", 8, 20))
        clock.advance(1)
        final = request(app, "/live", "POST").json()
        assert final["revision"] != changed["revision"]
        assert all(issue["code"] != "incomplete_line" for issue in final["issues"])
        result = request(app, "/token-observations", params=observations).json()
        assert result["total"] == 2
        assert {row["response_id"]: row["total_tokens"] for row in result["items"]} == {
            "response-1": 12, "response-2": 8,
        }
        summary = request(app, "/tokens", params={**params, "agent_id": "root"}).json()
        assert summary["agent"]["thread"]["total_tokens"] == 20
        assert summary["session"]["known_threads"] == 2
        assert summary["session"]["threads_with_snapshot"] == 1
        assert summary["session"]["totals"]["total_tokens"] is None
