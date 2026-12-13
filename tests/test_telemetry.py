import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from pydantic import ValidationError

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

FIXTURES = Path(__file__).parent / "fixtures"
SOURCE = {"source": "state_sqlite", "record_type": "synthetic_row"}


@pytest.fixture
def normalized() -> dict:
    return json.loads((FIXTURES / "normalized.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    ("collection", "model"),
    [
        ("projects", Project),
        ("sessions", Session),
        ("agents", Agent),
        ("agent_edges", AgentEdge),
        ("turns", Turn),
        ("activity_events", ActivityEvent),
        ("communication_events", CommunicationEvent),
        ("token_usage", TokenUsage),
    ],
)
def test_normalized_fixture_round_trips(normalized, collection, model):
    records = [model.model_validate(item) for item in normalized[collection]]

    assert records
    assert len({record.id for record in records}) == len(records)
    for record in records:
        assert model.model_validate_json(record.model_dump_json()) == record


def test_open_edge_can_have_a_child_with_multiple_terminated_turns(normalized):
    edges = [AgentEdge.model_validate(item) for item in normalized["agent_edges"]]
    turns = [Turn.model_validate(item) for item in normalized["turns"]]

    assert any(
        sum(turn.agent_id == edge.child_agent_id for turn in turns) > 1
        and any(
            turn.agent_id == edge.child_agent_id and turn.status == "completed"
            for turn in turns
        )
        for edge in edges
        if edge.relationship_status == "open"
    )


def test_agent_graph_supports_deep_chains_and_open_specializations():
    depth = 1_500
    agents = [
        Agent(id=f"agent-{index}", sources=(SOURCE,), specialization=f"role-{index}")
        for index in range(depth + 1)
    ]
    edges = [
        AgentEdge(
            id=f"edge-{index}",
            sources=(SOURCE,),
            parent_agent_id=parent.id,
            child_agent_id=child.id,
        )
        for index, (parent, child) in enumerate(zip(agents, agents[1:]))
    ]
    children = {edge.parent_agent_id: edge.child_agent_id for edge in edges}
    current = agents[0].id
    for _ in range(depth):
        current = children[current]
    assert current == agents[-1].id


def test_unknown_values_are_distinct_from_observed_zero():
    usage = TokenUsage(
        id="synthetic-token", sources=(SOURCE,), scope="usage", cached_input_tokens=0
    )
    response = usage.model_dump(mode="json")

    assert response["cached_input_tokens"] == 0
    assert response["input_tokens"] is None
    assert response["uncached_input_tokens"] is None


@pytest.mark.parametrize(
    "counts",
    [
        {"input_tokens": -1},
        {"input_tokens": True},
        {"input_tokens": 3, "cached_input_tokens": 4},
        {"input_tokens": 5, "cached_input_tokens": 2, "uncached_input_tokens": 2},
        {"output_tokens": 2, "reasoning_output_tokens": 3},
    ],
)
def test_rejects_invalid_token_counters(counts):
    with pytest.raises(ValidationError):
        TokenUsage(id="synthetic-token", sources=(SOURCE,), scope="usage", **counts)


def test_all_token_scopes_have_distinct_observations(normalized):
    records = [TokenUsage.model_validate(item) for item in normalized["token_usage"]]
    assert {record.scope for record in records} == {"usage", "turn", "thread"}
    assert any(
        first.id != second.id
        and first.scope == second.scope == "turn"
        and first.turn_id is not None
        and first.turn_id == second.turn_id
        and first.total_tokens != second.total_tokens
        for first in records
        for second in records
    )


@pytest.mark.parametrize(
    ("fixture", "tables"),
    [
        ("state.sql", {"threads", "thread_spawn_edges", "projects", "project_roots"}),
        ("thread_history.sql", {"thread_turns", "thread_items"}),
    ],
)
def test_raw_sql_fixtures_can_be_loaded(fixture, tables):
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.executescript((FIXTURES / fixture).read_text(encoding="utf-8"))
        names = connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        assert tables <= {name for (name,) in names}


def test_raw_log_represents_the_four_source_record_types():
    records = [
        json.loads(line)
        for line in (FIXTURES / "session.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert {
        "token_usage_record",
        "inter_agent_communication_metadata",
        "event_msg",
        "response_item",
    } <= {record["type"] for record in records}


def test_token_fixture_projects_each_source_observation_once_per_scope(normalized):
    source_records = [
        json.loads(line)
        for line in (FIXTURES / "session.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    token_rows = [row for row in source_records if row["type"] == "token_usage_record"]
    expected_keys = {row["id"] for row in token_rows}
    assert len(expected_keys) < len(token_rows)

    tokens = [TokenUsage.model_validate(item) for item in normalized["token_usage"]]
    observed = [(record.sources[0].record_key, record.scope) for record in tokens]
    assert len(observed) == len(set(observed))
    assert set(observed) == {
        (key, scope) for key in expected_keys for scope in ("usage", "turn", "thread")
    }
