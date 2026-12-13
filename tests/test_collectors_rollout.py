import json
from datetime import datetime, timezone

from mission_control.collectors.rollout import RolloutCollector


THREAD_ID = "aaaaaaaa-0000-1000-8000-aaaaaaaaaaaa"
TURN_ID = "aaaaaaaa-0000-1000-8000-bbbbbbbbbbbb"


def envelope(kind, ordinal, payload, timestamp="2025-01-01T01:00:00+01:00"):
    return {"type": kind, "ordinal": ordinal, "timestamp": timestamp, "payload": payload}


def session_meta(thread_id=THREAD_ID):
    return envelope("session_meta", 0, {"id": thread_id, "session_id": thread_id})


def counts(input_tokens, output_tokens, cached=None, reasoning=None):
    result = {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
    }
    if cached is not None:
        result["cached_input_tokens"] = cached
    if reasoning is not None:
        result["reasoning_output_tokens"] = reasoning
    return result


def token(ordinal, response_id, usage, running):
    return envelope("token_usage_record", ordinal, {
        "thread_id": THREAD_ID,
        "session_id": THREAD_ID,
        "turn_id": TURN_ID,
        "response_id": response_id,
        "usage": usage,
        "turn_token_usage": running,
        "thread_token_usage": running,
    })


def lines(*records):
    return b"".join(json.dumps(record).encode() + b"\n" for record in records)


def rollout_file(tmp_path):
    sessions = tmp_path / "sessions"
    path = sessions / "2025" / "01" / "01" / f"rollout-2025-01-01T00-00-00-{THREAD_ID}.jsonl"
    path.parent.mkdir(parents=True)
    return sessions, path


def test_rollout_projects_native_replies_and_keeps_cumulative_scopes_separate(tmp_path):
    sessions, path = rollout_file(tmp_path)
    first_usage = counts(10, 3, cached=2, reasoning=1)
    first_snapshot = first_usage
    second_snapshot = counts(20, 6, cached=4, reasoning=2)
    first = token(2, "response-a", first_usage, first_snapshot)
    second = token(4, "response-b", first_usage, second_snapshot)
    duplicate = token(5, "response-a", first_usage, first_snapshot)
    legacy = envelope("event_msg", 6, {
        "type": "token_count",
        "info": {"last_token_usage": first_usage, "total_token_usage": second_snapshot},
    })
    path.write_bytes(lines(
        session_meta(),
        envelope("event_msg", 1, {"type": "task_started", "turn_id": TURN_ID}),
        first,
        envelope("response_item", 3, {
            "type": "message",
            "id": "response-b",
            "content": [{"type": "output_text", "text": "CANARY_NOT_TELEMETRY"}],
        }),
        second,
        duplicate,
        legacy,
        envelope("inter_agent_communication_metadata", 7, {"trigger_turn": True}),
    ))

    result = RolloutCollector(sessions).collect()
    per_reply = [row for row in result.token_usage if row.scope == "usage"]
    assert {row.response_id for row in per_reply} == {"response-a", "response-b"}
    assert len(per_reply) == 2
    assert all(row.thread_id == THREAD_ID for row in per_reply)
    assert all(row.turn_id is not None and TURN_ID in row.turn_id for row in per_reply)
    assert all(row.observed_at == datetime(2025, 1, 1, tzinfo=timezone.utc) for row in per_reply)
    assert {row.total_tokens for row in per_reply} == {13}
    assert {row.uncached_input_tokens for row in per_reply} == {8}
    assert {row.cached_input_tokens for row in per_reply} == {2}
    assert {row.reasoning_output_tokens for row in per_reply} == {1}
    for scope in ("turn", "thread"):
        snapshots = [row for row in result.token_usage if row.scope == scope]
        assert [row.total_tokens for row in snapshots] == [13, 26]

    metadata = result.communication_events
    assert len(metadata) == 1
    assert metadata[0].sender_agent_id is None
    assert metadata[0].recipient_agent_id is None
    assert {"event_msg", "response_item"} <= {
        source.record_type for event in result.activity_events for source in event.sources
    }
    assert "CANARY_NOT_TELEMETRY" not in repr(result)


