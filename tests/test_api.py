import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from threading import Lock
from time import sleep

import pytest
from httpx import ASGITransport, AsyncClient

from mission_control.app import create_app
from mission_control.collectors.collection import NativeSnapshot
from mission_control.collectors.common import Collection, turn_id
from mission_control.collectors.tokens import summarize_tokens
from mission_control.telemetry import (
    ActivityEvent,
    Agent,
    AgentEdge,
    CommunicationEvent,
    Project,
    Session,
    TokenUsage,
    Turn,
)

BASE_URL = "http://127.0.0.1:8000"
API = "/api/v1"
ROOT = "main/opaque id:?&"
CHILD = "child-native"
OTHER = "separate-session"
PROJECT = "project-alpha"
STATE = {"source": "state_sqlite", "record_type": "threads", "record_key": "synthetic-private-key"}
HISTORY = {"source": "history_sqlite", "record_type": "thread_turns"}
ROLLOUT = {"source": "session_jsonl", "record_type": "token_usage_record"}


def dt(hour):
    return datetime(2025, 1, 1, hour, tzinfo=timezone.utc)


def request(app, path, *, method="GET", **kwargs):
    async def send():
        async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
            return await client.request(method, path, **kwargs)

    return asyncio.run(send())


@dataclass
class FixtureCollector:
    snapshot: NativeSnapshot
    calls: int = 0
    broken: bool = False

    def collect(self):
        self.calls += 1
        if self.broken:
            raise RuntimeError("internal-source-error-canary")
        return self.snapshot


@pytest.fixture
def collector():
    agents = [
        Agent(id=ROOT, thread_id=ROOT, session_id=ROOT, sources=(STATE,)),
        Agent(
            id=CHILD, thread_id=CHILD, session_id=ROOT, specialization="specialized-worker",
            reported_tokens_used=1_234, sources=(STATE,),
        ),
        Agent(id=OTHER, thread_id=OTHER, session_id=OTHER, sources=(STATE,)),
    ]
    sessions = [
        Session(id=ROOT, root_agent_id=ROOT, project_id=PROJECT, sources=(STATE,)),
        Session(id=OTHER, root_agent_id=OTHER, sources=(STATE,)),
    ]
    native_turn = turn_id(CHILD, "child-complete")
    turns = [
        Turn(id="older-start", agent_id=ROOT, status="completed", started_at=dt(1), ended_at=dt(12),
             sources=(HISTORY,)),
        Turn(id="newer-start", agent_id=ROOT, status="running", started_at=dt(5), sources=(HISTORY,)),
        Turn(id=native_turn, agent_id=CHILD, native_id="child-complete", status="completed",
             started_at=dt(2), ended_at=dt(5), duration_ms=500, sources=(HISTORY,)),
        Turn(id="unknown-time", agent_id=ROOT, status="failed", sources=(HISTORY,)),
    ]
    edges = [
        AgentEdge(id="parent-child", parent_agent_id=ROOT, child_agent_id=CHILD,
                  relationship_status="open", sources=(STATE,)),
        AgentEdge(id="dangling", parent_agent_id=CHILD, child_agent_id="missing-agent", sources=(STATE,)),
        AgentEdge(id="foreign", parent_agent_id=CHILD, child_agent_id=OTHER, sources=(STATE,)),
    ]
    activities = [
        ActivityEvent(id="activity-z", agent_id=CHILD, kind="sub_agent_activity", occurred_at=dt(2),
                      sources=(HISTORY,)),
        ActivityEvent(id="activity-a", agent_id=ROOT, kind="agent_message", occurred_at=dt(2),
                      sources=(HISTORY,)),
        ActivityEvent(id="activity-unknown", agent_id=CHILD, kind="collab_agent_tool_call",
                      sources=(HISTORY,)),
    ]
    communications = [
        CommunicationEvent(id="participant-owner", sender_agent_id=CHILD, recipient_agent_id=OTHER,
                           occurred_at=dt(6), sources=(ROLLOUT,)),
        CommunicationEvent(id="turn-owner", turn_id=native_turn, occurred_at=dt(4), sources=(ROLLOUT,)),
        CommunicationEvent(id="unattributed", trigger_turn=True, sources=(ROLLOUT,)),
    ]
    counters = [
        TokenUsage(id="response", agent_id=CHILD, thread_id=CHILD, turn_id=native_turn,
                   response_id="child-response", scope="usage", total_tokens=11, sources=(ROLLOUT,)),
        TokenUsage(id="turn", agent_id=CHILD, thread_id=CHILD, turn_id=native_turn,
                   scope="turn", total_tokens=20, sources=(ROLLOUT,)),
        TokenUsage(id="thread", agent_id=CHILD, thread_id=CHILD, scope="thread",
                   total_tokens=32, sources=(ROLLOUT,)),
    ]
    telemetry = Collection(
        projects=[Project(id=PROJECT, name="Synthetic", roots=("/synthetic/project",), sources=(STATE,))],
        sessions=sessions,
        agents=agents,
        agent_edges=edges,
        turns=turns,
        activity_events=activities,
        communication_events=communications,
        token_usage=counters,
    )
    telemetry.issue("session_jsonl", "incomplete_line")
    return FixtureCollector(NativeSnapshot(telemetry, summarize_tokens(counters, sessions, agents)))


