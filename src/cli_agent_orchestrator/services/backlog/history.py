"""Typed backlog event recording in the mutation's transaction."""

import json
import sqlite3
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import Field

from cli_agent_orchestrator.models.event_store import (
    EXTENSION_KINDS,
    EventPayload,
    register_namespace,
)
from cli_agent_orchestrator.services import event_store

from .models import (
    SYSTEM,
    CloseReason,
    Digest,
    Health,
    Observed,
    OpenedBy,
    Principal,
    Reason,
    Result,
    Rule,
    State,
    StatusReason,
)

Counter = Annotated[int, Field(ge=0)]
UUIDText = Annotated[str, Field(pattern=r"^[0-9a-f-]{36}$")]


class BacklogEvent(EventPayload):
    history_id: UUIDText
    item_version: Counter | None = None
    request_id: Digest | None = None
    request_kind: Annotated[str, Field(max_length=16)] | None = None
    outcome: Annotated[str, Field(pattern=r"^(pending|applied|rejected)$")] | None = None
    reason: Reason | None = None
    check_hash: Digest | None = None
    trust: Annotated[str, Field(pattern=r"^advisory$")] | None = None
    generation: Counter | None = None
    health: Health | None = None
    previous: State | None = None
    state: State | None = None
    rule: Rule | None = None
    episode_id: UUIDText | None = None
    ready_since: Counter | None = None
    result: Result | None = None
    leaf_counts: Annotated[dict[Result, Counter], Field(max_length=3)] | None = None
    done_at: Counter | None = None
    refresh_id: UUIDText | None = None
    server_instance_id: UUIDText | None = None
    duration_ms: Counter | None = None
    counts: Annotated[dict[State, Counter], Field(max_length=7)] | None = None
    attempt_id: Digest | None = None
    close_reason: CloseReason | None = None
    status_reason: StatusReason | None = None
    expires_at: Counter | None = None
    external_ref_digest: Digest | None = None
    conflicting_attempt_id: Digest | None = None
    opened_by: OpenedBy | None = None
    task_id: UUIDText | None = None
    assignment_id: UUIDText | None = None
    worker_launch_id: Annotated[int, Field(ge=1)] | None = None
    conductor_launch_id: Annotated[int, Field(ge=1)] | None = None
    reserved_until: Counter | None = None
    observed: Observed | None = None
    # 2c: how an approval came about. Only inherited approvals carry it, so operator approval
    # payloads stay byte-identical to 2b's.
    via: Literal["item", "group", "inherited"] | None = None


# Python serializes module imports before refresh and request threads can record.
if "backlog" not in EXTENSION_KINDS:
    register_namespace("backlog", BacklogEvent)


FIELDS = {
    "workplace_registered": set(),
    "item_created": {"item_version"},
    "request_recorded": {"request_id", "request_kind", "outcome"},
    "request_applied": {"request_id", "request_kind", "outcome"},
    "request_rejected": {"request_id", "request_kind", "outcome", "reason"},
    "approved": {"request_id", "check_hash", "trust", "via"},
    "accepted": {"request_id", "check_hash", "trust"},
    "source_observed": {"generation", "health"},
    "state_changed": {"previous", "state", "rule", "episode_id", "ready_since"},
    "check_evaluated": {"check_hash", "result", "leaf_counts"},
    "done": {"done_at", "check_hash"},
    "refresh_completed": {"refresh_id", "server_instance_id", "duration_ms", "counts"},
    "attempt_observed": {"attempt_id", "generation", "expires_at", "external_ref_digest"},
    "attempt_stale": {"attempt_id", "status_reason"},
    "attempt_closed": {"attempt_id", "close_reason", "duration_ms"},
    "attempt_reserved": {"attempt_id", "request_id", "reserved_until", "ready_since", "episode_id"},
    "attempt_linked": {"attempt_id", "task_id"},
    "attempt_activated": {
        "attempt_id",
        "task_id",
        "assignment_id",
        "worker_launch_id",
        "opened_by",
    },
    "attempt_unverified": {"attempt_id", "status_reason"},
    "attempt_delivered": {"attempt_id", "task_id", "assignment_id"},
    "attempt_conflict": {"attempt_id", "conflicting_attempt_id", "assignment_id"},
    "conductor_bound": {"request_id", "conductor_launch_id"},
    "conductor_cleared": {"request_id"},
    "conductor_observed": {"conductor_launch_id", "observed"},
}


def record(
    connection: sqlite3.Connection,
    workplace: str,
    now: int,
    suffix: str,
    *,
    mirror: bool,
    item_id: str | None = None,
    actor: Principal = SYSTEM,
    **metadata,
) -> str:
    if suffix not in FIELDS or metadata.keys() - FIELDS[suffix]:
        raise ValueError("invalid backlog event fields")
    event_id = str(uuid4())
    payload = BacklogEvent(history_id=event_id, **metadata).model_dump(exclude_none=True)
    kind = "backlog." + suffix
    connection.execute(
        """INSERT INTO backlog_history
           (event_id,workplace,item_id,kind,actor,actor_trust,created_at,payload)
           VALUES (?,?,?,?,?,?,?,?)""",
        (event_id, workplace, item_id, kind, actor.identity, actor.trust, now, json.dumps(payload)),
    )
    if mirror:
        event_store.append_transactional(
            kind,
            conn=connection,
            payload=payload,
            subject_type="backlog_item" if item_id else "backlog_workplace",
            subject_id=item_id or workplace,
            correlation_id=workplace,
        )
    return event_id