def test_rollout_resumes_incomplete_tail_and_preserves_complete_rows(tmp_path):
    sessions, path = rollout_file(tmp_path)
    first = token(1, "response-a", counts(10, 3), counts(10, 3))
    second = token(2, "response-b", counts(11, 4, cached=0), counts(21, 7))
    second_line = lines(second)
    cutoff = len(second_line) // 2
    path.write_bytes(lines(session_meta(), first) + second_line[:cutoff])
    collector = RolloutCollector(sessions)

    initial = collector.collect({THREAD_ID: path})
    assert {row.response_id for row in initial.token_usage} == {"response-a"}
    assert any("incomplete" in issue.code for issue in initial.issues)
    assert all(row.cached_input_tokens is None for row in initial.token_usage)
    assert all(row.uncached_input_tokens is None for row in initial.token_usage)

    with path.open("ab") as log:
        log.write(second_line[cutoff:])
    updated = collector.collect({THREAD_ID: path})
    usage = {row.response_id: row for row in updated.token_usage if row.scope == "usage"}
    assert set(usage) == {"response-a", "response-b"}
    assert usage["response-b"].cached_input_tokens == 0
    assert usage["response-b"].uncached_input_tokens == 11
    assert not any("incomplete" in issue.code for issue in updated.issues)
    assert collector.collect({THREAD_ID: path}).token_usage == updated.token_usage


def test_rollout_does_not_accumulate_stale_observations_after_rotation(tmp_path):
    sessions, path = rollout_file(tmp_path)
    old = token(1, "response-old", counts(10, 3), counts(10, 3))
    new = token(1, "response-new", counts(21, 4), counts(21, 4))
    path.write_bytes(lines(session_meta(), old))
    collector = RolloutCollector(sessions)
    first = collector.collect()
    assert {row.response_id for row in first.token_usage} == {"response-old"}

    replacement = path.with_suffix(".tmp")
    replacement.write_bytes(lines(session_meta(), new))
    replacement.replace(path)
    second = collector.collect()
    assert {row.response_id for row in second.token_usage} == {"response-new"}


def test_rollout_skips_malformed_complete_line_and_keeps_later_records(tmp_path):
    sessions, path = rollout_file(tmp_path)
    later = token(2, "response-later", counts(10, 3), counts(10, 3))
    path.write_bytes(lines(session_meta()) + b"{broken-json}\n" + lines(later))
    result = RolloutCollector(sessions).collect()

    assert {row.response_id for row in result.token_usage} == {"response-later"}
    assert any("invalid" in issue.code for issue in result.issues)


def test_rollout_keeps_independent_uses_without_response_ids(tmp_path):
    sessions, path = rollout_file(tmp_path)
    usage_without_ids = {
        "type": "token_usage_record",
        "timestamp": "2025-01-01T00:00:00Z",
        "payload": {"thread_id": THREAD_ID, "turn_id": TURN_ID, "usage": counts(10, 3)},
    }
    path.write_bytes(lines(session_meta(), usage_without_ids, usage_without_ids))
    result = RolloutCollector(sessions).collect()

    uses = [row for row in result.token_usage if row.scope == "usage"]
    assert len(uses) == 2
    assert len({row.id for row in uses}) == 2
    assert all(row.response_id is None for row in uses)


def test_rollout_does_not_merge_local_ordinals_across_files(tmp_path):
    sessions, first_path = rollout_file(tmp_path)
    second_path = first_path.with_name("rollout-synthetic-second.jsonl")
    usage_without_ids = envelope("token_usage_record", 1, {
        "thread_id": THREAD_ID,
        "turn_id": TURN_ID,
        "usage": counts(10, 3),
    })
    first_path.write_bytes(lines(session_meta(), usage_without_ids))
    second_path.write_bytes(lines(session_meta(), usage_without_ids))

    result = RolloutCollector(sessions).collect()

    uses = [row for row in result.token_usage if row.scope == "usage"]
    assert len(uses) == 2
    assert len({row.id for row in uses}) == 2