def test_snapshots_are_lazy_cached_until_refresh_and_safely_report_errors(collector):
    app = create_app(collector)
    assert collector.calls == 0
    initial = request(app, f"{API}/snapshot")
    assert initial.status_code == 200
    assert initial.headers["cache-control"] == "no-store"
    assert initial.json()["issues"] == [{"source": "session_jsonl", "code": "incomplete_line", "count": 1}]
    collected_at = datetime.fromisoformat(initial.json()["collected_at"].replace("Z", "+00:00"))
    assert collected_at.utcoffset().total_seconds() == 0
    assert request(app, f"{API}/snapshot").json() == initial.json()
    assert request(app, f"{API}/projects").status_code == 200
    assert collector.calls == 1

    refresh = request(app, f"{API}/refresh", method="POST")
    assert refresh.status_code == 200
    assert collector.calls == 2
    assert request(app, f"{API}/snapshot").json() == refresh.json()

    collector.broken = True
    error = request(app, f"{API}/refresh", method="POST")
    assert error.status_code == 503
    assert "internal-source-error-canary" not in error.text


def test_concurrent_refreshes_do_not_share_an_active_collector(collector):
    active = 0
    maximum_active = 0
    monitor = Lock()

    class SlowCollector:
        def collect(self):
            nonlocal active, maximum_active
            with monitor:
                active += 1
                maximum_active = max(active, maximum_active)
            try:
                sleep(0.02)
                return collector.collect()
            finally:
                with monitor:
                    active -= 1

    async def refresh_twice():
        transport = ASGITransport(app=create_app(SlowCollector()))
        async with AsyncClient(transport=transport, base_url=BASE_URL) as client:
            return await asyncio.gather(*(client.post(f"{API}/refresh") for _ in range(2)))

    results = asyncio.run(refresh_twice())
    assert [result.status_code for result in results] == [200, 200]
    assert collector.calls == 2
    assert maximum_active == 1


def test_projects_sessions_topology_and_agent_status_are_kept_distinct(collector):
    app = create_app(collector)
    projects = request(app, f"{API}/projects")
    assert projects.json() == {"items": [{"id": PROJECT, "name": "Synthetic", "roots": ["/synthetic/project"]}]}
    all_sessions = request(app, f"{API}/sessions").json()["items"]
    project_sessions = request(app, f"{API}/sessions", params={"project_id": PROJECT}).json()["items"]
    unassigned = request(app, f"{API}/sessions", params={"unassigned": "true"}).json()["items"]
    assert {session["id"] for session in all_sessions} == {ROOT, OTHER}
    assert [session["id"] for session in project_sessions] == [ROOT]
    assert [session["id"] for session in unassigned] == [OTHER]

    topology = request(app, f"{API}/topology", params={"session_id": ROOT})
    assert topology.status_code == 200
    assert topology.json()["session"]["id"] == ROOT
    assert {agent["id"] for agent in topology.json()["agents"]} == {ROOT, CHILD}
    assert {edge["id"] for edge in topology.json()["edges"]} == {"parent-child", "dangling"}
    assert "synthetic-private-key" not in topology.text
    assert "sources" not in topology.text

    root = request(app, f"{API}/agent", params={"agent_id": ROOT}).json()
    assert root["latest_turn"]["id"] == "newer-start"
    child = request(app, f"{API}/agent", params={"agent_id": CHILD}).json()
    assert child["lifecycle_status"] is None
    assert child["latest_turn"]["status"] == "completed"
    assert child["model"] is None
    assert child["reasoning_effort"] is None
    assert child["instance_name"] is None
    found = request(app, f"{API}/agent", params={"agent_id": OTHER}).json()
    assert found["latest_turn"] is None


