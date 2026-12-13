"""Normalized telemetry models shared by local source adapters."""

from datetime import datetime, timezone
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

NonEmptyString = Annotated[str, StringConstraints(strict=True, min_length=1)]
OpaqueId = NonEmptyString
NonNegativeInt = Annotated[int, Field(strict=True, ge=0)]


def _as_utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc)


UtcDatetime = Annotated[AwareDatetime, AfterValidator(_as_utc)]
TurnStatus = Literal["running", "completed", "failed", "cancelled", "interrupted"]
TokenScope = Literal["usage", "turn", "thread"]


class SourceRef(BaseModel):
    """Local provenance without a raw record, path or message payload."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source: Literal["state_sqlite", "history_sqlite", "session_jsonl"]
    record_type: NonEmptyString
    schema_version: NonEmptyString | None = None
    record_key: OpaqueId | None = None


class TelemetryRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: OpaqueId
    sources: Annotated[tuple[SourceRef, ...], Field(min_length=1)]


class Project(TelemetryRecord):
    name: NonEmptyString | None = None
    roots: tuple[NonEmptyString, ...] | None = None


class Session(TelemetryRecord):
    project_id: OpaqueId | None = None
    inferred_project_id: OpaqueId | None = None
    title: NonEmptyString | None = None
    cwd: NonEmptyString | None = None
    root_agent_id: OpaqueId | None = None
    started_at: UtcDatetime | None = None
    ended_at: UtcDatetime | None = None


class Agent(TelemetryRecord):
    session_id: OpaqueId | None = None
    thread_id: OpaqueId | None = None
    instance_name: NonEmptyString | None = None
    specialization: NonEmptyString | None = None
    lifecycle_status: Literal["created", "closed"] | None = None
    cwd: NonEmptyString | None = None
    model: NonEmptyString | None = None
    reasoning_effort: NonEmptyString | None = None
    reported_tokens_used: NonNegativeInt | None = None


class AgentEdge(TelemetryRecord):
    parent_agent_id: OpaqueId
    child_agent_id: OpaqueId
    relationship_status: Literal["open", "closed"] | None = None

    @model_validator(mode="after")
    def validate_endpoints(self) -> "AgentEdge":
        if self.parent_agent_id == self.child_agent_id:
            raise ValueError("parent_agent_id and child_agent_id must differ")
        return self


class Turn(TelemetryRecord):
    agent_id: OpaqueId
    native_id: OpaqueId | None = None
    status: TurnStatus | None = None
    started_at: UtcDatetime | None = None
    ended_at: UtcDatetime | None = None
    duration_ms: NonNegativeInt | None = None


class ActivityEvent(TelemetryRecord):
    agent_id: OpaqueId | None = None
    turn_id: OpaqueId | None = None
    kind: NonEmptyString
    occurred_at: UtcDatetime | None = None
    native_id: OpaqueId | None = None
    related_agent_ids: tuple[OpaqueId, ...] | None = None
    status: NonEmptyString | None = None
    operation: NonEmptyString | None = None
    model: NonEmptyString | None = None
    reasoning_effort: NonEmptyString | None = None


class CommunicationEvent(TelemetryRecord):
    sender_agent_id: OpaqueId | None = None
    recipient_agent_id: OpaqueId | None = None
    turn_id: OpaqueId | None = None
    kind: NonEmptyString | None = None
    occurred_at: UtcDatetime | None = None
    trigger_turn: bool | None = None


class TokenUsage(TelemetryRecord):
    agent_id: OpaqueId | None = None
    thread_id: OpaqueId | None = None
    turn_id: OpaqueId | None = None
    response_id: OpaqueId | None = None
    source_ordinal: NonNegativeInt | None = None
    stream_id: OpaqueId | None = None
    scope: TokenScope
    observed_at: UtcDatetime | None = None
    input_tokens: NonNegativeInt | None = None
    cached_input_tokens: NonNegativeInt | None = None
    cache_write_input_tokens: NonNegativeInt | None = None
    uncached_input_tokens: NonNegativeInt | None = None
    output_tokens: NonNegativeInt | None = None
    reasoning_output_tokens: NonNegativeInt | None = None
    total_tokens: NonNegativeInt | None = None

    @model_validator(mode="after")
    def validate_token_subsets(self) -> "TokenUsage":
        if self.input_tokens is not None:
            if self.cached_input_tokens is not None and self.cached_input_tokens > self.input_tokens:
                raise ValueError("cached_input_tokens exceeds input_tokens")
            if self.uncached_input_tokens is not None and self.uncached_input_tokens > self.input_tokens:
                raise ValueError("uncached_input_tokens exceeds input_tokens")
            if (
                self.cached_input_tokens is not None
                and self.uncached_input_tokens is not None
                and self.cached_input_tokens + self.uncached_input_tokens != self.input_tokens
            ):
                raise ValueError("cached and uncached input must sum to input_tokens")

        if (
            self.output_tokens is not None
            and self.reasoning_output_tokens is not None
            and self.reasoning_output_tokens > self.output_tokens
        ):
            raise ValueError("reasoning_output_tokens exceeds output_tokens")
        return self