def test_forked_rollout_excludes_inherited_activity_and_tokens(tmp_path):
    sessions, path = rollout_file(tmp_path)
    parent_id = "bbbbbbbb-0000-1000-8000-aaaaaaaaaaaa"
    path.write_bytes(lines(
        envelope("session_meta", 0, {
            "id": THREAD_ID,
            "session_id": parent_id,
            "parent_thread_id": parent_id,
            "forked_from_id": parent_id,
            "subagent_history_start_ordinal": 4,
        }),
        envelope("session_meta", 1, {"id": parent_id, "session_id": parent_id}),
        envelope("response_item", 2, {"type": "message", "id": "inherited-response"}),
        token(3, "inherited-response", counts(12, 3), counts(12, 3)),
        envelope("event_msg", 4, {"type": "task_started", "turn_id": TURN_ID}),
        token(5, "child-response", counts(10, 3), counts(10, 3)),
    ))
    result = RolloutCollector(sessions).collect({THREAD_ID: path})

    assert [(agent.id, agent.session_id) for agent in result.agents] == [(THREAD_ID, parent_id)]
    assert {
        (edge.parent_agent_id, edge.child_agent_id) for edge in result.agent_edges
    } == {(parent_id, THREAD_ID)}
    assert "inherited-response" not in repr(result)
    assert {row.response_id for row in result.token_usage} == {"child-response"}
    assert [turn.native_id for turn in result.turns] == [TURN_ID]


def test_rollout_reads_legacy_only_token_counts_without_inventing_a_turn_total(tmp_path):
    sessions, path = rollout_file(tmp_path)
    path.write_bytes(lines(
        session_meta(),
        envelope("event_msg", 1, {"type": "task_started", "turn_id": TURN_ID}),
        envelope("event_msg", 2, {
            "type": "token_count",
            "info": {
                "last_token_usage": counts(7, 4),
                "total_token_usage": counts(10, 6),
            },
        }),
        envelope("event_msg", 3, {
            "type": "token_count",
            "info": {
                "last_token_usage": counts(5, 3),
                "total_token_usage": counts(15, 9),
            },
        }),
        envelope("event_msg", 4, {
            "type": "token_count",
            "info": {
                "last_token_usage": counts(5, 3),
                "total_token_usage": counts(15, 9),
            },
        }),
    ))
    result = RolloutCollector(sessions).collect()

    assert sorted((row.scope, row.total_tokens) for row in result.token_usage) == [
        ("thread", 16),
        ("thread", 24),
        ("usage", 8),
        ("usage", 11),
    ]
    assert all(row.response_id is None for row in result.token_usage)


def test_rollout_does_not_choose_incompatible_values_for_one_response(tmp_path):
    sessions, path = rollout_file(tmp_path)
    path.write_bytes(lines(
        session_meta(),
        token(1, "response-conflict", counts(10, 3), counts(10, 3)),
        token(2, "response-unrelated", counts(9, 3), counts(19, 6)),
        token(3, "response-conflict", counts(12, 4), counts(12, 4)),
    ))
    result = RolloutCollector(sessions).collect()

    assert {row.response_id for row in result.token_usage if row.scope == "usage"} == {
        "response-unrelated",
    }
    assert any("conflict" in issue.code for issue in result.issues)


def test_rollout_rejects_paths_outside_sessions_even_with_symlinks(tmp_path):
    sessions, link = rollout_file(tmp_path)
    outside = tmp_path / "rollout-outside.jsonl"
    outside.write_bytes(lines(
        session_meta(),
        token(1, "not-in-sessions", counts(7, 3), counts(7, 3)),
    ))
    link.symlink_to(outside)
    collector = RolloutCollector(sessions)

    direct = collector.collect({THREAD_ID: outside})
    via_link = collector.collect({THREAD_ID: link})
    assert not direct.token_usage
    assert not via_link.token_usage
    assert any("unsafe" in issue.code for issue in direct.issues)
    assert any("unsafe" in issue.code for issue in via_link.issues)