def test_paginated_rows_keep_unknown_dates_last_and_stable_ties(collector):
    app = create_app(collector)
    params = {"session_id": ROOT, "limit": 1}
    first = request(app, f"{API}/turns", params=params).json()
    assert [item["id"] for item in first["items"]] == ["older-start"]
    assert first["total"] == 4
    assert first["next_offset"] == 1
    last = request(app, f"{API}/turns", params={**params, "offset": 3}).json()
    assert [item["id"] for item in last["items"]] == ["unknown-time"]
    assert last["next_offset"] is None

    activities = request(app, f"{API}/activities", params={"session_id": ROOT}).json()
    activity_ids = [item["id"] for item in activities["items"]]
    assert activity_ids == ["activity-a", "activity-z", "activity-unknown"]
    child = request(app, f"{API}/activities", params={"session_id": ROOT, "agent_id": CHILD}).json()
    assert [item["id"] for item in child["items"]] == ["activity-z", "activity-unknown"]


def test_communications_join_observed_participants_or_turn_and_keep_unknowns(collector):
    app = create_app(collector)
    attributed = request(app, f"{API}/communications", params={"session_id": ROOT}).json()["items"]
    assert [event["id"] for event in attributed] == ["participant-owner", "turn-owner"]
    assert attributed[1]["sender_agent_id"] is None
    assert attributed[1]["recipient_agent_id"] is None
    other_session = request(app, f"{API}/communications", params={"session_id": OTHER}).json()["items"]
    assert [event["id"] for event in other_session] == ["participant-owner"]
    unattributed = request(app, f"{API}/communications", params={"unassigned": "true"}).json()["items"]
    assert [event["id"] for event in unattributed] == ["unattributed"]
    assert unattributed[0]["trigger_turn"] is True
    assert unattributed[0]["turn_id"] is None


def test_tokens_keep_scopes_coverage_and_reported_counter_separate(collector):
    app = create_app(collector)
    params = {"session_id": ROOT, "agent_id": CHILD}
    summary = request(app, f"{API}/tokens", params=params).json()
    assert summary["session"]["known_threads"] == 2
    assert summary["session"]["threads_with_snapshot"] == 1
    assert summary["session"]["totals"]["total_tokens"] is None
    assert summary["agent"]["reported_tokens_used"] == 1_234
    assert summary["agent"]["thread"]["total_tokens"] == 32
    for scope, total in (("response", 11), ("turn", 20), ("thread", 32)):
        observations = request(app, f"{API}/token-observations", params={**params, "scope": scope}).json()
        assert observations["total"] == 1
        assert observations["items"][0]["total_tokens"] == total
        assert observations["items"][0]["cached_input_tokens"] is None
        assert "source_ordinal" not in observations["items"][0]


@pytest.mark.parametrize(("path", "params", "status"), [
    ("/topology", {"session_id": "undefined"}, 404),
    ("/agent", {"agent_id": "undefined"}, 404),
    ("/turns", {"session_id": ROOT, "agent_id": OTHER}, 404),
    ("/turns", {"session_id": ROOT, "limit": 201}, 422),
    ("/activities", {"session_id": ROOT, "offset": -1}, 422),
    ("/communications", {"session_id": ROOT, "unassigned": "true"}, 422),
    ("/communications", {"unassigned": "true", "agent_id": CHILD}, 422),
    ("/token-observations", {"session_id": ROOT, "scope": "other"}, 422),
])
def test_invalid_parameters_unknown_entities_and_cross_session_access(collector, path, params, status):
    assert request(create_app(collector), API + path, params=params).status_code == status


def test_browser_resources_are_local_and_cross_site_refresh_is_rejected(collector):
    app = create_app(collector)
    invalid_host = request(app, "/", headers={"host": "other.invalid"})
    assert invalid_host.status_code == 400
    for origin in ("https://other.invalid", "http://127.0.0.1:9000", "null"):
        rejected = request(app, f"{API}/refresh", method="POST", headers={"origin": origin})
        assert rejected.status_code == 403
    assert collector.calls == 0

    page = request(app, "/")
    assert page.status_code == 200
    csp = page.headers["content-security-policy"]
    assert "default-src" in csp and "'self'" in csp
    assert "'unsafe-inline'" not in csp
    assert "/assets/styles.css" in page.text
    assert "/assets/app.js" in page.text
    assert request(app, "/assets/styles.css").status_code == 200
    assert request(app, "/assets/app.js").status_code == 200
    same_origin = request(app, f"{API}/refresh", method="POST", headers={"origin": BASE_URL})
    assert same_origin.status_code == 200
