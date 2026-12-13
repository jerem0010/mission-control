import json

import pytest

from mission_control.collectors.rollout import RolloutCollector


def _line(kind, **fields):
    return json.dumps({"type": kind, "payload": fields}).encode() + b"\n"


@pytest.mark.parametrize("has_attestation", [True, False])
def test_missing_rollout_reference_needs_native_attestation_to_be_reclassified(
    tmp_path, has_attestation
):
    sessions = tmp_path.resolve() / "sessions"
    sessions.mkdir()
    thread_id = "thread-native"
    discovered = sessions / f"rollout-replacement-{thread_id}.jsonl"
    missing = sessions / f"rollout-previous-{thread_id}.jsonl"
    discovered.write_bytes(
        _line("session_meta", id=thread_id, session_id=thread_id)
        if has_attestation
        else _line("response_item", id="synthetic-event", thread_id=thread_id)
    )
    collector = RolloutCollector(sessions)

    result = collector.collect({thread_id: missing})

    expected = "stale_rollout_reference" if has_attestation else "missing_file"
    assert {issue.code for issue in result.issues} == {expected}
    if has_attestation:
        assert [item.id for item in result.agents] == [thread_id]

    outside_sessions = sessions.parent / "rollout-rejected.jsonl"
    outside_sessions.write_bytes(_line("session_meta", id="never-open", session_id="never-open"))
    result = collector.collect({thread_id: outside_sessions})
    assert {issue.code for issue in result.issues} == {"unsafe_path"}
    assert {item.id for item in result.agents} <= {thread_id}


def test_live_rollout_provenance_is_bounded_for_repeated_turn_events(tmp_path):
    rollout = tmp_path / "rollout-turn.jsonl"
    rollout.write_bytes(
        _line("session_meta", id="session-native", session_id="session-native")
        + _line("event_msg", type="task_started", id="synthetic-start", turn_id="turn-native")
    )
    collector = RolloutCollector(tmp_path, record_limit=2)
    assert collector.collect().turns[0].status == "running"

    with rollout.open("ab") as stream:
        for index in range(25):
            repeated = _line(
                "event_msg", type="task_complete", id=f"synthetic-update-{index}",
                turn_id="turn-native",
            )
            stream.write(repeated + repeated)
        stream.write(
            _line("event_msg", type="task_complete", id="synthetic-final", turn_id="turn-native")
        )

    result = collector.collect()
    assert len(result.turns) == 1
    turn = result.turns[0]
    assert turn.status == "completed"
    assert len(turn.sources) == 2
    assert "synthetic-start" in turn.sources[0].record_key
    assert "synthetic-final" in turn.sources[-1].record_key


def test_rollout_collector_refuses_a_symlinked_codex_root(tmp_path):
    external = tmp_path / "external"
    sessions = external / "sessions"
    sessions.mkdir(parents=True)
    (sessions / "rollout-canary.jsonl").write_bytes(
        _line("session_meta", id="never-open", session_id="never-open")
    )
    codex = tmp_path / ".codex"
    codex.symlink_to(external, target_is_directory=True)

    result = RolloutCollector(codex / "sessions").collect()

    assert {issue.code for issue in result.issues} == {"unsafe_path"}
    assert not result.agents
