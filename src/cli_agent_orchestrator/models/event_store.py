"""Version-one metadata-only event vocabulary."""

from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field


class EventPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Empty(EventPayload):
    pass


class SessionEnded(EventPayload):
    reason: Optional[str] = None


class TerminalParent(EventPayload):
    """The launch's resolved lineage parent (Data Foundation P0, ``spawn_edges``).

    An optional, additive part of ``terminal.created`` version one. ``version``
    is this object's own schema version, so it can change without a new kind.
    ``source`` is the ``spawn_edges.parent_source`` step that decided it.
    ``terminal_id`` is null for a root and for a ``workflow_run`` parent (then
    ``run_id`` names the run). ``launch_id`` is also null when the parent
    terminal has no open launch. ``run_id`` is the launch's workflow run, if any.
    ``launch_uid`` is the ``launch_uid`` of the launch that ``launch_id`` names.
    It is null when that launch is unknown or has none, and absent from events
    written before the field existed.
    """

    version: Literal[1]
    terminal_id: Optional[str]
    launch_id: Optional[int]
    run_id: Optional[str]
    primitive: str
    source: str
    launch_uid: Optional[str] = None


class TerminalCreated(EventPayload):
    """``launch_uid`` names the launch, because a later one can reuse the terminal id.

    Optional and additive: absent from events written before the field existed.
    """

    provider: Optional[str] = None
    agent_profile: Optional[str] = None
    caller_id: Optional[str]
    parent: Optional[TerminalParent] = None
    launch_uid: Optional[str] = None


class TerminalEnded(EventPayload):
    """``launch_uid`` is that of the deleted terminal row; null when the row had none."""

    reason: Optional[str] = None
    launch_uid: Optional[str] = None


class MessageQueued(EventPayload):
    inbox_id: int
    sender_id: str
    receiver_id: str
    orchestration_type: Optional[str] = None
    size_bytes: int


class MessageOutcome(EventPayload):
    inbox_id: int
    attempts: int
    error_kind: Optional[str] = None
    final: Optional[bool] = None


class MessageRead(EventPayload):
    inbox_id: int


class AssignmentOpened(EventPayload):
    caller_id: str
    worker_id: str
    source: str


class AssignmentClosed(AssignmentOpened):
    state: str


class StoreGap(EventPayload):
    dropped: int


class StorePruned(EventPayload):
    deleted: int
    first_seq: int
    last_seq: int


class NeedsYouOpened(EventPayload):
    """A ``needs_you_record`` row was opened (issue #1768). The table is the state; this is a copy.

    ``kind`` and ``item_id`` are the row's ``kind`` and ``subject_id``; ``raised_at`` is its stored
    raise time, which a ``backfill`` can set earlier than the event's ``ts``. No prompt, answer,
    plan title or workflow name.
    """

    kind: str = Field(max_length=48)
    item_id: str = Field(max_length=128)
    raised_at: str = Field(max_length=64)
    source: Literal["refusal", "backfill"]


class NeedsYouClosed(EventPayload):
    """A ``needs_you_record`` row was closed. ``closed_at`` is the row's stored close time."""

    kind: str = Field(max_length=48)
    item_id: str = Field(max_length=128)
    closed_at: str = Field(max_length=64)
    outcome: str = Field(max_length=48)
    closed_via: str = Field(max_length=48)


class TaskEvent(EventPayload):
    task_id: str = Field(max_length=128)
    kind: str = Field(max_length=48)
    version: int
    state: Optional[str] = Field(default=None, max_length=48)
    status: Optional[str] = Field(default=None, max_length=48)
    result: Optional[str] = Field(default=None, max_length=48)
    worker_launch_id: Optional[int] = None
    facts_summary: Optional[str] = Field(default=None, max_length=512)


CORE_KINDS: dict[str, type[EventPayload]] = {
    "session.created": Empty,
    "session.ended": SessionEnded,
    "terminal.created": TerminalCreated,
    "terminal.ended": TerminalEnded,
    "message.queued": MessageQueued,
    "message.delivered": MessageOutcome,
    "message.failed": MessageOutcome,
    "message.read": MessageRead,
    "assignment.opened": AssignmentOpened,
    "assignment.closed": AssignmentClosed,
    "store.gap": StoreGap,
    "store.pruned": StorePruned,
    "needs_you.opened": NeedsYouOpened,
    "needs_you.closed": NeedsYouClosed,
}

EXTENSION_KINDS: dict[str, type[EventPayload]] = {}
RESERVED_NAMESPACES = frozenset(
    {"audit", "store", "session", "terminal", "message", "assignment", "needs_you"}
)


def register_namespace(namespace: str, payload_model: type[EventPayload]) -> None:
    """Register an in-process extension before writing any of its events."""
    if not namespace.isidentifier() or namespace in RESERVED_NAMESPACES:
        raise ValueError("Invalid or reserved event namespace")
    if not issubclass(payload_model, EventPayload):
        raise ValueError("Extension payload must forbid unknown fields")
    if namespace in EXTENSION_KINDS:
        raise ValueError("Event namespace already registered")
    EXTENSION_KINDS[namespace] = payload_model


def validate_payload(kind: str, payload: dict) -> dict:
    if kind in CORE_KINDS:
        model = CORE_KINDS[kind]
    else:
        namespace, _, suffix = kind.partition(".")
        if not suffix or namespace not in EXTENSION_KINDS:
            raise ValueError("Unknown event kind")
        model = EXTENSION_KINDS[namespace]
    return model.model_validate(payload).model_dump(exclude_unset=True)
