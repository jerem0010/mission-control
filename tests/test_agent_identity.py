import json
import sqlite3
from contextlib import closing

from mission_control.collectors.rollout import RolloutCollector
from mission_control.collectors.state import collect_state


def test_state_keeps_native_nickname_separate_from_profile(tmp_path):
    path = tmp_path / "state_5.sqlite"
    spawn = {"subagent": {"thread_spawn": {
        "parent_thread_id": "root", "agent_nickname": "Fallback", "agent_role": "Reviewer"
    }}}
    with closing(sqlite3.connect(path)) as connection:
        connection.executescript("""
            CREATE TABLE threads (id TEXT, source TEXT, agent_nickname TEXT, agent_role TEXT);
            CREATE TABLE thread_spawn_edges (parent_thread_id TEXT, child_thread_id TEXT);
            INSERT INTO threads VALUES ('root', 'cli', NULL, NULL);
        """)
        connection.execute(
            "INSERT INTO threads VALUES (?, ?, ?, ?)",
            ("native-child", json.dumps(spawn), "Known instance", None),
        )
        connection.commit()

    agents = {agent.id: agent for agent in collect_state(path).agents}
    assert agents["native-child"].thread_id == "native-child"
    assert agents["native-child"].instance_name == "Known instance"
    assert agents["native-child"].specialization == "Reviewer"
    assert agents["root"].instance_name is None
    assert agents["root"].specialization is None


def test_rollout_supplies_nickname_from_spawn_metadata(tmp_path):
    source = {"subagent": {"thread_spawn": {
        "parent_thread_id": "root", "agent_nickname": "Synthetic instance"
    }}}
    path = tmp_path / "rollout-synthetic.jsonl"
    path.write_text(json.dumps({
        "type": "session_meta",
        "payload": {"id": "native-child", "session_id": "root", "source": source},
    }) + "\n", encoding="utf-8")

    agent, = RolloutCollector(tmp_path).collect().agents
    assert agent.instance_name == "Synthetic instance"
    assert agent.specialization is None


def test_invalid_unicode_in_rollout_name_does_not_hide_the_agent(tmp_path):
    path = tmp_path / "rollout-synthetic.jsonl"
    path.write_text(json.dumps({
        "type": "session_meta",
        "payload": {
            "id": "root",
            "session_id": "root",
            "agent_nickname": "\ud800",
            "agent_role": "Révision",
        },
    }) + "\n", encoding="utf-8")

    agent, = RolloutCollector(tmp_path).collect().agents
    assert agent.instance_name is None
    assert agent.specialization == "Révision"
