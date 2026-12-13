"""Select comparable token observations and summarize known session threads."""

from collections import defaultdict
from dataclasses import dataclass, fields
from typing import Iterable

from mission_control.telemetry import Agent, Session, TokenUsage


@dataclass(frozen=True)
class TokenTotals:
    input_tokens: int | None
    cached_input_tokens: int | None
    cache_write_input_tokens: int | None
    uncached_input_tokens: int | None
    output_tokens: int | None
    reasoning_output_tokens: int | None
    total_tokens: int | None

    @classmethod
    def sum_known(cls, records: list[TokenUsage], expected: int) -> "TokenTotals":
        totals = {}
        for field in fields(cls):
            values = [getattr(record, field.name) for record in records]
            totals[field.name] = (
                sum(values)
                if values and len(values) == expected and None not in values
                else None
            )
        return cls(**totals)


@dataclass(frozen=True)
class SessionTokenUsage:
    known_threads: int
    threads_with_snapshot: int
    totals: TokenTotals


@dataclass(frozen=True)
class TokenUsageByScope:
    responses: dict[tuple[str, str], TokenUsage]
    turns: dict[str, TokenUsage]
    threads: dict[str, TokenUsage]
    sessions: dict[str, SessionTokenUsage]


def _same_counters(records: list[TokenUsage]) -> TokenUsage | None:
    first = records[0]
    if all(
        getattr(record, field.name) == getattr(first, field.name)
        for record in records[1:]
        for field in fields(TokenTotals)
    ):
        return first
    return None


def _latest_snapshot(records: list[TokenUsage]) -> TokenUsage | None:
    if len({record.stream_id for record in records}) > 1:
        streams = defaultdict(list)
        for record in records:
            streams[record.stream_id].append(record)
        latest = [_latest_snapshot(stream) for stream in streams.values()]
        return _same_counters(latest) if None not in latest else None
    if all(record.source_ordinal is not None for record in records):
        order = "source_ordinal"
    elif all(record.observed_at is not None for record in records):
        order = "observed_at"
    else:
        return _same_counters(records)

    by_position = defaultdict(list)
    for record in records:
        by_position[getattr(record, order)].append(record)
    previous_counts = {}
    for position in sorted(by_position):
        selected = _same_counters(by_position[position])
        if selected is None:
            return None
        for field in fields(TokenTotals):
            value = getattr(selected, field.name)
            if value is not None:
                if value < previous_counts.get(field.name, 0):
                    return None
                previous_counts[field.name] = value
    return selected


def summarize_tokens(
    observations: Iterable[TokenUsage], sessions: Iterable[Session], agents: Iterable[Agent]
) -> TokenUsageByScope:
    response_records = defaultdict(list)
    turn_records = defaultdict(list)
    thread_records = defaultdict(list)
    for record in observations:
        if record.scope == "usage" and record.thread_id and record.response_id:
            response_records[record.thread_id, record.response_id].append(record)
        elif record.scope == "turn" and record.turn_id:
            turn_records[record.turn_id].append(record)
        elif record.scope == "thread" and record.thread_id:
            thread_records[record.thread_id].append(record)

    responses = {
        key: selected for key, records in response_records.items()
        if (selected := _same_counters(records)) is not None
    }
    turns = {
        key: selected for key, records in turn_records.items()
        if (selected := _latest_snapshot(records)) is not None
    }
    threads = {
        key: selected for key, records in thread_records.items()
        if (selected := _latest_snapshot(records)) is not None
    }

    threads_by_session = defaultdict(set)
    for agent in agents:
        if agent.session_id and agent.thread_id:
            threads_by_session[agent.session_id].add(agent.thread_id)

    by_session = {}
    for session in sessions:
        known = threads_by_session[session.id].copy()
        if session.root_agent_id:
            known.add(session.root_agent_id)
        snapshots = [threads[thread] for thread in known if thread in threads]
        by_session[session.id] = SessionTokenUsage(
            known_threads=len(known),
            threads_with_snapshot=len(snapshots),
            totals=TokenTotals.sum_known(snapshots, len(known)),
        )
    return TokenUsageByScope(responses, turns, threads, by_session)
