"""Minimal database client with only terminal metadata."""

import json as _json
import logging
import os
import uuid
from dataclasses import asdict, fields
from datetime import datetime, timedelta, timezone
from itertools import groupby
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Collection,
    Dict,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Sequence,
    Set,
    Tuple,
    TypeVar,
    cast,
)

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    and_,
    create_engine,
    exists,
    func,
    literal_column,
    or_,
    text,
)
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, aliased, declarative_base, sessionmaker
from sqlalchemy.sql.expression import cast as sql_cast
from sqlalchemy.types import TypeDecorator

if TYPE_CHECKING:
    from sqlalchemy import Column as _SAColumn

    from cli_agent_orchestrator.services.usage_reader.base import UsageRow

    _T = TypeVar("_T")

    class Column(_SAColumn[_T]):
        """Type-checking view of ``sqlalchemy.Column`` for the legacy models below.

        SQLAlchemy 2.1 gave ``Column`` a typing-only ``__get__`` that returns
        ``Never`` for class-level access, to stop ``TypedColumns`` classes being
        used as ORM classes. These models declare ``x = Column(...)`` without
        ``Mapped[]``, so under 2.1 every ``Model.x`` became ``Never`` and mypy
        stopped checking the code after it. This restores 2.0's typing, where
        ``Model.x`` is ``Column[T]``. Runtime uses the real ``Column`` (below).
        """

        def __get__(  # type: ignore[override]  # 2.1's overload returns Never
            self, instance: Any, owner: Any
        ) -> "_SAColumn[_T]": ...

else:
    from sqlalchemy import Column

from cli_agent_orchestrator.constants import DATABASE_URL, DB_DIR
from cli_agent_orchestrator.models.delegation import (
    DelegationEdge,
    EdgeReason,
    EdgeSource,
    EdgeState,
)
from cli_agent_orchestrator.models.flow import Flow
from cli_agent_orchestrator.models.inbox import InboxMessage, MessageStatus
from cli_agent_orchestrator.models.kiro_engine import canonical_kiro_engine
from cli_agent_orchestrator.utils.sqlite_connection import (
    RollbackOnFailedCommitConnection,
    closing_transaction,
)

logger = logging.getLogger(__name__)

Base: Any = declarative_base()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(value: Optional[datetime]) -> Optional[datetime]:
    """Normalize a datetime to UTC, treating naive values as UTC."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


class UTCDateTime(TypeDecorator):
    """Store naive UTC in SQLite and return aware UTC datetimes."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: Optional[datetime], dialect: Any) -> Optional[datetime]:
        utc = as_utc(value)
        return None if utc is None else utc.replace(tzinfo=None)

    def process_result_value(self, value: Optional[datetime], dialect: Any) -> Optional[datetime]:
        return as_utc(value)


class SessionIncarnationModel(Base):
    """Current logical lifetime of a reusable session name.

    Keep the pointer after teardown so retries cannot claim historical terminal
    rows. A successful new-session creation replaces it in the same transaction
    as its initial terminal; individual terminal deletion never removes it.
    """

    __tablename__ = "session_incarnations"

    session_name = Column(String, primary_key=True)
    incarnation_id = Column(String, nullable=False)


class EphemeralAgentModel(Base):
    """Server-owned ephemeral registry with guarded lifecycle transitions."""

    __tablename__ = "ephemeral_agents"

    name = Column(String, primary_key=True)
    owner_kind = Column(String, nullable=False)
    owner_id = Column(String, nullable=False)
    session_name = Column(String, nullable=False)
    state = Column(String, nullable=False)
    claim_id = Column(String, nullable=True)
    idempotency_key = Column(String, nullable=True)
    claim_expires_at = Column(UTCDateTime, nullable=True)
    launched_terminal_id = Column(String, nullable=True, index=True)
    bound_at = Column(UTCDateTime, nullable=True)
    model_tier = Column(String, nullable=True)
    effort = Column(String, nullable=True)
    provider = Column(String, nullable=False)
    effective_tools = Column(Text, nullable=False)
    created_at = Column(UTCDateTime, nullable=False)
    expires_at = Column(UTCDateTime, nullable=False)
    gc_reason = Column(String, nullable=True)
    spec_sha256 = Column(String, nullable=False)
    profile_sha256 = Column(String, nullable=False)
    audit_path = Column(String, nullable=False)
    memory_family = Column(String, nullable=True)


def get_ephemeral_agent(name: str) -> Optional[Dict[str, Any]]:
    """Read registry facts without creating, claiming or modifying a row."""
    with SessionLocal() as db:
        row = db.query(EphemeralAgentModel).filter(EphemeralAgentModel.name == name).first()
        if row is None:
            return None
        result = {
            column.name: getattr(row, column.name)
            for column in EphemeralAgentModel.__table__.columns
        }
        result["effective_tools"] = _json.loads(result["effective_tools"])
        return result


def _is_ephemeral_terminal(db: Any, terminal_id: str) -> bool:
    """Check registry membership using the caller's existing session."""
    return (
        db.query(
            db.query(EphemeralAgentModel)
            .filter(EphemeralAgentModel.launched_terminal_id == terminal_id)
            .exists()
        ).scalar()
        is True
    )


def is_ephemeral_terminal(terminal_id: str) -> bool:
    """Registry membership in ANY state, including gc; lookup errors propagate."""
    with SessionLocal() as db:
        return _is_ephemeral_terminal(db, terminal_id)


def _ephemeral_terminal_ids(db: Any, terminal_query: Any) -> set[str]:
    """Batch membership for a terminal selection, without one lookup per row.

    The subquery also avoids SQLite's parameter limit for large terminal lists.
    State is deliberately unrestricted: a gc row still marks a surviving terminal.
    """
    selected_ids = terminal_query.with_entities(TerminalModel.id).order_by(None)
    return {
        row[0]
        for row in db.query(EphemeralAgentModel.launched_terminal_id)
        .filter(EphemeralAgentModel.launched_terminal_id.in_(selected_ids))
        .all()
    }


class TerminalModel(Base):
    """SQLAlchemy model for terminal metadata only."""

    __tablename__ = "terminals"

    id = Column(String, primary_key=True)  # "abc123ef"
    description = Column(Text, nullable=True)
    tmux_session = Column(String, nullable=False)  # "cao-session-name"
    tmux_window = Column(String, nullable=False)  # a window name, or a pane mark
    provider = Column(String, nullable=False)  # "kiro_cli", "claude_code"
    agent_profile = Column(String)  # "developer", "reviewer" (optional)
    model = Column(String, nullable=True)  # resolved per-launch model; NULL = provider default
    model_honored = Column(Boolean, nullable=True)  # NULL = unknown for pre-migration rows
    working_directory = Column(String, nullable=True)  # launch-time cwd (optional)
    allowed_tools = Column(String, nullable=True)  # JSON-encoded list of CAO tool names
    # JSON-encoded delegation ceiling: the most this terminal may grant to the
    # children it creates (utils/delegation.py). Capped by the creator's own
    # ceiling at creation time and read from THIS ROW when it creates children,
    # never re-derived from its profile. NULL = pre-migration row, which is
    # bounded by its own allowed_tools until relaunched.
    delegate_tools = Column(Text, nullable=True)
    shell_command = Column(String, nullable=True)  # shell process name captured before kiro launch
    caller_id = Column(String, nullable=True)  # terminal that created this one (callback target)
    engine = Column(String, nullable=True)  # resolved Kiro engine; NULL for legacy/non-Kiro rows
    # Provider-specific launch variant whose semantics must survive cao-server
    # restarts.  Kept generic so providers other than Kimi can use the same
    # lifecycle seam without overloading Kiro's ``engine`` or user-owned
    # ``metadata``.  Currently Kimi stores ``legacy`` / ``code`` here.
    provider_variant = Column(String, nullable=True)
    # Ordered, general-to-specific array of strings (JSON-encoded), e.g.
    # '["tenant_1", "project_5", "folder_12"]'. CAO only does ordered-prefix
    # matching (list_siblings); consumers own what the levels mean (#432).
    group = Column(Text, nullable=True)
    # Free-form JSON (JSON-encoded dict), consumer-defined, no fixed schema.
    # Python attribute is ``metadata_json`` (not ``metadata``) because
    # SQLAlchemy's declarative Base reserves ``.metadata`` for the schema
    # MetaData object on every mapped class; the DB column itself is still
    # literally named "metadata" per #432's design.
    metadata_json = Column("metadata", Text, nullable=True)
    # Server-owned durable deferred-init failure. Kept separate from consumer
    # metadata so PATCH /metadata cannot erase or forge lifecycle truth.
    deferred_init_failure_json = Column("deferred_init_failure", Text, nullable=True)
    # Server-owned durable outcome of the INITIAL message a deferred-init terminal
    # was created with (PR #566): JSON ``{"state": "pending"|"delivered"|"failed",
    # "kind": ..., "message": ...}``. Written at creation, settled by the deferred
    # task, and swept to ``failed``/``interrupted`` on restart so a client that
    # polls for the outcome is never left waiting on a task that no longer exists.
    initial_delivery_json = Column("initial_delivery", Text, nullable=True)
    memory_briefing_json = Column("memory_briefing", Text, nullable=True)
    # Creation-time lifecycle ownership for deferred initialization.  True
    # means an external observer (rather than CAO itself) owns final failure
    # settlement, so runtime/lifecycle cleanup may dismantle provider resources
    # but must retain this registry row until that observer acknowledges it.
    deferred_init_external_owner = Column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )
    # True once provider/FIFO/worktree runtime state has been fully dismantled
    # for a retained external-owner tombstone.  The row may remain for durable
    # failure observation, but it no longer consumes a live runtime slot.
    deferred_init_runtime_reclaimed = Column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )
    # Durable identity for one logical lifetime of a reusable session name.
    # Retained deferred-init tombstones can outlive the backend session; when a
    # later session reuses the same label this value lets read/lifecycle paths
    # distinguish the old rows from failures that belong to the CURRENT live
    # session. NULL is reserved for rows created before this column existed.
    session_incarnation_id = Column(String, nullable=True)
    # Whether CAO recorded that this Kiro runtime passed its identity check (#1074).
    # False is written with every kiro_cli row and True only once the provider's
    # header check has passed; it never goes back. NULL means a non-Kiro row, or a
    # row that predates the column. A kiro_cli terminal takes typed input only when
    # this is True (terminal_service.terminal_input_refusal).
    identity_verified = Column(Boolean, nullable=True)
    # The launch this row belongs to: ``launch_records.launch_uid``. Written once, with
    # the row. NULL means a row from before the column existed; never filled in later.
    launch_uid = Column(String, nullable=True)
    last_active = Column(UTCDateTime, default=_utcnow)

    # ORDERING CONTRACT: the two session-scoped reads -- ``list_terminals_by_session``
    # and ``list_terminals_in_sessions`` -- order by SQLite's implicit ``rowid``,
    # so index 0 of a session's terminals is its OLDEST SURVIVING row.
    # (``list_siblings_by_group_prefix`` also reads this table by session and is
    # deliberately NOT ordered: its consumer matches on group prefixes and does
    # not take a first element. Order it too if that ever changes.) Several consumers
    # treat that as the session's conductor and one of them kills sessions on it.
    # rowid is not declared above, so the dependency is invisible here. Three
    # things break it SILENTLY:
    #   * an ``INSERT OR REPLACE``/upsert against terminals -- a replace deletes
    #     and re-inserts, so the row gets a NEW rowid and jumps to the end of its
    #     session. Nothing does this today and
    #     ``test_no_upsert_against_the_terminals_table`` fails the build if it
    #     starts; use an UPDATE.
    #   * writing ``rowid`` explicitly (``INSERT (rowid, ...) VALUES (-5, ...)``).
    #   * giving ``id`` INTEGER affinity, which makes rowid an alias for it and
    #     hands the order back to a random uuid.
    # Declaring the table WITHOUT ROWID also breaks it but fails LOUDLY
    # (``no such column: terminals.rowid``), as does reading it through
    # ``aliased()`` or ``union()``.
    #
    # New rows sort after existing ones because SQLite assigns ``max(rowid)+1``
    # among surviving rows -- so deleting rows recycles values but cannot reorder
    # the ones still present. The exception is a table holding a row at
    # 2**63-1, where SQLite picks random unused rowids and within-session order
    # scrambles; unreachable without an explicit rowid write.
    #
    # Deliberately NOT a ``created_at`` column: rowid already records insertion
    # order exactly and correctly for every row in every existing database,
    # whereas a new column has to invent the value for rows that predate it, and
    # there is no honest source for it -- ``last_active`` is written only on
    # input delivery (send_input/send_special_key), so it is LATEST for the
    # busiest terminal, which is usually the conductor, and backfilling from it
    # inverts the very order this contract exists to preserve.
    #
    # Deliberately NOT ``caller_id`` either, and this one was priced rather than
    # dismissed. A conductor created through ``create_session`` records no
    # caller while an MCP-spawned worker records its supervisor, so
    # ``caller_id IS NOT NULL`` looks like root-terminal identity. On its own it
    # is not total -- ``caller_id`` is an optional parameter of the agent-step
    # create path, so a root carrying an explicit caller would be outranked by a
    # later terminal without one. It CAN be made total by also requiring the
    # parent to be in the same session (a correlated ``EXISTS`` on
    # ``tmux_session``, which is immutable after insert, so a root's caller can
    # never be in its own session). Measured, that costs ~+29% on this read
    # (50 sessions over 5k rows: 9.0ms -> 11.6ms) and couples the conductor pick
    # to referential integrity nothing enforces -- there is no FK on
    # ``caller_id`` and ghost terminals are deleted in three places, so a
    # deleted root leaves every worker's caller dangling. Rejected on that cost
    # and coupling, for a hazard the upsert guard above already turns into a red
    # build. ``caller_id`` is still the right thing to read for a specific
    # terminal's spawn parent; it is not worth its price as a sort key.


class MemoryBriefingRecordModel(Base):
    """Content-free assignment audit that survives worker teardown."""

    __tablename__ = "memory_briefing_records"

    terminal_id = Column(String, primary_key=True)
    record_json = Column(Text, nullable=False)
    created_at = Column(UTCDateTime, nullable=False, default=_utcnow)


class MemoryWriteEventModel(Base):
    """Content-free, source-terminal-bound store event or failed receipt marker."""

    __tablename__ = "memory_write_events"

    id = Column(Integer, primary_key=True, autoincrement=True)
    terminal_id = Column(String, nullable=False, index=True)
    key = Column(String, nullable=False)
    scope = Column(String, nullable=False)
    op = Column(String, nullable=False)
    undo = Column(String, nullable=True)
    created_at = Column(UTCDateTime, nullable=False, default=_utcnow)


class MemoryUsageEventModel(Base):
    """One content-free receipt that an agent used memory, or a count of lost receipts.

    Written and pruned only by ``services/memory_usage_receipt.py``, over its own
    short-wait connection; declared here so ``create_all`` makes the table.
    """

    __tablename__ = "memory_usage_events"

    id = Column(Integer, primary_key=True, autoincrement=True)
    kind = Column(String, nullable=False)
    terminal_id = Column(String, nullable=True)
    origin = Column(String, nullable=False)
    channel = Column(String, nullable=True)
    mode = Column(String, nullable=True)
    detail = Column(String, nullable=True)
    query_mark = Column(String, nullable=True)
    result_count = Column(Integer, nullable=False)
    result_bytes = Column(Integer, nullable=True)
    outcome = Column(String, nullable=False)
    created_at = Column(UTCDateTime, nullable=False)

    __table_args__ = (
        Index("ix_memory_usage_events_terminal", "terminal_id", "origin", "kind"),
        Index("ix_memory_usage_events_created_at", "created_at"),
        {"sqlite_autoincrement": True},
    )


class MemoryUsageNoteModel(Base):
    """A note named by one ``memory_usage_events`` row. ``key`` is blank once forgotten."""

    __tablename__ = "memory_usage_notes"

    event_id = Column(Integer, primary_key=True)
    position = Column(Integer, primary_key=True)
    key = Column(String, nullable=False)
    scope = Column(String, nullable=False)
    scope_id = Column(String, nullable=True)
    source_kind = Column(String, nullable=False)
    section = Column(String, nullable=True)

    __table_args__ = (Index("ix_memory_usage_notes_key", "key", "scope"),)


class KeptTerminalModel(Base):
    """A finished child terminal CAO is keeping instead of tearing down (#1225).

    Only written while ``terminal.keep_finished.enabled`` is on, so with the setting
    off this table stays empty and no ``terminals`` row changes. Content-free on
    purpose: ids, the session, two times and a reason label. A separate table rather
    than columns on ``terminals`` so the migration is additive (``create_all`` makes
    it) and the terminal rows themselves stay byte-identical.

    The row is deleted in the same transaction as its terminal row by every
    database teardown function below, so a reused terminal id can never inherit a
    stale keep. ``kept_until`` is the end of the keep window; the reaper moves it
    forward while the child is busy.
    """

    __tablename__ = "kept_terminals"

    terminal_id = Column(String, primary_key=True)
    session_name = Column(String, nullable=False)
    kept_at = Column(UTCDateTime, nullable=False, default=_utcnow)
    kept_until = Column(UTCDateTime, nullable=False)
    reason = Column(String, nullable=False)  # one of KEEP_REASONS
    __table_args__ = (Index("ix_kept_terminals_session_name", "session_name"),)


# What made CAO keep a terminal (#1225 phase 1).
KEEP_REASONS = ("handoff", "delete_terminal")


class KeptMark(NamedTuple):
    """What ``mark_terminal_kept`` did (#1225).

    ``written`` is False when the terminal was already marked, in which case nothing
    was evicted and ``kept_until`` is the existing mark's. ``evicted`` names only the
    marks this call really removed.
    """

    written: bool
    kept_until: datetime
    evicted: Tuple[str, ...]


def _with_kept_until(terminal_query: Any) -> List[Tuple[Any, Optional[datetime]]]:
    """Run a terminal selection with each row's ``kept_until`` (#1225), in the SAME query.

    An outer join on the keep table's primary key adds no rows and keeps the
    selection's own ORDER BY, so the listing readers stay at one terminal SELECT
    (plus the ephemeral membership one) however many terminals they return.
    """
    rows = (
        terminal_query.outerjoin(
            KeptTerminalModel, KeptTerminalModel.terminal_id == TerminalModel.id
        )
        .add_columns(KeptTerminalModel.kept_until)
        .all()
    )
    return [(row[0], as_utc(row[1])) for row in rows]


class InboxModel(Base):
    """SQLAlchemy model for inbox messages."""

    __tablename__ = "inbox"

    id = Column(Integer, primary_key=True, autoincrement=True)
    sender_id = Column(String, nullable=False)
    receiver_id = Column(String, nullable=False)
    message = Column(String, nullable=False)
    status = Column(String, nullable=False)  # MessageStatus enum value
    created_at = Column(UTCDateTime, default=_utcnow)
    delivery_attempts = Column(Integer, nullable=False, default=0, server_default="0")
    last_error = Column(String, nullable=True)
    # 1 for a notice CAO queued itself (auto-forward, worker ended, delivery
    # failed). The failure-notice loop guard reads this, never the text.
    is_system_notice = Column(Integer, nullable=False, default=0, server_default="0")


class DelegationEdgeModel(Base):
    """A caller -> worker delegation that expects a callback (assign-callback-guarantee)."""

    __tablename__ = "delegation_edges"

    id = Column(Integer, primary_key=True, autoincrement=True)
    caller_id = Column(String, nullable=False, index=True)
    worker_id = Column(String, nullable=False, index=True)
    source = Column(String, nullable=False)  # EdgeSource value
    state = Column(String, nullable=False, index=True)  # EdgeState value
    reason = Column(String, nullable=False)  # EdgeReason value
    message_id = Column(Integer, nullable=True)  # inbox id that opened a send_message edge
    created_at = Column(UTCDateTime, default=_utcnow)
    delivered_at = Column(UTCDateTime, nullable=True)
    closed_at = Column(UTCDateTime, nullable=True)
    reply_message_id = Column(Integer, nullable=True)  # reply stored, not yet delivered
    receipt_after_id = Column(Integer, nullable=False, default=0, server_default="0")


class DecisionRecordModel(Base):
    """Content-free decision records retained independently of terminals."""

    __tablename__ = "decision_records"
    id = Column(Integer, primary_key=True, autoincrement=True)
    created_at = Column(DateTime(timezone=True), default=_utcnow, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False)
    contract_version = Column(Integer, default=1, nullable=False)
    point = Column(String, nullable=False)
    state = Column(String, nullable=False)
    decider = Column(String, nullable=True)
    decider_version = Column(String, nullable=True)
    kind = Column(String, nullable=False)
    provider = Column(String, nullable=False)
    agent_profile = Column(String, nullable=True)
    # installed, ephemeral or workflow; NULL on rows written before the column existed.
    target_kind = Column(String, nullable=True)
    fallback_value = Column(String, nullable=True)
    fallback_source = Column(String, nullable=False)
    answer = Column(String, nullable=True)
    probabilities = Column(Text, nullable=True)
    confidence = Column(Float, nullable=True)
    candidate_value = Column(String, nullable=True)
    candidate_model = Column(String, nullable=True)
    applied_value = Column(String, nullable=True)
    outcome = Column(String, nullable=False)
    reason = Column(String, nullable=True)
    launched_model = Column(String, nullable=True)
    model_honored = Column(Boolean, nullable=True)
    latency_ms = Column(Float, nullable=True)
    decision_status = Column(String, default="done", nullable=False)
    launch_status = Column(String, default="pending", nullable=False)
    terminal_id = Column(String, nullable=True)
    message_hash = Column(String, nullable=True)
    hash_key_id = Column(String, nullable=True)
    message_bytes = Column(Integer, nullable=True)
    # provider.route rows only (#1099): the per-launch options as a JSON list, and the
    # enforcement labels of the fallback and the applied provider. NULL on other rows.
    options = Column(Text, nullable=True)
    fallback_enforcement = Column(String, nullable=True)
    applied_enforcement = Column(String, nullable=True)
    # #1199 (provisional): the local match, on the provider.route and model.route rows it
    # touches; NULL on every other row. Closed vocabularies and a keyed hash only: the rule,
    # the needs and the needs covered (JSON lists of feature names), the tie-break step, the
    # size before the match (model.route rows), the pick ("<provider>/<tier>"), and the
    # catalog's version and HMAC (under the message hash's key, hash_key_id).
    match_rule = Column(String, nullable=True)
    match_needs = Column(Text, nullable=True)
    match_covered = Column(Text, nullable=True)
    match_tiebreak = Column(String, nullable=True)
    match_from = Column(String, nullable=True)
    match_pick = Column(String, nullable=True)
    catalog_version = Column(Integer, nullable=True)
    catalog_hash = Column(String, nullable=True)
    __table_args__ = (
        Index("ix_decision_records_created_at", "created_at"),
        Index("ix_decision_records_terminal_id", "terminal_id"),
        Index("ix_decision_records_point_created_at", "point", "created_at"),
        {"sqlite_autoincrement": True},
    )


# target_kind vocabulary (issue #1082), independent of decisions/targets.py's
# TargetKind: that module still has no "workflow" value at #1076 (merged at
# 2192bd43); it labels a workflow step's own decision record with the bare
# string "workflow", outside the enum. This module's "workflow" is wider --
# any terminal launched with CAO_WORKFLOW_RUN_ID, YAML engine steps included,
# not only a live script run's own step -- so the two vocabularies are kept
# separate rather than merged. See _classify_launch_target_kind. The create
# path checks its result against this tuple and fails closed (logs, stores no
# kind) rather than writing an unknown value.
LAUNCH_TARGET_KINDS = ("installed", "ephemeral", "workflow")

# Why a launch ended (issue #1082, provisional vocabulary). Each names the
# cause, not the DB function that ran: ``launch_failed`` (create rollback or a
# failed deferred init), ``deleted`` (an explicit delete, or handoff/workflow
# step teardown), ``pane_closed`` (herdr reported the pane or workspace gone),
# ``stale_cleanup`` (a sweep of rows nobody owns any more) and
# ``session_teardown`` (session delete or flow recycle). Every teardown
# function that finalizes takes one as a required keyword, so a new call site
# has to choose.
# ``kept_expired`` and ``kept_evicted`` (#1225) are a kept child torn down by the
# keep reaper after its idle window, and a kept child torn down to make room under
# ``terminal.keep_finished.max_per_session``.
# ``creator_rollback`` (#1277) is a terminal whose session was killed by the
# rollback of ANOTHER terminal's failed create: the create that made the session
# failed and, seeing no other row in it, killed the session. A row that joined
# it anyway (written without this process's lifecycle lock) died with it.
# ``idle_timeout`` (#89) is a child agent closed by the idle-timeout sweep after
# ``terminal.idle_timeout.idle_minutes`` without work.
LAUNCH_END_REASONS = (
    "launch_failed",
    "deleted",
    "pane_closed",
    "stale_cleanup",
    "session_teardown",
    "kept_expired",
    "kept_evicted",
    "creator_rollback",
    "idle_timeout",
)


class LaunchRecordModel(Base):
    """Content-free per-launch record, kept after teardown (issue #1082).

    One row per launch: never prompts, briefs, messages or output -- only
    labels, timings, ids and outcomes. Terminal ids are 8 hex characters and
    are not checked against past launches, so a later terminal can reuse one;
    ``id`` is therefore a surrogate key and ``terminal_id`` is indexed, not
    unique. ``launch_uid`` is the launch's own random id, which never repeats.

    ``create_terminal`` writes the row in the same transaction as the terminal
    row, before the agent CLI starts, so a launch that fails to start has one
    too. A row is NEVER removed when the terminal row is deleted; teardown
    only stamps ``ended_at``/``end_reason`` via ``finalize_launch_records``, on
    the launch named by the ``launch_uid`` of the removed terminal row.
    """

    __tablename__ = "launch_records"

    id = Column(Integer, primary_key=True, autoincrement=True)
    terminal_id = Column(String, nullable=False)
    session_name = Column(String, nullable=False)
    provider = Column(String, nullable=False)
    target_name = Column(String, nullable=True)  # agent profile or ephemeral name
    # One of LAUNCH_TARGET_KINDS, or NULL if the classifier's result failed
    # that check and the create path recorded no kind instead.
    target_kind = Column(String, nullable=True)
    launched_model = Column(String, nullable=True)
    model_honored = Column(Boolean, nullable=True)
    provider_session_id = Column(String, nullable=True)
    # JSON-encoded tuple of decision_records ids this launch applied (LaunchPlan.record_ids).
    record_ids = Column(Text, nullable=True)
    caller_id = Column(String, nullable=True)
    outcome = Column(String, nullable=True)  # "success" | "failure", via report_outcome
    outcome_recorded_at = Column(UTCDateTime, nullable=True)
    # source_terminal_id of the report that set ``outcome`` (last write wins),
    # so a worker's self-report can be told apart from its creator's verdict.
    outcome_reporter_id = Column(String, nullable=True)
    created_at = Column(UTCDateTime, nullable=False, default=_utcnow)
    ended_at = Column(UTCDateTime, nullable=True)
    end_reason = Column(String, nullable=True)  # one of LAUNCH_END_REASONS
    # A random UUID. NULL means a launch from before the column existed: unknown,
    # never filled in later.
    launch_uid = Column(String, nullable=True)
    # When CAO saw the agent CLI ready for the first time. NULL while the launch is
    # still starting, when it never started, and for a launch without a launch_uid.
    start_confirmed_at = Column(UTCDateTime, nullable=True)
    __table_args__ = (
        Index("ux_launch_records_launch_uid", "launch_uid", unique=True),
        Index("ix_launch_records_terminal_id", "terminal_id"),
        Index("ix_launch_records_created_at", "created_at"),
        Index("ix_launch_records_ended_at", "ended_at"),
        # list_usage_launches looks up the other launches of a session.
        Index("ix_launch_records_provider_session", "provider", "provider_session_id"),
        {"sqlite_autoincrement": True},
    )


class LaunchStatusEventModel(Base):
    """Status transitions for a launch, used to compute busy time (issue #1082).

    Content-free: just the status label and when it was observed. tmux
    terminals get one row per detected change (``StatusMonitor._apply_detection``
    and the two ``get_status`` latch changes, the native-swarm revoke and the
    stale-capture recovery);
    herdr terminals get one row per change in the ``agent_status`` herdr
    reports for a managed pane (``HerdrInboxService``). Rows carry only the
    terminal id; ``compute_busy_seconds`` attributes them to one launch by time.
    """

    __tablename__ = "launch_status_events"

    id = Column(Integer, primary_key=True, autoincrement=True)
    terminal_id = Column(String, nullable=False)
    status = Column(String, nullable=False)
    created_at = Column(UTCDateTime, nullable=False, default=_utcnow)
    __table_args__ = (
        Index("ix_launch_status_events_terminal_created", "terminal_id", "created_at"),
        {"sqlite_autoincrement": True},
    )


#: Data Foundation P0: how a launch came to exist, one per ``spawn_edges`` row.
#: ``remote_*`` are inbound creates on a worker node (cross-node parents are a
#: follow-up). ``unknown`` is the fail-closed value for anything else.
SPAWN_PRIMITIVES = (
    "operator_launch",
    "operator_add",
    "handoff",
    "assign",
    "workflow_step",
    "scheduled_flow",
    "sidecar",
    "remote_handoff",
    "remote_assign",
    "unknown",
)


class SpawnEdgeModel(Base):
    """Data Foundation P0: one lineage edge per launch, keyed on ``launch_records.id``.

    Content-free like ``launch_records``: ids, labels and trace ids only. UNIQUE
    ``launch_id`` makes "one launch, one edge" a database fact. ``parent_*`` are
    NULL for a root, and ``root_reason`` then says why. Never touched by
    teardown; only the retention sweep deletes rows.
    """

    __tablename__ = "spawn_edges"

    id = Column(Integer, primary_key=True, autoincrement=True)
    launch_id = Column(Integer, nullable=False)
    parent_launch_id = Column(Integer, nullable=True)
    terminal_id = Column(String, nullable=False)
    parent_terminal_id = Column(String, nullable=True)
    primitive = Column(String, nullable=False)
    run_id = Column(String, nullable=True)
    parent_source = Column(String, nullable=False)
    root_reason = Column(String, nullable=True)
    session_name = Column(String, nullable=False)
    trace_id = Column(String, nullable=False)
    span_id = Column(String, nullable=False)
    parent_span_id = Column(String, nullable=True)
    created_at = Column(UTCDateTime, nullable=False, default=_utcnow)
    __table_args__ = (
        Index("ux_spawn_edges_launch_id", "launch_id", unique=True),
        Index("ix_spawn_edges_terminal_id", "terminal_id"),
        Index("ix_spawn_edges_parent_terminal_id", "parent_terminal_id"),
        Index("ix_spawn_edges_run_id", "run_id"),
        Index("ix_spawn_edges_created_at", "created_at"),
        {"sqlite_autoincrement": True},
    )


class AgentUsageModel(Base):
    """One row per provider model request, read from a transcript (issue #2119).

    Content-free: counts, model and tool names, and ids. ``source_offset`` is the
    byte offset after the last transcript line counted here, so a re-read adds
    nothing twice. Never touched by teardown; only the retention sweep deletes rows.
    """

    __tablename__ = "agent_usage"

    id = Column(Integer, primary_key=True, autoincrement=True)
    launch_id = Column(Integer, nullable=False)
    terminal_id = Column(String, nullable=False)
    provider = Column(String, nullable=False)
    provider_session_id = Column(String, nullable=True)
    request_key = Column(String, nullable=False)
    model = Column(String, nullable=True)
    input_tokens = Column(Integer, nullable=False)
    output_tokens = Column(Integer, nullable=False)
    # NULL means the provider did not report it, never zero.
    cache_read_input_tokens = Column(Integer, nullable=True)
    cache_creation_input_tokens = Column(Integer, nullable=True)
    reasoning_output_tokens = Column(Integer, nullable=True)
    tool_call_count = Column(Integer, nullable=False)
    tool_names_json = Column(Text, nullable=True)
    # Nothing fills it yet: NULL means unpriced.
    cost_usd = Column(Float, nullable=True)
    source_path = Column(String, nullable=False)
    source_offset = Column(Integer, nullable=False)
    observed_at = Column(UTCDateTime, nullable=False)
    created_at = Column(UTCDateTime, nullable=False, default=_utcnow)
    __table_args__ = (
        Index("ux_agent_usage_launch_request", "launch_id", "request_key", unique=True),
        Index("ix_agent_usage_terminal_id", "terminal_id"),
        {"sqlite_autoincrement": True},
    )


class UsageLaunch(NamedTuple):
    """A launch whose transcript may hold usage, and the times that are its own."""

    launch_id: int
    terminal_id: str
    provider: str
    provider_session_id: str
    since: datetime
    ended_at: Optional[datetime]
    # Start and end of each later launch of the same session.
    later: Tuple[Tuple[datetime, Optional[datetime]], ...]

    def owns(self, at: datetime) -> bool:
        """Whether a line written at ``at`` belongs to this launch."""
        return _within(at, self.since, self.ended_at) and not any(
            _within(at, start, end) for start, end in self.later
        )


def _within(at: datetime, start: datetime, end: Optional[datetime]) -> bool:
    return start <= at and (end is None or at < end)


class SpawnEdgeInput(NamedTuple):
    """The resolved lineage for one launch; ``_add_launch_record`` adds the ids."""

    primitive: str
    parent_source: str
    parent_terminal_id: Optional[str]
    parent_launch_id: Optional[int]
    root_reason: Optional[str]
    run_id: Optional[str]
    trace_id: str
    span_id: str
    parent_span_id: Optional[str]


class LaunchInput(NamedTuple):
    """What ``create_terminal`` records about the launch beyond the terminal row itself."""

    launch_uid: str
    target_kind: Optional[str] = None
    provider_session_id: Optional[str] = None
    record_ids: Tuple[int, ...] = ()
    spawn_edge: Optional[SpawnEdgeInput] = None


class SpawnParentInfo(NamedTuple):
    """What lineage needs to know about a candidate parent terminal."""

    terminal_exists: bool
    launch_id: Optional[int]
    trace_id: Optional[str]
    span_id: Optional[str]


def get_spawn_parent_info(terminal_id: str) -> SpawnParentInfo:
    """Read the parent's terminal row and its CURRENT launch and edge. May raise.

    Current is what :func:`_current_open_launch_ids` says. When that launch has
    ended, ``launch_id``/``trace_id``/``span_id`` stay ``None`` rather than naming
    an older launch of a reused terminal id.
    """
    with SessionLocal() as db:
        terminal_exists = (
            db.query(TerminalModel.id).filter(TerminalModel.id == terminal_id).first() is not None
        )
        launch_id = _current_open_launch_ids(db, [terminal_id]).get(terminal_id)
        edge = (
            db.query(SpawnEdgeModel.trace_id, SpawnEdgeModel.span_id)
            .filter(SpawnEdgeModel.launch_id == launch_id)
            .first()
            if launch_id is not None
            else None
        )
    return SpawnParentInfo(
        terminal_exists=terminal_exists,
        launch_id=launch_id,
        trace_id=edge[0] if edge else None,
        span_id=edge[1] if edge else None,
    )


def get_run_trace_id(run_id: str) -> Optional[str]:
    """The ``trace_id`` of the first edge recorded for workflow run ``run_id``. May raise."""
    with SessionLocal() as db:
        row = (
            db.query(SpawnEdgeModel.trace_id)
            .filter(SpawnEdgeModel.run_id == run_id)
            .order_by(SpawnEdgeModel.id.asc())
            .first()
        )
    return row[0] if row else None


def list_spawn_edges(terminal_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """All edges (or one terminal's), oldest first, as plain dicts."""
    with SessionLocal() as db:
        query = db.query(SpawnEdgeModel)
        if terminal_id is not None:
            query = query.filter(SpawnEdgeModel.terminal_id == terminal_id)
        rows = query.order_by(SpawnEdgeModel.id.asc()).all()
        return [
            {column.name: getattr(row, column.name) for column in SpawnEdgeModel.__table__.columns}
            for row in rows
        ]


def _spawn_edge_dict(row: SpawnEdgeModel) -> Dict[str, Any]:
    return {column.name: getattr(row, column.name) for column in SpawnEdgeModel.__table__.columns}


#: The most values one ``IN (...)`` list of the lineage reads holds. SQLite before
#: 3.32 allows 999 bound variables in one statement, and a pair filter uses two lists.
_IN_CHUNK = 400


def _in_chunks(values: Collection[Any]) -> List[List[Any]]:
    items = sorted(set(values))
    return [items[start : start + _IN_CHUNK] for start in range(0, len(items), _IN_CHUNK)]


def get_spawn_edges_for_launches(launch_ids: Collection[int]) -> Dict[int, Dict[str, Any]]:
    """The edges of these launches, keyed on ``launch_id``. May raise.

    A launch with no edge (pruned, recorded before ``spawn_edges`` existed, or
    whose edge insert failed) is absent from the result.
    """
    result: Dict[int, Dict[str, Any]] = {}
    with SessionLocal() as db:
        for chunk in _in_chunks(launch_ids):
            for row in db.query(SpawnEdgeModel).filter(SpawnEdgeModel.launch_id.in_(chunk)):
                result[int(row.launch_id)] = _spawn_edge_dict(row)
    return result


def list_spawn_edge_children(parents: Collection[Tuple[str, int]]) -> List[Dict[str, Any]]:
    """The edges whose parent is one of these ``(terminal_id, launch_id)`` launches. May raise.

    Matched on the parent's launch, never on its terminal id alone, so a child of
    an older launch under a reused terminal id is not returned. Filtering on
    ``parent_terminal_id`` as well lets SQLite use that column's index. Oldest
    first.
    """
    wanted = set(parents)
    found: Dict[int, Dict[str, Any]] = {}
    with SessionLocal() as db:
        for chunk in _in_chunks(wanted):
            rows = db.query(SpawnEdgeModel).filter(
                SpawnEdgeModel.parent_terminal_id.in_({terminal_id for terminal_id, _ in chunk}),
                SpawnEdgeModel.parent_launch_id.in_({launch_id for _, launch_id in chunk}),
            )
            for row in rows:
                if (row.parent_terminal_id, row.parent_launch_id) in wanted:
                    found[int(row.id)] = _spawn_edge_dict(row)
    return [found[edge_id] for edge_id in sorted(found)]


def get_launch_records_by_ids(launch_ids: Collection[int]) -> Dict[int, Dict[str, Any]]:
    """These launch records, keyed on ``id``. May raise."""
    result: Dict[int, Dict[str, Any]] = {}
    with SessionLocal() as db:
        for chunk in _in_chunks(launch_ids):
            for row in db.query(LaunchRecordModel).filter(LaunchRecordModel.id.in_(chunk)):
                result[int(row.id)] = _launch_record_dict(row)
    return result


def _current_open_launch_ids(db: Session, terminal_ids: Collection[str]) -> Dict[str, int]:
    """Each terminal id's current launch, if that has not ended. May raise.

    The terminal row names its launch by ``launch_uid``. When that launch has ended,
    the terminal id has no current launch, whatever older launches of a reused id say.
    A row without a ``launch_uid``, or no row, leaves the newest open launch of the id.
    ``services/backlog/conductor.py`` has the same rule in plain SQL.
    """
    result: Dict[str, int] = {}
    for chunk in _in_chunks(terminal_ids):
        rows = (
            db.query(LaunchRecordModel.terminal_id, func.max(LaunchRecordModel.id))
            .filter(
                LaunchRecordModel.terminal_id.in_(chunk),
                LaunchRecordModel.ended_at.is_(None),
            )
            .group_by(LaunchRecordModel.terminal_id)
        )
        result.update({str(terminal_id): int(launch_id) for terminal_id, launch_id in rows})
        named = (
            db.query(TerminalModel.id, LaunchRecordModel.id, LaunchRecordModel.ended_at)
            .outerjoin(LaunchRecordModel, LaunchRecordModel.launch_uid == TerminalModel.launch_uid)
            .filter(TerminalModel.id.in_(chunk), TerminalModel.launch_uid.isnot(None))
        )
        for terminal_id, launch_id, ended_at in named:
            if launch_id is not None and ended_at is None:
                result[str(terminal_id)] = int(launch_id)
            else:
                result.pop(str(terminal_id), None)
    return result


def get_newest_open_launch_ids(terminal_ids: Collection[str]) -> Dict[str, int]:
    """Each terminal id's current launch, if that has not ended. May raise.

    A terminal id with no open launch is absent from the result. See
    :func:`_current_open_launch_ids` for what "current" means.
    """
    with SessionLocal() as db:
        return _current_open_launch_ids(db, terminal_ids)


def prune_spawn_edges(cutoff: datetime) -> int:
    """Delete edges created before ``cutoff`` whose launch has ended. May raise.

    An edge whose launch is still open (``launch_records.ended_at IS NULL``) is
    kept whatever its age, so a long-lived supervisor keeps its link. An edge
    whose launch row is missing counts as ended.

    An edge is also kept while another edge names its launch as
    ``parent_launch_id`` (#1667). Then the chain from any kept edge up to its root
    stays whole, and a walk down from an ancestor still reaches a live
    descendant of an ended launch. Edges go leaves first, repeated until no more
    can go, so an ended chain with nothing kept below it goes in one call.
    """
    deleted_total = 0
    with SessionLocal() as db:
        while True:
            open_launch_ids = db.query(LaunchRecordModel.id).filter(
                LaunchRecordModel.ended_at.is_(None)
            )
            parent_launch_ids = db.query(SpawnEdgeModel.parent_launch_id).filter(
                SpawnEdgeModel.parent_launch_id.isnot(None)
            )
            deleted = (
                db.query(SpawnEdgeModel)
                .filter(
                    SpawnEdgeModel.created_at < cutoff,
                    SpawnEdgeModel.launch_id.notin_(open_launch_ids),
                    SpawnEdgeModel.launch_id.notin_(parent_launch_ids),
                )
                .delete(synchronize_session=False)
            )
            if not deleted:
                break
            deleted_total += int(deleted)
        db.commit()
    return deleted_total


def _add_launch_record(
    db: Session, spawn_edge: Optional[SpawnEdgeInput], record_ids: Tuple[int, ...], **values: Any
) -> int:
    """Add one launch row, and its lineage edge, to the caller's transaction. May raise.

    The ``spawn_edges`` row (Data Foundation P0) is written in a SAVEPOINT, keyed
    on the new record's id. A failed edge insert rolls back only the savepoint and
    is logged: the launch record still commits. An edge never exists without its
    launch record.
    """
    record = LaunchRecordModel(
        record_ids=_json.dumps(list(record_ids)) if record_ids else None,
        created_at=_utcnow(),
        **values,
    )
    db.add(record)
    db.flush()
    record_id = cast(int, record.id)
    if spawn_edge is not None:
        try:
            with db.begin_nested():
                db.add(
                    SpawnEdgeModel(
                        launch_id=record_id,
                        terminal_id=record.terminal_id,
                        session_name=record.session_name,
                        created_at=record.created_at,
                        **spawn_edge._asdict(),
                    )
                )
        except Exception as edge_error:
            logger.warning(
                f"Spawn edge insert failed for {values['terminal_id']} "
                f"(launch record {record_id} kept): {edge_error}"
            )
    return record_id


def list_usage_launches(provider: str, ended_since: datetime) -> List[UsageLaunch]:
    """Launches of ``provider`` that are open or ended at/after ``ended_since``. May raise.

    A resumed launch shares its transcript with the launches before it. While two
    of them run, the later one owns the lines, and the earlier one owns them again
    once the later one ends. So no line belongs to two launches.
    """
    with SessionLocal() as db:
        other = aliased(LaunchRecordModel)
        pairs = (
            db.query(LaunchRecordModel, other)
            .outerjoin(
                other,
                and_(
                    other.provider == LaunchRecordModel.provider,
                    other.provider_session_id == LaunchRecordModel.provider_session_id,
                    other.id != LaunchRecordModel.id,
                ),
            )
            .filter(
                LaunchRecordModel.provider == provider,
                LaunchRecordModel.provider_session_id.isnot(None),
                or_(
                    LaunchRecordModel.ended_at.is_(None),
                    LaunchRecordModel.ended_at >= ended_since,
                ),
            )
            .order_by(LaunchRecordModel.id.asc(), other.id.asc())
            .all()
        )
        launches = []
        for record, group in groupby(pairs, key=lambda pair: pair[0]):
            others = [o for _, o in group if o is not None]
            launches.append(
                UsageLaunch(
                    launch_id=record.id,
                    terminal_id=record.terminal_id,
                    provider=record.provider,
                    provider_session_id=record.provider_session_id,
                    since=record.created_at,
                    ended_at=record.ended_at,
                    later=tuple((o.created_at, o.ended_at) for o in others if o.id > record.id),
                )
            )
        return launches


def get_usage_offsets(launch_id: int) -> Dict[str, int]:
    """How far each transcript of a launch has been counted, by path. May raise."""
    with SessionLocal() as db:
        rows = (
            db.query(AgentUsageModel.source_path, func.max(AgentUsageModel.source_offset))
            .filter(AgentUsageModel.launch_id == launch_id)
            .group_by(AgentUsageModel.source_path)
            .all()
        )
        return {path: offset for path, offset in rows}


def record_agent_usage(launch: UsageLaunch, rows: "Sequence[UsageRow]") -> None:
    """Add requests, or the later lines of requests already stored, in one transaction.

    May raise, and then stores nothing. The lines of one response can arrive in
    different reads: each repeats the token counts but brings its own tool calls.
    A line at or before the stored offset was counted already. The same request in
    another file is a copy (a forked subagent starts with its parent's messages):
    the session's main transcript replaces a copy, and any other copy is ignored.
    """
    from cli_agent_orchestrator.services.usage_reader.base import TokenCounts

    token_columns = [field.name for field in fields(TokenCounts)]

    with SessionLocal() as db:
        for row in rows:
            stored = (
                db.query(AgentUsageModel)
                .filter(
                    AgentUsageModel.launch_id == launch.launch_id,
                    AgentUsageModel.request_key == row.request_key,
                )
                .first()
            )
            if stored is not None and stored.source_path != row.source_path:
                session_id = launch.provider_session_id
                if Path(row.source_path).stem == session_id != Path(stored.source_path).stem:
                    db.delete(stored)
                    db.flush()
                    stored = None
            if stored is None:
                db.add(
                    AgentUsageModel(
                        launch_id=launch.launch_id,
                        terminal_id=launch.terminal_id,
                        provider=launch.provider,
                        provider_session_id=launch.provider_session_id,
                        request_key=row.request_key,
                        model=row.model,
                        **asdict(row.tokens),
                        tool_call_count=len(row.tool_names),
                        tool_names_json=_json.dumps(row.tool_names) if row.tool_names else None,
                        source_path=row.source_path,
                        source_offset=row.source_offset,
                        observed_at=row.observed_at,
                    )
                )
            elif stored.source_path == row.source_path and stored.source_offset < row.first_offset:
                names = [*_json.loads(stored.tool_names_json or "[]"), *row.tool_names]
                stored.tool_call_count = len(names)
                stored.tool_names_json = _json.dumps(names) if names else None
                counted = TokenCounts(**{name: getattr(stored, name) for name in token_columns})
                for name, count in asdict(counted.merged(row.tokens)).items():
                    setattr(stored, name, count)
                stored.source_offset = row.source_offset
        db.commit()


def list_agent_usage(launch_id: Optional[int] = None) -> List[Dict[str, Any]]:
    """All usage rows (or one launch's), oldest first, as plain dicts."""
    with SessionLocal() as db:
        query = db.query(AgentUsageModel)
        if launch_id is not None:
            query = query.filter(AgentUsageModel.launch_id == launch_id)
        return [
            {column.name: getattr(row, column.name) for column in AgentUsageModel.__table__.columns}
            for row in query.order_by(AgentUsageModel.id.asc()).all()
        ]


def prune_agent_usage(cutoff: datetime) -> int:
    """Delete the usage of launches that ended before ``cutoff``. May raise.

    All rows of a launch go together, since they also hold how far its transcript
    was read. A row whose launch record is missing counts as ended.
    """
    with SessionLocal() as db:
        kept_launch_ids = db.query(LaunchRecordModel.id).filter(
            or_(LaunchRecordModel.ended_at.is_(None), LaunchRecordModel.ended_at >= cutoff)
        )
        deleted = (
            db.query(AgentUsageModel)
            .filter(AgentUsageModel.launch_id.notin_(kept_launch_ids))
            .delete(synchronize_session=False)
        )
        db.commit()
        return int(deleted or 0)


def create_launch_record(
    terminal_id: str,
    session_name: str,
    provider: str,
    target_name: Optional[str],
    target_kind: Optional[str],
    launched_model: Optional[str],
    model_honored: Optional[bool],
    provider_session_id: Optional[str] = None,
    record_ids: tuple[int, ...] = (),
    caller_id: Optional[str] = None,
    spawn_edge: Optional[SpawnEdgeInput] = None,
    launch_uid: Optional[str] = None,
) -> Optional[int]:
    """Write one content-free launch row on its own, without a terminal row.

    A launch does not come here: ``create_terminal`` writes its row together
    with the terminal row. Returns the new row's id, or None if the write
    failed. Best-effort: never raises.
    """
    try:
        with SessionLocal() as db:
            record_id = _add_launch_record(
                db,
                spawn_edge,
                record_ids,
                terminal_id=terminal_id,
                session_name=session_name,
                provider=provider,
                target_name=target_name,
                target_kind=target_kind,
                launched_model=launched_model,
                model_honored=model_honored,
                provider_session_id=provider_session_id,
                caller_id=caller_id,
                launch_uid=launch_uid,
            )
            db.commit()
        return record_id
    except Exception as e:
        logger.warning(f"Launch record create failed for {terminal_id}: {e}")
        return None


def confirm_launch_started(launch_uid: Optional[str]) -> None:
    """Note that this launch's agent CLI came up. Best-effort: never raises.

    Takes the id the create got, never a terminal id: another launch can hold
    that by now. Without a ``launch_uid`` there is nothing to confirm.
    """
    if launch_uid is None:
        return
    try:
        with SessionLocal() as db:
            db.query(LaunchRecordModel).filter(
                LaunchRecordModel.launch_uid == launch_uid, LaunchRecordModel.ended_at.is_(None)
            ).update({"start_confirmed_at": _utcnow()}, synchronize_session=False)
            db.commit()
    except Exception as e:
        logger.warning(f"Launch start confirmation failed for launch {launch_uid}: {e}")


def finalize_launch_records(
    terminal_ids: List[str],
    end_reason: str,
    launch_uids: Optional[Mapping[str, Optional[str]]] = None,
) -> None:
    """Stamp ``ended_at``/``end_reason`` on launch records for torn-down terminals.

    ``launch_uids`` maps a terminal id to the ``launch_uid`` of the row that was
    removed, or of the create that failed. Exactly that launch is stamped, so a
    late teardown never ends a newer launch that got the same terminal id. An id
    without one belongs to a row from before ``launch_uid`` existed: then the
    newest record that has no ``launch_uid`` either is stamped.
    Best-effort and idempotent: a terminal with no open launch record (never
    recorded, pre-migration, or already finalized, so the first reason wins)
    is silently skipped. Never raises -- a failure here must never fail or
    alter teardown.
    """
    if not terminal_ids:
        return
    try:
        known = {tid: uid for tid, uid in (launch_uids or {}).items() if uid is not None}
        with SessionLocal() as db:
            newest = [
                row[0]
                for row in db.query(func.max(LaunchRecordModel.id))
                .filter(
                    LaunchRecordModel.terminal_id.in_(set(terminal_ids) - set(known)),
                    LaunchRecordModel.launch_uid.is_(None),
                )
                .group_by(LaunchRecordModel.terminal_id)
                .all()
            ]
            db.query(LaunchRecordModel).filter(
                or_(
                    LaunchRecordModel.id.in_(newest),
                    LaunchRecordModel.launch_uid.in_(list(known.values())),
                ),
                LaunchRecordModel.ended_at.is_(None),
            ).update(
                {"ended_at": _utcnow(), "end_reason": end_reason},
                synchronize_session=False,
            )
            db.commit()
    except Exception as e:
        logger.warning(f"Launch record finalize failed for {terminal_ids}: {e}")


def record_launch_status_event(
    terminal_id: str, status: str, observed_at: Optional[datetime] = None
) -> None:
    """Append one status-transition row for busy-time accounting (issue #1082).

    ``observed_at`` lets a caller that writes off its event loop stamp the
    moment it saw the transition rather than the moment the write landed.
    Best-effort: never raises. Called from the live status paths, so a write
    failure here must never affect the status a caller observes.
    """
    try:
        with SessionLocal() as db:
            db.add(
                LaunchStatusEventModel(
                    terminal_id=terminal_id,
                    status=status,
                    created_at=observed_at if observed_at is not None else _utcnow(),
                )
            )
            db.commit()
    except Exception as e:
        logger.debug(f"Launch status event record failed for {terminal_id}: {e}")


def _launch_window_lower(db: Any, terminal_id: str) -> Optional[datetime]:
    """Where the rows of a terminal's CURRENT launch begin, or ``None`` for "from the start".

    Windowed the way :func:`compute_busy_seconds` windows a launch: the newest ``launch_records``
    row for the id opens the window at the PREVIOUS launch's ``ended_at``, or at its own
    ``created_at`` when the previous launch was never finalized. A terminal with no previous launch,
    or none recorded, is unbounded. Status rows carry only the terminal id, so without this a new
    launch that reuses an id could inherit the old terminal's last rows.

    The record is written before the agent CLI starts, so a status seen while it starts is
    inside the launch's own window.
    """
    launches = (
        db.query(LaunchRecordModel)
        .filter(LaunchRecordModel.terminal_id == terminal_id)
        .order_by(LaunchRecordModel.id.desc())
        .limit(2)
        .all()
    )
    if len(launches) == 2:
        opens_at: Optional[datetime] = launches[1].ended_at or launches[0].created_at
        return opens_at
    return None


def get_waiting_since(terminal_ids: List[str], status: str) -> Dict[str, Optional[datetime]]:
    """Roughly when each terminal's current run of ``status`` rows began (issue #1669).

    The answer is the first row of the latest unbroken run of ``status`` rows in
    ``launch_status_events``, taken only when the terminal's NEWEST row is itself ``status``. A newest
    row of another status means the current wait is not recorded yet (the live status can run ahead
    of the writer thread), so that terminal gets ``None``.

    Only rows written since the terminal's CURRENT launch count (:func:`_launch_window_lower`).

    THE TIME IS APPROXIMATE, in both directions, and nothing here can tell:

    * TOO EARLY (so the wait computed from it is too long, and the real wait is at most that):
      ``record_launch_status_event`` swallows a failed write, so if the row written after an answer
      is lost the next question joins the old run; and an answer followed at once by a new question,
      with no other status seen between, writes no separating row.
    * TOO LATE, or ``None`` (so the computed wait is too short, and the real wait is at least that):
      a restart writes the first reading again, so a second ``status`` row keeps the original
      time, but a restart whose first reading is another status (``StatusMonitor`` lets an initial
      ``unknown`` through) breaks the run and the time restarts at the later row.

    Ordered by row id, which is the transition order. On tmux one writer thread appends the rows
    (``status_monitor._status_event_executor``). On Herdr each service awaits every write before the
    next one starts, from one task: ``HerdrInboxService._record_agent_status`` is called only from
    ``_socket_loop`` (its post-subscribe replay, the settled-pane sweep and ``_event_loop``), and
    ``HerdrAppInboxService._on_status`` only from ``_follow``. The write itself runs in a worker
    thread (``asyncio.to_thread``), but it has committed before the awaiting task goes on, so one
    terminal's rows are appended in the order the service handled the events. Nothing else writes a
    Herdr terminal's rows: ``status_monitor`` never sees them. Read only. Raises on a database
    fault: the caller decides what an unreadable store means.
    """
    return get_quiet_since(terminal_ids, (status,))


def get_quiet_since(
    terminal_ids: List[str], quiet_statuses: Collection[str]
) -> Dict[str, Optional[datetime]]:
    """Roughly when each terminal's current run of QUIET status rows began (#89).

    The same reading as :func:`get_waiting_since`, for a SET of statuses: the first row
    after the newest row whose status is not in ``quiet_statuses``, taken only when the
    newest row is itself quiet. A run of ``completed`` then ``idle`` rows is one quiet
    stretch. A terminal whose newest row is not quiet, or that has no row in its
    current launch (:func:`_launch_window_lower`), gets ``None``: nothing says how long
    it has been quiet. The time is approximate for the reasons given there.

    Read only. Raises on a database fault: the caller decides what an unreadable store
    means.
    """
    quiet = list(quiet_statuses)
    since: Dict[str, Optional[datetime]] = {}
    if not terminal_ids or not quiet:
        return {terminal_id: None for terminal_id in terminal_ids}
    with SessionLocal() as db:
        for terminal_id in terminal_ids:
            lower = _launch_window_lower(db, terminal_id)
            in_window = [LaunchStatusEventModel.terminal_id == terminal_id]
            if lower is not None:
                in_window.append(LaunchStatusEventModel.created_at > lower)
            last_other = (
                db.query(func.max(LaunchStatusEventModel.id))
                .filter(*in_window, LaunchStatusEventModel.status.notin_(quiet))
                .scalar()
            )
            first = (
                db.query(LaunchStatusEventModel.created_at)
                .filter(
                    *in_window,
                    LaunchStatusEventModel.status.in_(quiet),
                    LaunchStatusEventModel.id > (last_other or 0),
                )
                .order_by(LaunchStatusEventModel.id.asc())
                .first()
            )
            since[terminal_id] = as_utc(first[0]) if first is not None else None
    return since


def get_latest_status(terminal_ids: List[str]) -> Dict[str, Optional[str]]:
    """The status of each terminal's NEWEST ``launch_status_events`` row in its current launch.

    For the backends where nothing feeds the status monitor's cache (Herdr and Herdr app, the
    event-inbox backends): both services write a row whenever the pane's state changes between
    working, blocked, done and idle, so the newest row is what the pane last reported in one of
    those states. A state they do not map writes no row. ``None`` means no row in the current
    launch. The rows are cut at
    the same place as :func:`get_waiting_since` (:func:`_launch_window_lower`), so a row of an
    earlier launch of the same id never counts. Ordered by row id, the transition order (the basis
    for that on each backend is in :func:`get_waiting_since`).

    A database read and nothing else: no shell-out, no pane read. Read only. Raises on a database
    fault: the caller decides what an unreadable store means.
    """
    latest: Dict[str, Optional[str]] = {}
    if not terminal_ids:
        return latest
    with SessionLocal() as db:
        for terminal_id in terminal_ids:
            lower = _launch_window_lower(db, terminal_id)
            query = db.query(LaunchStatusEventModel.status).filter(
                LaunchStatusEventModel.terminal_id == terminal_id
            )
            if lower is not None:
                query = query.filter(LaunchStatusEventModel.created_at > lower)
            row = query.order_by(LaunchStatusEventModel.id.desc()).first()
            latest[terminal_id] = row[0] if row is not None else None
    return latest


def find_bound_launch_record(
    launch_terminal_id: str, source_terminal_id: str
) -> tuple[Optional[int], bool]:
    """Resolve which launch record a reported outcome may link to (issue #1082).

    The stored record authorises the link, not the live terminal row, because
    the record outlives teardown and outcomes are often reported after it. A
    record is bound to the reporter when it is the launch itself (a
    self-report) or when the reporter is the record's ``caller_id`` (the
    direct creator, the same relation #912 applies to live rows). Grandparents
    and anyone else are not bound.

    A self-report binds only the newest row for the id, and only while that
    row is still open (``ended_at IS NULL``). Under a reused terminal id, an
    older, already-finalized incarnation is a different launch; a self-report
    must not reopen its verdict just because the id matches (#1088 tracks the
    reuse itself). When the newest row is already closed, a self-report is
    not a refusal either -- the reporter IS that terminal id, so it is never
    "unbound" in the sense a grandparent or outsider is. It answers unlinked,
    the same as an id with no record at all. A direct creator's report still
    binds the newest matching row regardless of open/closed, which is the
    post-teardown case the feature exists for.

    Returns ``(record_id, any_records)``: the newest bound record for that
    terminal id, or ``None`` with ``any_records`` saying whether the reporter
    is refused. It is True when records exist for the id and none is bound to
    the reporter, and False when there is nothing to refuse: no record for the
    id, or a self-report whose newest row is already closed (answered
    unlinked, as above). A missing reporter is never bound, so a record with
    no ``caller_id`` (a workflow step's) cannot match an anonymous report.
    Read-only; raises on a genuine DB error so the caller decides.
    """
    with SessionLocal() as db:
        rows = (
            db.query(LaunchRecordModel.id, LaunchRecordModel.caller_id, LaunchRecordModel.ended_at)
            .filter(LaunchRecordModel.terminal_id == launch_terminal_id)
            .order_by(LaunchRecordModel.id.desc())
            .all()
        )
    if source_terminal_id:
        is_self_report = bool(rows) and launch_terminal_id == source_terminal_id
        if is_self_report and rows[0][2] is None:
            return rows[0][0], True
        for record_id, caller_id, _ended_at in rows:
            if caller_id == source_terminal_id:
                return record_id, True
        if is_self_report:
            return None, False
    return None, bool(rows)


def link_launch_outcome(record_id: int, success: bool, reporter_id: str) -> bool:
    """Join a reported outcome to one launch record by its id (issue #1082).

    Last write wins: a later report from either bound reporter replaces the
    outcome and ``outcome_reporter_id``. The caller resolves ``record_id``
    with ``find_bound_launch_record`` first. Best-effort: never raises;
    returns True only when a row was updated.
    """
    try:
        with SessionLocal() as db:
            updated = (
                db.query(LaunchRecordModel)
                .filter(LaunchRecordModel.id == record_id)
                .update(
                    {
                        "outcome": "success" if success else "failure",
                        "outcome_recorded_at": _utcnow(),
                        "outcome_reporter_id": reporter_id,
                    }
                )
            )
            db.commit()
            return updated > 0
    except Exception as e:
        logger.warning(f"Launch outcome link failed for record {record_id}: {e}")
        return False


def _launch_record_dict(row: LaunchRecordModel) -> Dict[str, Any]:
    result = {
        column.name: getattr(row, column.name) for column in LaunchRecordModel.__table__.columns
    }
    if result["record_ids"]:
        result["record_ids"] = _json.loads(result["record_ids"])
    return result


def get_launch_record(terminal_id: str) -> Optional[Dict[str, Any]]:
    """Read the newest launch record for a terminal id. Read-only; raises on a
    genuine DB error."""
    with SessionLocal() as db:
        row = (
            db.query(LaunchRecordModel)
            .filter(LaunchRecordModel.terminal_id == terminal_id)
            .order_by(LaunchRecordModel.id.desc())
            .first()
        )
        return None if row is None else _launch_record_dict(row)


def terminal_has_recorded_cao_call(terminal_id: str, since: datetime) -> bool:
    """Did ``terminal_id`` make a CAO call the server recorded at or after ``since``?

    Read-only evidence that a terminal still counted as initializing is in fact
    up and working (#1277): a launch record naming it as the caller (its
    ``assign``/``handoff`` reached the server and created a worker) or an
    ephemeral profile it owns (its ``create_ephemeral_agent`` call). ``since``
    is when this terminal's init began, so a row left by an earlier terminal that
    reused the 8-hex id never counts. Raises on a genuine DB error; the caller
    treats that as "no evidence".
    """
    with SessionLocal() as db:
        launched = (
            db.query(LaunchRecordModel.id)
            .filter(
                LaunchRecordModel.caller_id == terminal_id,
                LaunchRecordModel.created_at >= since,
            )
            .first()
        )
        if launched is not None:
            return True
        owned = (
            db.query(EphemeralAgentModel.name)
            .filter(
                EphemeralAgentModel.owner_kind == "terminal",
                EphemeralAgentModel.owner_id == terminal_id,
                EphemeralAgentModel.created_at >= since,
            )
            .first()
        )
        return owned is not None


def compute_busy_seconds(record_id: int) -> float:
    """Sum durations spent in a 'processing' status transition (issue #1082).

    Provisional "busy time" definition, stated explicitly because the issue
    leaves it ambiguous: time from each transition INTO ``processing`` to the
    next recorded transition, or -- for the launch's last event -- to its
    ``ended_at`` (or now, if the launch is still live). This is the simplest
    measurable definition, not a settled accounting policy.

    Status events carry only a terminal id, so they are attributed to this
    launch by time: events after the previous same-id launch's ``ended_at``
    and up to this launch's ``ended_at``. Two launches under one id cannot
    overlap (``terminals.id`` is a primary key), so each counts only its own
    window. If a neighbouring launch was never finalized (its best-effort
    finalize failed), this launch's ``created_at`` or the next launch's
    ``created_at`` stands in for the missing boundary.
    """
    with SessionLocal() as db:
        record = db.query(LaunchRecordModel).filter(LaunchRecordModel.id == record_id).first()
        if record is None:
            return 0.0
        same_id = LaunchRecordModel.terminal_id == record.terminal_id
        previous = (
            db.query(LaunchRecordModel)
            .filter(same_id, LaunchRecordModel.id < record.id)
            .order_by(LaunchRecordModel.id.desc())
            .first()
        )
        following = (
            db.query(LaunchRecordModel)
            .filter(same_id, LaunchRecordModel.id > record.id)
            .order_by(LaunchRecordModel.id.asc())
            .first()
        )
        lower = None
        if previous is not None:
            lower = previous.ended_at or record.created_at
        upper = record.ended_at or (following.created_at if following is not None else None)
        query = db.query(LaunchStatusEventModel).filter(
            LaunchStatusEventModel.terminal_id == record.terminal_id
        )
        if lower is not None:
            query = query.filter(LaunchStatusEventModel.created_at > lower)
        if upper is not None:
            query = query.filter(LaunchStatusEventModel.created_at <= upper)
        events = query.order_by(LaunchStatusEventModel.id.asc()).all()
    if not events:
        return 0.0
    closing = as_utc(upper) if upper is not None else _utcnow()
    total = timedelta()
    for i, event in enumerate(events):
        if event.status != "processing":
            continue
        boundary = events[i + 1].created_at if i + 1 < len(events) else closing
        start = as_utc(event.created_at)
        end = as_utc(boundary)
        if start and end and end > start:
            total += end - start
    return total.total_seconds()


class MemoryMetadataModel(Base):
    """SQLAlchemy model for memory metadata (Phase 2 U1).

    SQLite is the source of truth for metadata queries; wiki markdown
    files remain the content store. Each row corresponds to exactly one
    wiki file on disk.
    """

    __tablename__ = "memory_metadata"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    key = Column(String, nullable=False)
    memory_type = Column(String, nullable=False)
    scope = Column(String, nullable=False)
    scope_id = Column(String, nullable=True)
    # A NOT NULL discriminator keeps the widened unique constraint total:
    # SQLite considers NULL values distinct inside UNIQUE indexes.
    source_kind = Column(String, nullable=False, default="native", server_default="native")
    file_path = Column(String, nullable=False)
    tags = Column(String, nullable=False, default="")
    source_provider = Column(String, nullable=True)
    source_terminal_id = Column(String, nullable=True)
    token_estimate = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), default=_utcnow)
    updated_at = Column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)
    # 3-factor scoring. ``access_count`` feeds the usage factor;
    # ``last_accessed_at`` backs a server-side rate-limit on increments. NOT
    # NULL DEFAULT 0 so existing rows read as "never recalled" without a
    # backfill. Migrated onto existing DBs by ``_migrate_add_access_count``.
    access_count = Column(Integer, nullable=False, default=0, server_default="0")
    last_accessed_at = Column(DateTime(timezone=True), nullable=True, default=None)
    # LLM wiki compilation. NULL = never LLM-compiled (pre-existing rows, or
    # every compile attempt fell back to append). Non-NULL = UTC timestamp of
    # the last successful compile.
    last_compiled_at = Column(DateTime(timezone=True), nullable=True, default=None)
    # Comma-separated sanitised keys of cross-referenced articles. NULL =
    # never computed (pre-existing rows or LLM error). ``""`` = computed, no
    # related found (success — distinct from NULL to avoid endless retries).
    # Practical max ≤ 256 bytes (3 keys × 60 chars + 2 commas). The CHECK
    # constraint applies on FRESH databases only — existing DBs rely on the
    # parse-side cap in ``_parse_related_keys``.
    related_keys = Column(Text, nullable=True, default=None)

    __table_args__ = (
        UniqueConstraint("key", "scope", "scope_id", "source_kind", name="uq_memory_key_scope"),
        # SQLite treats NULL scope_id values as distinct in the table-level
        # constraint. Keep PR #674's source_kind-aware identity while enforcing
        # issue #657 uniqueness within each global/federated source tier.
        Index(
            "uq_memory_key_scope_null",
            "key",
            "scope",
            "source_kind",
            unique=True,
            sqlite_where=text("scope_id IS NULL"),
        ),
        CheckConstraint(
            "related_keys IS NULL OR length(related_keys) < 1024",
            name="ck_related_keys_length",
        ),
    )


# Vault-note identity needs a non-null scope id for global mappings: SQLite
# considers NULL values distinct inside UNIQUE indexes. This is table-local;
# memory_metadata keeps its historical nullable global scope_id convention.
VAULT_NOTE_SCOPE_ID_SENTINEL = ""


class VaultNoteModel(Base):
    """Durable projection metadata for a note indexed from an Obsidian vault."""

    __tablename__ = "vault_note"

    note_uid = Column(String, primary_key=True)
    vault_id = Column(String, nullable=False)
    scope = Column(String, nullable=False)
    scope_id = Column(
        String,
        nullable=False,
        default=VAULT_NOTE_SCOPE_ID_SENTINEL,
        server_default=VAULT_NOTE_SCOPE_ID_SENTINEL,
    )
    cao_key = Column(String, nullable=False)
    vault_relpath = Column(String, nullable=False)
    managed = Column(Boolean, nullable=False)
    content_sha256 = Column(String, nullable=True)
    frontmatter_sha256 = Column(String, nullable=True)
    size_bytes = Column(Integer, nullable=True)
    mtime_ns = Column(Integer, nullable=True)
    status = Column(String, nullable=False)
    last_reconciled_at = Column(DateTime(timezone=True), nullable=True)
    key_source = Column(String, nullable=True)
    key_source_reason = Column(String, nullable=True)

    __table_args__ = (
        UniqueConstraint("vault_id", "scope", "scope_id", "cao_key", name="uq_vault_note_key"),
        UniqueConstraint("vault_id", "vault_relpath", name="uq_vault_note_path"),
    )


class VaultExclusionModel(Base):
    """Authoritative user-forget intent for a vault memory identity."""

    __tablename__ = "vault_exclusion"

    vault_id = Column(String, primary_key=True)
    scope = Column(String, primary_key=True)
    scope_id = Column(
        String,
        primary_key=True,
        default=VAULT_NOTE_SCOPE_ID_SENTINEL,
        server_default=VAULT_NOTE_SCOPE_ID_SENTINEL,
    )
    cao_key = Column(String, primary_key=True)
    last_known_relpath = Column(String, nullable=False)
    content_sha256 = Column(String, nullable=True)
    key_source = Column(String, nullable=True)
    key_source_reason = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=_utcnow)


class VaultMigrationReceiptModel(Base):
    """Durable authority binding one native snapshot to its vault migration."""

    __tablename__ = "vault_migration_receipt"

    receipt_id = Column(String, primary_key=True)
    scope = Column(String, nullable=False)
    scope_id = Column(
        String,
        nullable=False,
        default=VAULT_NOTE_SCOPE_ID_SENTINEL,
        server_default=VAULT_NOTE_SCOPE_ID_SENTINEL,
    )
    cao_key = Column(String, nullable=False)
    native_relpath = Column(String, nullable=False)
    native_snapshot_sha256 = Column(String, nullable=False)
    vault_id = Column(String, nullable=False)
    managed_relpath = Column(String, nullable=False)
    vault_note_uid = Column(String, nullable=False)
    published_content_sha256 = Column(String, nullable=False)
    superseded_edges = Column(Text, nullable=False, default="[]", server_default="[]")
    status = Column(String, nullable=False, default="active", server_default="active")
    created_at = Column(DateTime(timezone=True), nullable=False, default=_utcnow)


class VaultFindingModel(Base):
    """Content-free finding emitted while reconciling a vault."""

    __tablename__ = "vault_finding"

    id = Column(String, primary_key=True)
    vault_id = Column(String, nullable=False)
    vault_relpath = Column(String, nullable=False)
    code = Column(String, nullable=False)
    severity = Column(String, nullable=False)
    detail = Column(String, nullable=False)
    reconcile_run_id = Column(String, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, default=_utcnow)


class VaultNoteAliasModel(Base):
    """Former vault paths retained to make note renames observable."""

    __tablename__ = "vault_note_alias"

    vault_id = Column(String, primary_key=True)
    former_relpath = Column(String, primary_key=True)
    cao_key = Column(String, nullable=False)
    scope = Column(String, nullable=True)
    scope_id = Column(String, nullable=True)
    content_sha256 = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=_utcnow)


class VaultRecallCounterModel(Base):
    """Durable, content-free operational counters for vault recall outcomes."""

    __tablename__ = "vault_recall_counter"

    vault_id = Column(String, primary_key=True)
    counter_name = Column(String, primary_key=True)
    value = Column(Integer, nullable=False, default=0, server_default="0")


# Relationship-store sentinel: ``memory_relationships.scope_id`` is NOT NULL and
# stores this value for global/federated scope. SQLite treats ``NULL != NULL``
# in a UNIQUE index, so a nullable scope_id would make the dedup index (and thus
# ``INSERT ... ON CONFLICT``) inert for global scope — silently duplicating
# exactly the edges hardest to notice. Storing a NOT-NULL sentinel keeps the
# dedup tuple total. ``""`` cannot collide with a real sanitized scope_id
# (``MemoryService._sanitize_key``/``_sanitize_scope_id`` never yield empty —
# the latter returns ``"unknown"``). This sentinel is scoped to the
# ``memory_relationships`` table ONLY; ``MemoryMetadataModel.scope_id`` remains
# genuinely nullable (stores real NULL for global), so cross-table endpoint
# checks against it use logical ``None`` + ``.is_(None)`` (see the relationship
# service), never this sentinel.
RELATIONSHIP_SCOPE_ID_SENTINEL = ""


class MemoryRelationshipModel(Base):
    """SQLAlchemy model for a typed, durable memory relationship edge (issue #511).

    The authoritative relationship store that replaces the lossy
    ``memory_metadata.related_keys`` text column. One row per typed edge between
    two memory keys in the same ``(scope, scope_id)``. Written and read ONLY
    through ``MemoryRelationshipService`` — no other component issues SQL against
    this table (FR-2.1 single-boundary invariant).

    ``related_keys`` on ``MemoryMetadataModel`` is retained UNCHANGED as the
    compiler's computation-state marker (NULL = never computed/error, ``""`` =
    computed-empty) and is NOT modified or retired by this table (retirement is a
    separate, later change gated on a loss-free proof).
    """

    __tablename__ = "memory_relationships"

    # Application-generated uuid4 string PK, matching ``MemoryMetadataModel.id``
    # (str(uuid4())). API-stable identifier exposed in mutation responses.
    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    scope = Column(String, nullable=False)
    # NOT NULL: sentinel RELATIONSHIP_SCOPE_ID_SENTINEL ("") for global/federated
    # so the dedup UNIQUE index is total (see the sentinel comment above).
    scope_id = Column(String, nullable=False)
    source_key = Column(String, nullable=False)
    target_key = Column(String, nullable=False)
    # Closed taxonomy: relates_to | contradiction | supersedes | derived_from | part_of.
    type = Column(String, nullable=False)
    # compiler | content_link | wiki_lint | human | legacy_related_keys |
    # external_import(reserved) | vault | dream
    origin = Column(String, nullable=False)
    # active | proposal | rejected | superseded | deleted (auditable soft-delete)
    status = Column(String, nullable=False, default="active")
    # Optional evidence metadata. NULL = no evidence (NEVER fabricated / coerced
    # to 0); a stored value is a validated REAL in [0, 1].
    confidence = Column(Float, nullable=True, default=None)
    # Optional ordering hint (e.g. legacy related_keys position). NULL if none.
    rank = Column(Integer, nullable=True, default=None)
    # Bounded JSON blob. NULL if none; the CHECK caps FRESH DBs, the service
    # caps existing DBs (mirrors the ck_related_keys_length precedent).
    attributes_json = Column(Text, nullable=True, default=None)
    # The source memory's updated_at at write time; basis for staleness
    # detection (an edge is stale when this predates the source's current
    # updated_at). NULL when unknown.
    source_updated_at = Column(DateTime(timezone=True), nullable=True, default=None)
    created_at = Column(DateTime(timezone=True), default=_utcnow)
    updated_at = Column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)

    __table_args__ = (
        # Dedup: differing type or origin coexist as distinct rows (multi-edge +
        # provenance-aware coexistence); a repeat of the same tuple upserts.
        # Every column is non-NULL (scope_id sentinel), so the index and
        # ON CONFLICT fire for ALL scopes including global.
        UniqueConstraint(
            "scope",
            "scope_id",
            "source_key",
            "target_key",
            "type",
            "origin",
            name="uq_memory_rel",
        ),
        # FRESH-DB CHECKs only (SQLite cannot retro-add a CHECK); the service
        # validates confidence range and attributes size on existing DBs.
        CheckConstraint(
            "confidence IS NULL OR (confidence >= 0 AND confidence <= 1)",
            name="ck_memory_rel_confidence_range",
        ),
        CheckConstraint(
            "attributes_json IS NULL OR length(attributes_json) <= 2048",
            name="ck_memory_rel_attributes_size",
        ),
    )


class ProjectAliasModel(Base):
    """SQLAlchemy model for project identity aliases (Phase 2.5 U6).

    Maps historical/alternate project identifiers (cwd hashes, manual labels)
    to a canonical ``project_id`` so memory recall survives directory rename
    and worktree layouts.
    """

    __tablename__ = "project_aliases"

    # ``alias`` is the sole primary key: an alias maps to exactly one canonical
    # project_id, so reverse lookups (get_project_id_by_alias) are stable. A
    # cwd-hash first resolved via an override and later via its git remote
    # upserts the same row rather than creating a second, ambiguous mapping.
    alias = Column(String, primary_key=True)
    project_id = Column(String, nullable=False, index=True)
    kind = Column(String, nullable=False)  # "git_remote" | "cwd_hash" | "manual"
    created_at = Column(DateTime(timezone=True), default=_utcnow)


class WorkflowOutcomeModel(Base):
    """SQLAlchemy model for workflow outcome records (self-learning Phase 1).

    One row per reported outcome of a unit of agent work (a workflow step,
    a package conversion, a review round). Outcomes are the raw signal the
    retrospector agent distills into memory lessons — they carry short
    labels and notes, never transcripts or file contents.
    """

    __tablename__ = "workflow_outcomes"

    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    session_name = Column(String, nullable=False)
    workflow_name = Column(String, nullable=True)  # optional grouping label
    task_label = Column(String, nullable=False)  # e.g. "convert package X"
    agent_profile = Column(String, nullable=True)  # profile that did the work
    source_terminal_id = Column(String, nullable=True)
    success = Column(Boolean, nullable=False)
    score = Column(Integer, nullable=True)  # optional 0-100 metric
    friction_notes = Column(Text, nullable=False, default="")  # short, content-free
    created_at = Column(DateTime(timezone=True), default=_utcnow)


class FlowModel(Base):
    """SQLAlchemy model for flow metadata."""

    __tablename__ = "flows"

    name = Column(String, primary_key=True)
    file_path = Column(String, nullable=False)
    schedule = Column(String, nullable=False)
    agent_profile = Column(String, nullable=False)
    provider = Column(String, nullable=False)
    script = Column(String, nullable=True)
    last_run = Column(DateTime, nullable=True)
    next_run = Column(DateTime, nullable=True)
    enabled = Column(Boolean, default=True)


class HandoffResultModel(Base):
    """Durable record of a handoff step result (issue #447).

    The caller generates a ``job_id`` and passes it to ``POST /terminals/run-step``;
    the server upserts on that key. Client-side generation exists so the MCP client
    holds the key BEFORE the request it might not get an answer to -- NOT for
    deduplication: ``_handoff_impl`` mints a fresh ``uuid4().hex`` per call, so a
    retry carries a different key and runs a second step.

    ``state``:
      - ``"running"`` — step in progress (written by the run-step handler at
        request start, after the generation fence)
      - ``"completed"`` — step finished successfully; ``last_message`` populated.
        Written inside ``run_agent_step``, between result extraction and terminal
        teardown -- the terminal is the only other copy of the result, so the row
        must exist before it is destroyed.
      - ``"error"`` — step failed; ``error_message`` populated. Written by the
        run-step handler's failure arms, which are the only place that can tell
        which exception occurred.

    ``created_at``/``updated_at`` carry ``DateTime(timezone=True)``, which is a
    no-op on SQLite: the offset is dropped on write, so the stored values are
    NAIVE UTC. The retention sweep must therefore compare against a UTC cutoff --
    see ``cleanup_service.cleanup_old_data``.
    """

    __tablename__ = "handoff_results"

    job_id = Column(String, primary_key=True)
    state = Column(String, nullable=False)  # "running" | "completed" | "error"
    terminal_id = Column(String, nullable=True)
    last_message = Column(Text, nullable=True)
    error_message = Column(Text, nullable=True)
    memory_written = Column(Text, nullable=True)
    memory_receipt_error = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), default=_utcnow)
    updated_at = Column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow)


class IdempotencyKeyModel(Base):
    """Maps a caller-supplied idempotency key to the terminal it created.

    Review on PR #634, issue #616: a caller that retries the same logical
    create-terminal request (e.g. ``cao agent handoff`` killed after the
    server committed a terminal but before the HTTP response reached the
    client) supplies the SAME key on retry. ``create_terminal`` looks it up
    BEFORE doing any real work (tmux window, provider process) and returns
    the terminal that key already produced instead of creating a second one.

    Since issue #944 ``key`` stores the caller's key SCOPED by the request
    fingerprint (``terminal_service._scoped_idempotency_key``), not the bare
    key, so a different request reusing a key gets its own row rather than a
    409 that would reveal the key is in use.

    ``key`` is the primary key (not just unique) specifically so a second
    ``INSERT`` for an already-claimed key raises ``IntegrityError`` at
    ``commit()`` time rather than silently overwriting the first mapping --
    the row is written once, by whichever caller's transaction commits
    first (see ``create_terminal``'s own docs for what happens to the loser
    of that rare race).
    """

    __tablename__ = "idempotency_keys"

    key = Column(String, primary_key=True)
    terminal_id = Column(String, nullable=False)
    # sha256 hexdigest of the REQUESTED create fields (review on PR #634).
    # Without it a key means only "some earlier call anywhere on this server
    # used this string", not "this is a retry of THIS request" -- so a second
    # caller reusing a common key (`retry`, `job-1`) was handed the first
    # caller's terminal, and `_handoff_impl` then delivered its prompt into
    # someone else's running worker. `terminal_service._request_fingerprint`
    # owns the computation; see its docstring for why REQUESTED and not
    # resolved values.
    #
    # `nullable=False` with NO default, deliberately: this column and this
    # TABLE ship in the same create-table DDL (neither `idempotency_keys` nor
    # `IdempotencyKeyModel` exists on main or in ANY released tag through
    # v2.5.0), so no pre-existing database can hold a row without one and
    # there is nothing to migrate. A blank fingerprint is therefore not a
    # legacy row to tolerate -- it can only come from a scratch sqlite built
    # from an earlier revision of this branch, whose fix is deleting the file.
    # It is compared like any other value and simply mismatches, loudly.
    request_fingerprint = Column(String, nullable=False)
    created_at = Column(UTCDateTime, default=_utcnow)


def _ensure_db_dir() -> None:
    """Create the DB dir owner-only (0o700).

    The DB stores sensitive data (workflow spec_snapshot carries full prompt
    bodies + inputs_json), so the dir is owner-only — the same posture as
    claude_code prompt files (0o600) and the audit log (0o700/0o600). mkdir's
    mode is ignored when the dir already exists (exist_ok) and is masked by
    umask on creation — the chmod enforces 0o700 in both cases, best-effort.
    """
    DB_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(DB_DIR, 0o700)
    except OSError as e:
        logger.warning(f"Could not restrict DB dir permissions on {DB_DIR}: {e}")


# Module-level singletons
_ensure_db_dir()
engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False, "factory": RollbackOnFailedCommitConnection},
)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def init_db() -> None:
    """Initialize database tables and apply schema migrations."""
    _migrate_project_aliases_schema()
    Base.metadata.create_all(bind=engine)
    _restrict_db_file_permissions()
    _migrate_terminals_schema()
    _migrate_add_access_count()
    _migrate_add_last_compiled_at()
    _migrate_add_related_keys()
    # Must run after additive legacy-column migrations and before the separate
    # index migrator, which recreates the three secondary indexes after a rebuild.
    _migrate_memory_source_kind()
    _migrate_memory_indexes()
    _migrate_workflow_index()
    _migrate_workflow_run()
    _migrate_workflow_run_indexes()
    _migrate_workflow_run_step()
    _migrate_workflow_outcome_indexes()
    _migrate_workflow_run_event()
    _migrate_workflow_run_seq()
    # Appended LAST (issue #511). Disjoint from the workflow_run* tables that
    # #504 also migrates, so registry order is immaterial — never reorder the
    # entries above.
    _migrate_memory_relationships()
    # Appended LAST (issue #583 Bolt 2, ``approval-store``). Disjoint from every table above —
    # its own new table, no shared columns — so registry order is immaterial here too.
    _migrate_workflow_plan_approval()
    # Appended LAST (issue #1669, ``needs-you``). The refused-plan record is the open half of the
    # pair above, so it sits beside it. Its own new table, no shared columns, no backfill.
    _migrate_workflow_plan_request()
    # Issue #641, workflow gates: also its own new table.
    _migrate_workflow_run_gate()
    # Add the nullable columns before the exclusion backfill so a pre-existing
    # excluded note can carry its provenance into the durable tombstone.
    _migrate_vault_key_provenance()
    # Appended LAST (PR #674). Disjoint from every table above except for the
    # one-time backfill read from vault_note.
    _migrate_vault_exclusions()
    # Appended LAST (PR #674 S5). One additive receipt table; no backfill.
    _migrate_vault_migration_receipts()
    # Appended LAST (issue #657). Runs after the source_kind table rebuild so
    # the partial index enforces the full PR #674 memory identity.
    _migrate_memory_scope_null_uniqueness()
    # Appended LAST (issue #447, ``handoff_results``). Its own new table, no shared
    # columns with anything above, so registry order is immaterial here too.
    _migrate_add_handoff_results()
    # Appended LAST (issue #1067). One nullable column on decision_records, which
    # create_all made above; no backfill, so registry order is immaterial here too.
    _migrate_decision_records_target_kind()
    # Appended LAST (issue #1099). Three nullable decision_records columns, no backfill.
    _migrate_decision_records_provider_route()
    # Appended LAST (issue #1199). Eight nullable decision_records columns, no backfill.
    _migrate_decision_records_match()
    # Appended LAST (reply-delivery-failure). Three additive columns on inbox and
    # delegation_edges, no backfill, so registry order is immaterial here too.
    _migrate_delivery_failure_columns()
    _migrate_tasks()
    _migrate_ephemeral_memory_family()
    from cli_agent_orchestrator.services.memory_entities import configuration, ensure_tables

    enabled, _ = configuration()
    if enabled:
        with engine.begin() as connection:
            ensure_tables(connection)
    _migrate_event_store()
    # Appended LAST (Data Foundation P0, PR1). One new table with no shared
    # columns, so registry order is immaterial here too.
    _migrate_add_spawn_edges()
    # Appended LAST (#1329). Nullable handoff receipt and id-fenced delegation receipts.
    _migrate_memory_receipts()
    # Appended LAST (issue #1768, ``needs_you_record``). Runs after both plan tables so the
    # backfill (rerun on every start, idempotent) and approval reconcile can read them.
    _migrate_needs_you_record()
    # Issue #2119. Its own new table, no shared columns, no backfill.
    _migrate_add_agent_usage()
    _migrate_launch_records_session_index()
    # Appended LAST (launch_uid). Nullable columns and one index, no backfill, so registry
    # order is immaterial here too. Unlike the ones above it RAISES when it can't finish:
    # without these columns no launch can be saved, and without the index an id could repeat.
    _migrate_launch_uid()


class LaunchSchemaError(RuntimeError):
    """The database could not get the complete launch ID schema. CAO must not start."""


def _missing_launch_uid_ddl(connection: Any) -> List[str]:
    """The statements that complete the launch ID schema, in order. Empty when complete."""
    run = connection.exec_driver_sql
    ddl = []
    for table, column, kind in (
        ("launch_records", "launch_uid", "TEXT"),
        ("launch_records", "start_confirmed_at", "DATETIME"),
        ("terminals", "launch_uid", "TEXT"),
    ):
        if column not in {row[1] for row in run(f"PRAGMA table_info({table})")}:
            ddl.append(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
    unique = {row[1] for row in run("PRAGMA index_list(launch_records)") if row[2]}
    if "ux_launch_records_launch_uid" not in unique:
        ddl.append(
            "CREATE UNIQUE INDEX ux_launch_records_launch_uid ON launch_records (launch_uid)"
        )
    return ddl


def _migrate_launch_uid() -> None:
    """Complete the launch ID schema, or raise ``LaunchSchemaError`` with nothing changed.

    The schema is read and changed in ONE write transaction, so of two processes
    that start together the second waits and then finds it complete. A complete
    schema takes no write lock. Old rows keep NULL: CAO does not know an id for
    them and invents none. An older CAO ignores the columns; a launch it writes
    has NULL there too.
    """
    try:
        # Through the ORM's own engine: these are the tables it is about to use.
        with engine.connect() as connection:
            if not _missing_launch_uid_ddl(connection):
                return
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            for statement in _missing_launch_uid_ddl(connection):
                connection.exec_driver_sql(statement)
            connection.commit()
    except SQLAlchemyError as exc:
        cause = getattr(exc, "orig", None) or exc
        raise LaunchSchemaError(
            f"CAO could not update its database {engine.url.database} for launch IDs: {cause}. "
            "This update was undone as a whole. Stop other CAO processes, check that the file "
            "can be written and the disk has free space, then start CAO again. If it says that "
            "a name already exists, rename or remove that object in the database first."
        ) from exc


def _migrate_memory_receipts() -> None:
    """Add the optional frozen receipt and delegation id fence to older rows."""
    import sqlite3

    from cli_agent_orchestrator.constants import DATABASE_FILE

    try:
        with closing_transaction(sqlite3.connect(str(DATABASE_FILE))) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS memory_write_events ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, terminal_id TEXT NOT NULL, "
                "key TEXT NOT NULL, scope TEXT NOT NULL, op TEXT NOT NULL, "
                "undo TEXT, created_at DATETIME NOT NULL)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS ix_memory_write_events_terminal_id "
                "ON memory_write_events (terminal_id)"
            )
            for table, column, definition in (
                ("handoff_results", "memory_written", "TEXT"),
                ("handoff_results", "memory_receipt_error", "TEXT"),
                ("delegation_edges", "receipt_after_id", "INTEGER NOT NULL DEFAULT 0"),
            ):
                columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
                if columns and column not in columns:
                    try:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
                    except sqlite3.OperationalError as exc:
                        if "duplicate column" not in str(exc).lower():
                            raise
    except sqlite3.OperationalError as exc:
        logger.error(
            "Memory receipt migration failed (%s); delegation edge reads and receipt snapshots may fail",
            type(exc).__name__,
        )


def _migrate_tasks() -> None:
    """Add task records and their transactionally coupled local history."""
    from cli_agent_orchestrator.constants import DATABASE_FILE

    with closing_transaction(__import__("sqlite3").connect(str(DATABASE_FILE))) as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY, title TEXT NOT NULL, expected_output TEXT NOT NULL,
                working_directory TEXT NOT NULL, owner TEXT NOT NULL, assignee TEXT,
                state TEXT NOT NULL, worker_status TEXT, depends_on TEXT NOT NULL,
                done_check TEXT, check_hash TEXT, approved_by TEXT, check_result TEXT,
                check_event_id TEXT, evidence TEXT NOT NULL, correlation TEXT NOT NULL,
                version INTEGER NOT NULL DEFAULT 1, tenant_id TEXT, owner_id TEXT,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS task_events (
                id TEXT PRIMARY KEY, task_id TEXT NOT NULL, kind TEXT NOT NULL,
                actor TEXT NOT NULL, created_at TEXT NOT NULL, payload TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_task_events_task ON task_events(task_id, created_at);
            CREATE TABLE IF NOT EXISTS task_assignment_acceptances (
                task_id TEXT NOT NULL, assignment_id TEXT NOT NULL, report_id TEXT NOT NULL,
                who TEXT NOT NULL, channel TEXT NOT NULL, trust TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (task_id, assignment_id, report_id, who)
            );
            CREATE TABLE IF NOT EXISTS task_baselines (
                task_id TEXT PRIMARY KEY, assignment_id TEXT NOT NULL, check_hash TEXT NOT NULL,
                facts TEXT NOT NULL, created_at TEXT NOT NULL
            );
            """)


def _migrate_ephemeral_memory_family() -> None:
    """Add a nullable family to existing registry rows without guessing old identities."""
    import sqlite3

    from cli_agent_orchestrator.constants import DATABASE_FILE

    try:
        with closing_transaction(sqlite3.connect(str(DATABASE_FILE))) as conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(ephemeral_agents)")}
            if columns and "memory_family" not in columns:
                conn.execute("ALTER TABLE ephemeral_agents ADD COLUMN memory_family VARCHAR")
                logger.info("Migration: added memory_family column to ephemeral_agents")
    except Exception as exc:
        logger.warning("Migration check for ephemeral memory family failed: %s", exc)


def _migrate_event_store() -> None:
    """Add the independent global journal after the legacy migration chain."""
    from cli_agent_orchestrator.services.event_store import migrate

    migrate()


def _event(kind: str, *, payload: Dict[str, Any], subject_type: str, subject_id: str) -> None:
    from cli_agent_orchestrator.services.event_store import emit

    emit(kind, payload=payload, subject_type=subject_type, subject_id=subject_id)


def _queued_event(
    inbox_id: int,
    sender_id: str,
    receiver_id: str,
    message: str,
    orchestration_type: Optional[str] = None,
) -> None:
    _event(
        "message.queued",
        subject_type="message",
        subject_id=str(inbox_id),
        payload={
            "inbox_id": inbox_id,
            "sender_id": sender_id,
            "receiver_id": receiver_id,
            "size_bytes": len(message.encode("utf-8")),
            "orchestration_type": orchestration_type,
        },
    )


def _closed_event(edge_id: int, state: EdgeState) -> None:
    try:
        with SessionLocal() as db:
            row = db.query(DelegationEdgeModel).filter(DelegationEdgeModel.id == edge_id).first()
            if row is not None:
                _event(
                    "assignment.closed",
                    subject_type="assignment",
                    subject_id=str(edge_id),
                    payload={
                        "caller_id": row.caller_id,
                        "worker_id": row.worker_id,
                        "source": row.source,
                        "state": state.value,
                    },
                )
    except Exception:
        from cli_agent_orchestrator.services.event_store import count_gap

        count_gap()
        logger.warning("Could not describe closed assignment %s", edge_id, exc_info=True)


def _migrate_add_spawn_edges() -> None:
    """Create ``spawn_edges`` and its indexes on existing databases (Data Foundation P0).

    Fresh databases get it from ``create_all``. Idempotent and never raises, in
    the shape of ``_migrate_add_handoff_results``.
    """
    import sqlite3

    from cli_agent_orchestrator.constants import DATABASE_FILE

    try:
        with closing_transaction(sqlite3.connect(str(DATABASE_FILE))) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS spawn_edges (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    launch_id INTEGER NOT NULL,
                    parent_launch_id INTEGER,
                    terminal_id VARCHAR NOT NULL,
                    parent_terminal_id VARCHAR,
                    primitive VARCHAR NOT NULL,
                    run_id VARCHAR,
                    parent_source VARCHAR NOT NULL,
                    root_reason VARCHAR,
                    session_name VARCHAR NOT NULL,
                    trace_id VARCHAR NOT NULL,
                    span_id VARCHAR NOT NULL,
                    parent_span_id VARCHAR,
                    created_at DATETIME NOT NULL
                )
                """)
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS ux_spawn_edges_launch_id ON spawn_edges (launch_id)"
            )
            for name, column in (
                ("ix_spawn_edges_terminal_id", "terminal_id"),
                ("ix_spawn_edges_parent_terminal_id", "parent_terminal_id"),
                ("ix_spawn_edges_run_id", "run_id"),
                ("ix_spawn_edges_created_at", "created_at"),
            ):
                conn.execute(f"CREATE INDEX IF NOT EXISTS {name} ON spawn_edges ({column})")
            conn.commit()
    except Exception as e:
        logger.warning(f"Migration check for spawn_edges failed: {e}")


def _migrate_add_agent_usage() -> None:
    """Create ``agent_usage`` and its indexes on existing databases.

    Fresh databases get it from ``create_all``. Idempotent and never raises, in
    the shape of ``_migrate_add_spawn_edges``.
    """
    import sqlite3

    from cli_agent_orchestrator.constants import DATABASE_FILE

    try:
        with closing_transaction(sqlite3.connect(str(DATABASE_FILE))) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS agent_usage (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    launch_id INTEGER NOT NULL,
                    terminal_id VARCHAR NOT NULL,
                    provider VARCHAR NOT NULL,
                    provider_session_id VARCHAR,
                    request_key VARCHAR NOT NULL,
                    model VARCHAR,
                    input_tokens INTEGER NOT NULL,
                    output_tokens INTEGER NOT NULL,
                    cache_read_input_tokens INTEGER,
                    cache_creation_input_tokens INTEGER,
                    reasoning_output_tokens INTEGER,
                    tool_call_count INTEGER NOT NULL,
                    tool_names_json TEXT,
                    cost_usd FLOAT,
                    source_path VARCHAR NOT NULL,
                    source_offset INTEGER NOT NULL,
                    observed_at DATETIME NOT NULL,
                    created_at DATETIME NOT NULL
                )
                """)
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS ux_agent_usage_launch_request "
                "ON agent_usage (launch_id, request_key)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS ix_agent_usage_terminal_id ON agent_usage (terminal_id)"
            )
            conn.commit()
    except Exception as e:
        logger.warning(f"Migration check for agent_usage failed: {e}")


def _migrate_launch_records_session_index() -> None:
    """Index launches by provider session on existing databases.

    Fresh databases get it from ``create_all``. Idempotent and never raises.
    """
    import sqlite3

    from cli_agent_orchestrator.constants import DATABASE_FILE

    try:
        with closing_transaction(sqlite3.connect(str(DATABASE_FILE))) as conn:
            conn.execute(
                "CREATE INDEX IF NOT EXISTS ix_launch_records_provider_session "
                "ON launch_records (provider, provider_session_id)"
            )
            conn.commit()
    except Exception as e:
        logger.warning(f"Migration check for the launch_records session index failed: {e}")


def _restrict_db_file_permissions() -> None:
    """Chmod the SQLite file (+ -wal/-shm siblings if present) to 0o600.

    The DB persists sensitive data (workflow spec_snapshot prompt bodies,
    inputs_json), matching the owner-only posture of prompt files and the audit
    log. Called after ``create_all`` so the file exists. Best-effort: a chmod
    failure (exotic filesystems) degrades permissions only, never blocks startup.
    """
    from cli_agent_orchestrator.constants import DATABASE_FILE

    for path in (
        DATABASE_FILE,
        DATABASE_FILE.with_name(DATABASE_FILE.name + "-wal"),
        DATABASE_FILE.with_name(DATABASE_FILE.name + "-shm"),
    ):
        if not path.exists():
            continue
        try:
            os.chmod(path, 0o600)
        except OSError as e:
            logger.warning(f"Could not restrict DB file permissions on {path}: {e}")


def _migrate_add_handoff_results() -> None:
    """Create the handoff_results table on existing databases (issue #447).

    ``Base.metadata.create_all`` already handles fresh databases; this
    idempotent migration handles existing ones where the table does not
    exist yet.  SQLite supports ``CREATE TABLE IF NOT EXISTS``, so we
    delegate to raw SQL rather than a full schema rebuild.

    The bare ``DATETIME`` columns here and the ORM model's
    ``DateTime(timezone=True)`` are not a divergence in what gets STORED:
    ``timezone=True`` is a no-op on SQLite, which keeps no offset either way, so
    both paths hold naive UTC wall-clock (the writer's default is ``_utcnow``).
    Registered LAST in ``init_db`` and order-independent: it touches its own new
    table and no column of any other, so it neither depends on nor perturbs the
    migrators above it.
    """
    import sqlite3

    from cli_agent_orchestrator.constants import DATABASE_FILE

    try:
        with closing_transaction(sqlite3.connect(str(DATABASE_FILE))) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS handoff_results (
                    job_id TEXT PRIMARY KEY,
                    state TEXT NOT NULL,
                    terminal_id TEXT,
                    last_message TEXT,
                    error_message TEXT,
                    created_at DATETIME,
                    updated_at DATETIME
                )
                """)
            conn.commit()
    except Exception as e:
        logger.warning(f"Migration check for handoff_results failed: {e}")


def _migrate_decision_records_target_kind() -> None:
    """Add the nullable target_kind column to decision_records if missing (issue #1067).

    Idempotent: PRAGMA table_info gate, ALTER TABLE ADD COLUMN only when missing. Fresh
    DBs already have the column from ``Base.metadata.create_all``. Existing rows keep
    NULL: their target kind was never recorded, and deriving it now from a profile name
    could mislabel them, so they are not backfilled.
    """
    import sqlite3

    from cli_agent_orchestrator.constants import DATABASE_FILE

    try:
        with closing_transaction(sqlite3.connect(str(DATABASE_FILE))) as conn:
            cursor = conn.execute("PRAGMA table_info(decision_records)")
            columns = {row[1] for row in cursor.fetchall()}
            if columns and "target_kind" not in columns:
                conn.execute("ALTER TABLE decision_records ADD COLUMN target_kind TEXT")
                logger.info("Migration: added target_kind column to decision_records")
    except Exception as e:
        # Records cannot be written without the column, so this is louder than debug.
        logger.warning(f"Migration check for decision_records target_kind failed: {e}")


_DELIVERY_FAILURE_COLUMNS = {
    "delegation_edges": {
        "reply_message_id": "ALTER TABLE delegation_edges ADD COLUMN reply_message_id INTEGER",
    },
    "inbox": {
        "delivery_attempts": (
            "ALTER TABLE inbox ADD COLUMN delivery_attempts INTEGER NOT NULL DEFAULT 0"
        ),
        "last_error": "ALTER TABLE inbox ADD COLUMN last_error TEXT",
        "is_system_notice": (
            "ALTER TABLE inbox ADD COLUMN is_system_notice INTEGER NOT NULL DEFAULT 0"
        ),
    },
}


def _migrate_delivery_failure_columns() -> None:
    """Add the reply-delivery-failure columns to existing tables (idempotent).

    PRAGMA table_info gate per table, ALTER TABLE ADD COLUMN only for a missing
    column. A table that does not exist yet is skipped: create_all makes it with
    the columns. Existing rows read as "no reply in flight", "no failures" and
    "not a CAO notice".
    """
    import sqlite3

    from cli_agent_orchestrator.constants import DATABASE_FILE

    try:
        with closing_transaction(sqlite3.connect(str(DATABASE_FILE))) as conn:
            for table, statements in _DELIVERY_FAILURE_COLUMNS.items():
                columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
                if not columns:
                    continue
                for column, ddl in statements.items():
                    if column not in columns:
                        conn.execute(ddl)
                        logger.info(f"Migration: added {column} column to {table}")
    except Exception as e:
        # The ORM selects these columns on every inbox read, so without them the
        # whole inbox fails, not only the failure bookkeeping. Not fatal, like
        # the other migrations: the server still starts, and a restart retries.
        logger.error(
            f"Migration check for delivery failure columns failed: {e}. The inbox will not "
            "work until the migration succeeds and the server is restarted."
        )


_PROVIDER_ROUTE_COLUMNS = {
    "options": "ALTER TABLE decision_records ADD COLUMN options TEXT",
    "fallback_enforcement": "ALTER TABLE decision_records ADD COLUMN fallback_enforcement TEXT",
    "applied_enforcement": "ALTER TABLE decision_records ADD COLUMN applied_enforcement TEXT",
}


def _migrate_decision_records_provider_route() -> None:
    """Add provider.route's three nullable decision_records columns if missing (issue #1099).

    Idempotent, like ``_migrate_decision_records_target_kind``: PRAGMA table_info gate, one
    ALTER TABLE ADD COLUMN per missing column. Fresh DBs already have them from
    ``Base.metadata.create_all``. Existing rows keep NULL: they are not provider.route rows.
    """
    import sqlite3

    from cli_agent_orchestrator.constants import DATABASE_FILE

    try:
        with closing_transaction(sqlite3.connect(str(DATABASE_FILE))) as conn:
            cursor = conn.execute("PRAGMA table_info(decision_records)")
            columns = {row[1] for row in cursor.fetchall()}
            if not columns:
                return
            for column, statement in _PROVIDER_ROUTE_COLUMNS.items():
                if column not in columns:
                    conn.execute(statement)
                    logger.info(f"Migration: added {column} column to decision_records")
    except Exception as e:
        # Records cannot be written without the columns, so this is louder than debug.
        logger.warning(f"Migration check for decision_records provider.route columns failed: {e}")


_MATCH_COLUMNS = {
    "match_rule": "ALTER TABLE decision_records ADD COLUMN match_rule TEXT",
    "match_needs": "ALTER TABLE decision_records ADD COLUMN match_needs TEXT",
    "match_covered": "ALTER TABLE decision_records ADD COLUMN match_covered TEXT",
    "match_tiebreak": "ALTER TABLE decision_records ADD COLUMN match_tiebreak TEXT",
    "match_from": "ALTER TABLE decision_records ADD COLUMN match_from TEXT",
    "match_pick": "ALTER TABLE decision_records ADD COLUMN match_pick TEXT",
    "catalog_version": "ALTER TABLE decision_records ADD COLUMN catalog_version INTEGER",
    "catalog_hash": "ALTER TABLE decision_records ADD COLUMN catalog_hash TEXT",
}


def _migrate_decision_records_match() -> None:
    """Add the local match's eight nullable decision_records columns if missing (issue #1199).

    Idempotent, like ``_migrate_decision_records_provider_route``: PRAGMA table_info gate, one
    ALTER TABLE ADD COLUMN per missing column, nothing without the table. Fresh DBs already
    have them from ``Base.metadata.create_all``. Existing rows keep NULL: no match touched
    them. There is no down migration, as for every decision_records column: older code
    selects only its own columns.
    """
    import sqlite3

    from cli_agent_orchestrator.constants import DATABASE_FILE

    try:
        with closing_transaction(sqlite3.connect(str(DATABASE_FILE))) as conn:
            cursor = conn.execute("PRAGMA table_info(decision_records)")
            columns = {row[1] for row in cursor.fetchall()}
            if not columns:
                return
            for column, statement in _MATCH_COLUMNS.items():
                if column not in columns:
                    conn.execute(statement)
                    logger.info(f"Migration: added {column} column to decision_records")
    except Exception as e:
        # Records cannot be written without the columns, so this is louder than debug.
        logger.warning(f"Migration check for decision_records match columns failed: {e}")


def _migrate_project_aliases_schema() -> None:
    """Rebuild project_aliases if it predates the alias-only primary key.

    The table originally used a composite PK ``(project_id, alias)``, which
    allowed one alias to map to several project_ids and made reverse lookups
    nondeterministic. The new schema keys on ``alias`` alone. SQLite cannot
    alter a primary key in place, so drop and recreate. The table is an
    opportunistic identity cache rebuilt by ``resolve_project_id`` on demand,
    so dropping rows is safe. Runs before ``create_all`` so the fresh schema
    is created with the new PK.
    """
    import sqlite3

    from cli_agent_orchestrator.constants import DATABASE_FILE

    try:
        with closing_transaction(sqlite3.connect(str(DATABASE_FILE))) as conn:
            row = conn.execute(
                "SELECT name FROM sqlite_master " "WHERE type='table' AND name='project_aliases'"
            ).fetchone()
            if row is None:
                return  # table doesn't exist yet — create_all builds it fresh
            cols = conn.execute("PRAGMA table_info(project_aliases)").fetchall()
            # PRAGMA returns rows: (cid, name, type, notnull, dflt_value, pk).
            # In the legacy schema both project_id and alias have pk>0; in the
            # new schema only alias does.
            pk_cols = {c[1] for c in cols if c[5]}
            if pk_cols != {"alias"}:
                conn.execute("DROP TABLE project_aliases")
                conn.commit()
                logger.info("Migration: rebuilt project_aliases with alias-only primary key")
    except Exception as e:
        logger.debug(f"project_aliases migration skipped: {e}")


def _migrate_memory_indexes() -> None:
    """Add explicit indexes on memory_metadata for query performance."""
    import sqlite3

    from cli_agent_orchestrator.constants import DATABASE_FILE

    try:
        with closing_transaction(sqlite3.connect(str(DATABASE_FILE))) as conn:
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memory_scope ON memory_metadata (scope, scope_id)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memory_updated ON memory_metadata (updated_at)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memory_type ON memory_metadata (memory_type)"
            )
    except Exception as e:
        logger.debug(f"Memory index migration skipped: {e}")


def _migrate_memory_source_kind() -> None:
    """Widen memory identity with a non-null source discriminator.

    SQLite cannot alter a UNIQUE constraint, so installed databases require a
    transactional table rebuild.  The gate compares UNIQUE-index column lists,
    not index names: SQLite discards names given to table-level constraints.
    """
    import sqlite3

    from cli_agent_orchestrator.constants import DATABASE_FILE

    expected_unique_columns = ("key", "scope", "scope_id", "source_kind")
    try:
        with closing_transaction(sqlite3.connect(str(DATABASE_FILE))) as conn:
            table_exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'memory_metadata'"
            ).fetchone()
            if table_exists is None:
                return
            columns = {row[1] for row in conn.execute("PRAGMA table_info(memory_metadata)")}
            unique_indexes = [
                row[1]
                for row in conn.execute("PRAGMA index_list(memory_metadata)").fetchall()
                if row[3] == "u"
            ]
            if any(
                tuple(
                    column[2]
                    for column in conn.execute(
                        f'PRAGMA index_info("{index_name.replace(chr(34), chr(34) * 2)}")'
                    ).fetchall()
                )
                == expected_unique_columns
                for index_name in unique_indexes
            ):
                if "source_kind" not in columns:
                    raise RuntimeError(
                        "memory_metadata unique index references missing source_kind"
                    )
                return

            conn.execute("BEGIN")
            conn.execute("""
                CREATE TABLE memory_metadata_new (
                    id VARCHAR NOT NULL PRIMARY KEY,
                    key VARCHAR NOT NULL,
                    memory_type VARCHAR NOT NULL,
                    scope VARCHAR NOT NULL,
                    scope_id VARCHAR,
                    source_kind VARCHAR NOT NULL DEFAULT 'native',
                    file_path VARCHAR NOT NULL,
                    tags VARCHAR NOT NULL,
                    source_provider VARCHAR,
                    source_terminal_id VARCHAR,
                    token_estimate INTEGER,
                    created_at DATETIME,
                    updated_at DATETIME,
                    access_count INTEGER NOT NULL DEFAULT 0,
                    last_accessed_at DATETIME,
                    last_compiled_at DATETIME,
                    related_keys TEXT,
                    CONSTRAINT uq_memory_key_scope UNIQUE (key, scope, scope_id, source_kind)
                )
                """)
            conn.execute("""
                INSERT INTO memory_metadata_new (
                    id, key, memory_type, scope, scope_id, source_kind, file_path, tags,
                    source_provider, source_terminal_id, token_estimate, created_at, updated_at,
                    access_count, last_accessed_at, last_compiled_at, related_keys
                )
                SELECT
                    id, key, memory_type, scope, scope_id, 'native', file_path, tags,
                    source_provider, source_terminal_id, token_estimate, created_at, updated_at,
                    access_count, last_accessed_at, last_compiled_at, related_keys
                FROM memory_metadata
                """)
            conn.execute("DROP TABLE memory_metadata")
            conn.execute("ALTER TABLE memory_metadata_new RENAME TO memory_metadata")
            columns = {row[1] for row in conn.execute("PRAGMA table_info(memory_metadata)")}
            if "source_kind" not in columns:
                raise RuntimeError("memory_metadata rebuild did not add source_kind")
            conn.commit()
            logger.info("Migration: widened memory_metadata identity with source_kind")
    except Exception as e:
        logger.error(f"Memory source_kind migration failed: {e}")
        raise


def _migrate_add_access_count() -> None:
    """Add access_count and last_accessed_at columns to memory_metadata if missing.

    Idempotent: PRAGMA table_info gate, ALTER TABLE ADD COLUMN only
    when missing. Fresh DBs already have the columns from
    ``Base.metadata.create_all``. Existing rows get ``0`` / ``NULL`` — the
    correct values for "never recalled".
    """
    import sqlite3

    from cli_agent_orchestrator.constants import DATABASE_FILE

    try:
        with closing_transaction(sqlite3.connect(str(DATABASE_FILE))) as conn:
            cursor = conn.execute("PRAGMA table_info(memory_metadata)")
            columns = {row[1] for row in cursor.fetchall()}
            if "access_count" not in columns:
                conn.execute(
                    "ALTER TABLE memory_metadata ADD COLUMN access_count INTEGER NOT NULL DEFAULT 0"
                )
                logger.info("Migration: added access_count column to memory_metadata")
            if "last_accessed_at" not in columns:
                conn.execute("ALTER TABLE memory_metadata ADD COLUMN last_accessed_at DATETIME")
                logger.info("Migration: added last_accessed_at column to memory_metadata")
    except Exception as e:
        logger.debug(f"Migration check for access_count failed: {e}")


def _migrate_add_last_compiled_at() -> None:
    """Add last_compiled_at column to memory_metadata if missing.

    Idempotent: skipped on fresh DBs (the column ships in the model) and on
    repeated runs. Existing Phase 1/2 rows get NULL — correct, since they were
    never LLM-compiled.
    """
    import sqlite3

    from cli_agent_orchestrator.constants import DATABASE_FILE

    try:
        with closing_transaction(sqlite3.connect(str(DATABASE_FILE))) as conn:
            cursor = conn.execute("PRAGMA table_info(memory_metadata)")
            columns = {row[1] for row in cursor.fetchall()}
            if "last_compiled_at" not in columns:
                conn.execute("ALTER TABLE memory_metadata ADD COLUMN last_compiled_at DATETIME")
                logger.info("Migration: added last_compiled_at column to memory_metadata")
    except Exception as e:
        logger.debug(f"Migration check for last_compiled_at failed: {e}")


def _migrate_add_related_keys() -> None:
    """Add related_keys column to memory_metadata if missing.

    Reuses the idempotent ALTER pattern: PRAGMA table_info gate, ALTER TABLE
    ADD COLUMN only when missing. The CHECK(length < 1024) constraint applies
    to FRESH DBs only — adding a CHECK to an existing SQLite table requires a
    full table rebuild we deliberately avoid. Existing DBs rely on the
    parse-side 1024-byte cap in ``_parse_related_keys``.
    """
    import sqlite3

    from cli_agent_orchestrator.constants import DATABASE_FILE

    try:
        with closing_transaction(sqlite3.connect(str(DATABASE_FILE))) as conn:
            cursor = conn.execute("PRAGMA table_info(memory_metadata)")
            columns = {row[1] for row in cursor.fetchall()}
            if "related_keys" not in columns:
                conn.execute("ALTER TABLE memory_metadata ADD COLUMN related_keys TEXT")
                logger.info("Migration: added related_keys column to memory_metadata")
    except Exception as e:
        logger.debug(f"Migration check for related_keys failed: {e}")


def _migrate_memory_relationships() -> None:
    """Create the ``memory_relationships`` table + indexes and backfill legacy
    links (issue #511). Appended LAST to the ``init_db()`` registry.

    Idempotent, zero-arg, self-connecting — mirrors the existing migrators.
    Failure is logged at debug and never propagated (a missing table is
    recoverable; the service degrades). ``CREATE TABLE IF NOT EXISTS`` covers
    existing DBs where ``Base.metadata.create_all`` (which builds the model with
    its CHECK constraints on fresh DBs) has already run or will run — the same
    fresh-vs-existing split the codebase uses for ``related_keys``.

    Disjoint from the ``workflow_run*`` tables (#504); registry order is
    immaterial.
    """
    import sqlite3

    from cli_agent_orchestrator.constants import DATABASE_FILE

    try:
        with closing_transaction(sqlite3.connect(str(DATABASE_FILE))) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS memory_relationships ("
                "id TEXT PRIMARY KEY, "
                "scope TEXT NOT NULL, "
                "scope_id TEXT NOT NULL, "
                "source_key TEXT NOT NULL, "
                "target_key TEXT NOT NULL, "
                "type TEXT NOT NULL, "
                "origin TEXT NOT NULL, "
                "status TEXT NOT NULL DEFAULT 'active', "
                "confidence REAL, "
                "rank INTEGER, "
                "attributes_json TEXT, "
                "source_updated_at DATETIME, "
                "created_at DATETIME, "
                "updated_at DATETIME"
                ")"
            )
            # Dedup UNIQUE index — total because scope_id is NOT NULL (sentinel),
            # so ON CONFLICT fires for all scopes including global.
            #
            # ACCEPTED REDUNDANCY on a FRESH db (human review, PR #524): there,
            # create_all() has already satisfied the model's UniqueConstraint via
            # an unnamed sqlite_autoindex, so this statement adds a SECOND index
            # over identical columns (the name matches the constraint, but SQLite
            # does not treat a table-level UNIQUE as a named index, so
            # IF NOT EXISTS does not suppress it). Kept deliberately: this
            # migrator must remain zero-arg and idempotent for EXISTING dbs,
            # where CREATE TABLE IF NOT EXISTS is a no-op and this is the ONLY
            # thing that establishes the dedup index that replace_set/create rely
            # on. Making it fresh-db-aware would mean probing pragma index_list
            # and branching — more moving parts in a path whose failure mode is
            # silent duplicate edges. The cost is one extra index on new
            # installs: some write amplification and disk, no correctness or
            # query-plan impact.
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_memory_rel ON memory_relationships "
                "(scope, scope_id, source_key, target_key, type, origin)"
            )
            # Lookup index for the common (scope, scope_id, source_key) read path.
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memory_rel_lookup ON memory_relationships "
                "(scope, scope_id, source_key)"
            )
            conn.commit()
            _backfill_legacy_related_keys(conn)
    except Exception as e:
        logger.debug(f"memory_relationships migration skipped: {e}")


def _migrate_workflow_plan_approval() -> None:
    """Create the durable ``workflow_plan_approval`` table if missing (issue #583 Bolt 2, ``approval-store``).

    FR-8's re-approval mechanism: one row per APPROVED PLAN, keyed by the ``plan_id`` that
    ``plan_identifier.compute`` derives from a run's execution-affecting fields. A changed plan produces a
    different ``plan_id``, finds no row, and is refused until it is approved in its own right.

    ``plan_id`` IS THE PRIMARY KEY, so one-approval-per-plan is enforced by the database rather than by code
    remembering to check. Combined with ``INSERT OR IGNORE`` in ``services/approval_store.py``, that makes an
    approval WRITE-ONCE: a repeated grant cannot overwrite the original ``approved_at`` / ``approved_by``, and
    there is no update path at all. That absence is deliberate and is the unit's central control — an update
    would let an existing approval be pointed at a changed plan, so the row would read as approved while the
    work behind it had never been reviewed.

    KEYED BY PLAN, NOT BY RUN, and deliberately carrying NO foreign key to ``workflow_run``: an approval's
    lifetime is independent of any run, so deleting a run must not be able to revoke one.

    Idempotent, zero-arg, self-connecting; failure logged at debug and never propagated (B4-BR-1 / B4-RD-4),
    same precedent as every migrator above. Because that failure is SILENT, the table's existence is VERIFIED
    rather than assumed: see ``test/services/test_approval_store.py`` for the ``PRAGMA table_info`` assertion on
    a fresh database. A missing table makes every approval lookup answer False, which refuses every run —
    fail-closed, but diagnosed far from its cause.

    NOT registered in ``workflow_journal``'s ``_REQUIRED_RUN_COLUMNS`` / ``_REQUIRED_STEP_COLUMNS``. That
    verification is scoped to the columns the JOURNAL's own SQL reads, and this table is read by neither, so
    coupling the journal's connection cache to it would be wrong. The consequence is that this table gets no
    runtime self-healing the way ``manifest_json`` does; ``approval_store._connect`` runs this migrator on every
    connect instead, so a transient failure is retried on the next operation.
    """
    import sqlite3

    from cli_agent_orchestrator.constants import DATABASE_FILE

    try:
        with closing_transaction(sqlite3.connect(str(DATABASE_FILE))) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS workflow_plan_approval ("
                "plan_id TEXT PRIMARY KEY, "
                "approved_at TEXT NOT NULL, "
                "approved_by TEXT NOT NULL"
                ")"
            )
    except Exception as e:  # noqa: BLE001 — derived/recoverable; logged at debug (B4-RD-4)
        logger.debug(f"workflow_plan_approval migration skipped: {e}")


def _migrate_workflow_plan_request() -> None:
    """Create the durable ``workflow_plan_request`` table if missing (issue #1669, ``needs-you``).

    A refused script start writes no run row, and ``workflow_plan_approval`` gets a row only once a
    plan is approved, so a plan that waits for a person has no durable trace. This is that trace:
    one row per refused ``plan_id``, with the workflow name and the first and last time it was
    refused. It is written by ``approval_gate.ensure_plan_approved_recorded`` and read by
    ``GET /needs-you``, where a request is open while ``workflow_plan_approval`` has no row for the
    same ``plan_id``.

    KEYED EXACTLY LIKE ``workflow_plan_approval`` (``plan_id TEXT PRIMARY KEY``), because issue 778
    will re-key both and they must move together. Like it, no foreign key to ``workflow_run``: a
    refused start has no run, and deleting a run must not remove the request. Nothing deletes a row.
    This table is NOT an approval and is never consulted by the gate; it only remembers.

    Idempotent, zero-arg, self-connecting, and a failure is not propagated, as for every migrator
    above. Unlike them it is logged at WARNING with the exception type only: if the table cannot be
    created, every ``GET /needs-you`` is a 503, and that must not be invisible. ``plan_requests._connect``
    runs it on every connect, so a transient failure is retried on the next operation.
    """
    import sqlite3

    from cli_agent_orchestrator.constants import DATABASE_FILE

    try:
        with closing_transaction(sqlite3.connect(str(DATABASE_FILE))) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS workflow_plan_request ("
                "plan_id TEXT PRIMARY KEY, "
                "workflow_name TEXT NOT NULL, "
                "first_requested_at TEXT NOT NULL, "
                "last_requested_at TEXT NOT NULL"
                ")"
            )
    except Exception as e:  # noqa: BLE001 — never raised; only the exception type is logged
        # A warning, not a debug line: without this table every ``GET /needs-you`` is a 503 and the
        # refusal write fails, and the cause must be findable. Type only, so no path or content.
        logger.warning("workflow_plan_request migration failed: %s", type(e).__name__)


def _migrate_workflow_run_gate() -> None:
    """Create the durable ``workflow_run_gate`` table if missing (issue #641, workflow gates).

    One row per gate a script run stopped at, with its approval once a person gave one. Keyed by
    ``(run_id, gate)``, so an approval never carries over to another run.

    Idempotent, zero-arg, self-connecting, and a failure is logged and not propagated, as for
    ``_migrate_workflow_plan_request`` above. ``gate_store._connect`` runs it on every connect.
    """
    import sqlite3

    from cli_agent_orchestrator.constants import DATABASE_FILE

    try:
        with closing_transaction(sqlite3.connect(str(DATABASE_FILE))) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS workflow_run_gate ("
                "run_id TEXT NOT NULL, "
                "gate TEXT NOT NULL, "
                "summary TEXT, "
                "artifacts_json TEXT NOT NULL, "
                "reached_at TEXT NOT NULL, "
                "approved_at TEXT, "
                "approved_by TEXT, "
                "PRIMARY KEY (run_id, gate)"
                ")"
            )
    except Exception as e:  # noqa: BLE001 — never raised; only the exception type is logged
        logger.warning("workflow_run_gate migration failed: %s", type(e).__name__)


def _ensure_needs_you_record_schema(conn: Any) -> None:
    """Create ``needs_you_record`` and its open-item partial unique index if missing."""
    # Value lists stay in code: SQLite cannot alter CHECK without rebuild; later slices add more.
    conn.execute(
        "CREATE TABLE IF NOT EXISTS needs_you_record ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "kind TEXT NOT NULL, "
        "subject_id TEXT NOT NULL, "
        "launch_id INTEGER NULL, "
        "raised_at TEXT NOT NULL, "
        "closed_at TEXT NULL, "
        "outcome TEXT NULL, "
        "closed_via TEXT NULL, "
        "closed_by TEXT NULL, "
        "CHECK ((closed_at IS NULL) = (outcome IS NULL)), "
        "CHECK (closed_at IS NOT NULL OR (closed_via IS NULL AND closed_by IS NULL))"
        ")"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_needs_you_record_open "
        "ON needs_you_record (kind, subject_id) WHERE closed_at IS NULL"
    )


def _migrate_needs_you_record() -> None:
    """Create ``needs_you_record``, backfill plan requests, and reconcile approvals (issue #1768).

    Runs on every ``init_db``. Idempotent, zero-arg, self-connecting; failures are logged at
    WARNING with the exception type only and never propagated, matching
    ``_migrate_workflow_plan_request``. Backfill inserts at most one row per
    ``workflow_plan_request`` that has no ``needs_you_record`` row at all (open or closed) and was
    not already approved when first requested, then reconciles open rows against
    ``workflow_plan_approval`` in the same transaction so approved plans land closed and reruns
    never duplicate or reopen closed rows.

    With the event journal on, every row the backfill opens or the reconcile closes also gets a
    ``needs_you.*`` event in the same transaction, so a failed event write rolls back the whole
    migration step and the next start tries again. With it off, ``cao_events`` is not touched.
    """
    import sqlite3

    from cli_agent_orchestrator.constants import DATABASE_FILE
    from cli_agent_orchestrator.services import event_store
    from cli_agent_orchestrator.services.needs_you_record import (
        backfill_plan_records,
        reconcile_plan_approvals,
    )
    from cli_agent_orchestrator.services.settings_service import get_event_settings

    try:
        journal = get_event_settings()["enabled"] is True
        with closing_transaction(sqlite3.connect(str(DATABASE_FILE))) as conn:
            _ensure_needs_you_record_schema(conn)
            if journal:
                event_store.migrate(conn)
            existing = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' "
                    "AND name IN ('workflow_plan_request', 'workflow_plan_approval')"
                )
            }
            if "workflow_plan_request" in existing:
                backfill_plan_records(
                    conn, approvals_table="workflow_plan_approval" in existing, journal=journal
                )
            if "workflow_plan_approval" in existing:
                reconcile_plan_approvals(conn, journal=journal)
    except Exception as e:  # noqa: BLE001 — never raised; only the exception type is logged
        logger.warning("needs_you_record migration failed: %s", type(e).__name__)


def _migrate_memory_scope_null_uniqueness(engine: Any = None, *, strict: bool = False) -> None:
    """Create the partial unique index backing ``uq_memory_key_scope`` for
    NULL ``scope_id`` rows within each ``source_kind`` (issue #657). Appended LAST to the ``init_db()``
    registry.

    SQLite treats ``NULL != NULL`` in a UNIQUE index, so the table-level
    ``uq_memory_key_scope`` constraint has never fired for global/federated
    memories (``MemoryService.resolve_scope_id`` persists a real NULL for
    both — ``memory_metadata`` deliberately keeps the column nullable; the
    sentinel used by ``memory_relationships`` is wrong here). This index
    covers exactly those rows; non-NULL scopes stay on the table constraint.

    Idempotent, self-connecting — mirrors the existing migrators. ``engine``
    lets a caller bound the attempt to an existing SQLAlchemy engine (the
    memory-repair path passes its own); the default resolves the singleton
    ``DATABASE_FILE`` exactly like the other migrators. Fail-soft by design:
    on a database that still holds duplicate NULL-scope rows,
    ``CREATE UNIQUE INDEX`` raises ``IntegrityError``, so duplicates are
    pre-scanned and the index is skipped with a warning pointing at
    ``cao memory repair`` rather than blocking startup. The repair now
    re-invokes this migrator once its dedupe has cleared the duplicates, so
    the index lands in the same repair run instead of at the next startup.
    ``strict=True`` (the explicit ``cao memory repair --apply`` path) makes
    that re-invocation honest: DDL failure — e.g. a competing SQLite write
    lock — propagates instead of being logged at debug, and the named index
    is verified present before returning, so repair can no longer report
    success while the index is absent; the startup default stays fail-soft.
    """
    import sqlite3

    from cli_agent_orchestrator.constants import DATABASE_FILE

    target = str(DATABASE_FILE)
    try:
        if engine is not None:
            # Reuse the caller's engine connection pool so the attempt and the
            # repairs share one database identity.
            with engine.connect() as conn:
                index_rows = conn.exec_driver_sql(
                    "SELECT name FROM sqlite_master "
                    "WHERE type = 'index' AND name = 'uq_memory_key_scope_null'"
                ).fetchall()
                if index_rows:
                    return
                duplicates = conn.exec_driver_sql(
                    "SELECT key, scope, source_kind, COUNT(*) FROM memory_metadata "
                    "WHERE scope_id IS NULL GROUP BY key, scope, source_kind HAVING COUNT(*) > 1"
                ).fetchall()
                if duplicates:
                    rendered = ", ".join(
                        f"{scope}:{key}[{source_kind}]x{count}"
                        for key, scope, source_kind, count in duplicates
                    )
                    logger.warning(
                        "Skipping uq_memory_key_scope_null creation: duplicate global/federated "
                        f"rows in memory_metadata ({rendered}). Run `cao memory repair` to "
                        "reconcile them; the unique index is created on the next startup."
                    )
                    return
                conn.exec_driver_sql(
                    "CREATE UNIQUE INDEX IF NOT EXISTS uq_memory_key_scope_null "
                    "ON memory_metadata (key, scope, source_kind) WHERE scope_id IS NULL"
                )
                conn.commit()
                if strict:
                    created = conn.exec_driver_sql(
                        "SELECT name FROM sqlite_master "
                        "WHERE type = 'index' AND name = 'uq_memory_key_scope_null'"
                    ).fetchall()
                    if not created:
                        raise RuntimeError(
                            "uq_memory_key_scope_null creation reported success but the "
                            "index is absent from sqlite_master"
                        )
            return
        with closing_transaction(sqlite3.connect(target)) as conn:
            duplicates = conn.execute(
                "SELECT key, scope, source_kind, COUNT(*) FROM memory_metadata "
                "WHERE scope_id IS NULL GROUP BY key, scope, source_kind HAVING COUNT(*) > 1"
            ).fetchall()
            if duplicates:
                rendered = ", ".join(
                    f"{scope}:{key}[{source_kind}]x{count}"
                    for key, scope, source_kind, count in duplicates
                )
                logger.warning(
                    "Skipping uq_memory_key_scope_null creation: duplicate global/federated "
                    f"rows in memory_metadata ({rendered}). Run `cao memory repair` to "
                    "reconcile them; the unique index is created on the next startup."
                )
                return
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_memory_key_scope_null "
                "ON memory_metadata (key, scope, source_kind) WHERE scope_id IS NULL"
            )
            if strict:
                created = conn.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type = 'index' AND name = 'uq_memory_key_scope_null'"
                ).fetchall()
                if not created:
                    raise RuntimeError(
                        "uq_memory_key_scope_null creation reported success but the "
                        "index is absent from sqlite_master"
                    )
    except Exception as e:  # noqa: BLE001 — derived/recoverable; logged at debug
        if strict:
            raise
        logger.debug(f"memory scope NULL uniqueness migration skipped: {e}")


def _migrate_vault_exclusions() -> None:
    """Create and backfill durable vault-forget identities.

    ``vault_note.status`` is a rebuildable projection and cannot safely retain
    user intent across path reuse, quarantine, or rebuild. Existing excluded
    rows are therefore copied into the identity-keyed authoritative table.
    Failure propagates because continuing without the backfill could republish
    content that the user explicitly forgot.
    """
    import sqlite3

    from cli_agent_orchestrator.constants import DATABASE_FILE

    try:
        with closing_transaction(sqlite3.connect(str(DATABASE_FILE))) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS vault_exclusion ("
                "vault_id VARCHAR NOT NULL, "
                "scope VARCHAR NOT NULL, "
                "scope_id VARCHAR NOT NULL DEFAULT '', "
                "cao_key VARCHAR NOT NULL, "
                "last_known_relpath VARCHAR NOT NULL, "
                "content_sha256 VARCHAR, "
                "key_source VARCHAR, "
                "key_source_reason VARCHAR, "
                "created_at DATETIME NOT NULL, "
                "PRIMARY KEY (vault_id, scope, scope_id, cao_key)"
                ")"
            )
            note_table_exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'vault_note'"
            ).fetchone()
            if note_table_exists is None:
                return
            conn.execute(
                "INSERT OR IGNORE INTO vault_exclusion ("
                "vault_id, scope, scope_id, cao_key, last_known_relpath, "
                "content_sha256, key_source, key_source_reason, created_at"
                ") "
                "SELECT vault_id, scope, scope_id, cao_key, vault_relpath, "
                "content_sha256, key_source, key_source_reason, "
                "COALESCE(last_reconciled_at, CURRENT_TIMESTAMP) "
                "FROM vault_note WHERE status = 'excluded'"
            )
    except Exception as e:
        logger.error(f"Vault exclusion migration failed: {e}")
        raise


def _migrate_vault_migration_receipts() -> None:
    """Create the additive migration-receipt table on legacy databases."""
    import sqlite3

    from cli_agent_orchestrator.constants import DATABASE_FILE

    try:
        with closing_transaction(sqlite3.connect(str(DATABASE_FILE))) as conn:
            columns = conn.execute("PRAGMA table_info(vault_migration_receipt)").fetchall()
            if columns:
                return
            conn.execute(
                "CREATE TABLE vault_migration_receipt ("
                "receipt_id VARCHAR NOT NULL PRIMARY KEY, "
                "scope VARCHAR NOT NULL, "
                "scope_id VARCHAR NOT NULL DEFAULT '', "
                "cao_key VARCHAR NOT NULL, "
                "native_relpath VARCHAR NOT NULL, "
                "native_snapshot_sha256 VARCHAR NOT NULL, "
                "vault_id VARCHAR NOT NULL, "
                "managed_relpath VARCHAR NOT NULL, "
                "vault_note_uid VARCHAR NOT NULL, "
                "published_content_sha256 VARCHAR NOT NULL, "
                "superseded_edges TEXT NOT NULL DEFAULT '[]', "
                "status VARCHAR NOT NULL DEFAULT 'active', "
                "created_at DATETIME NOT NULL"
                ")"
            )
    except Exception as e:
        logger.error(f"Vault migration receipt schema migration failed: {e}")
        raise


def _migrate_vault_key_provenance() -> None:
    """Add nullable key provenance columns to legacy vault tables."""
    import sqlite3

    from cli_agent_orchestrator.constants import DATABASE_FILE

    try:
        with closing_transaction(sqlite3.connect(str(DATABASE_FILE))) as conn:
            for table in ("vault_note", "vault_exclusion"):
                table_exists = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                    (table,),
                ).fetchone()
                if table_exists is None:
                    continue
                columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
                if "key_source" not in columns:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN key_source VARCHAR")
                if "key_source_reason" not in columns:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN key_source_reason VARCHAR")
    except Exception as e:
        logger.error(f"Vault key provenance schema migration failed: {e}")
        raise


def _backfill_legacy_related_keys(conn: Any) -> None:
    """One-time, idempotent backfill of ``memory_metadata.related_keys`` into
    ``memory_relationships`` as ``type=relates_to, origin=legacy_related_keys,
    status=active, confidence=NULL`` rows (issue #511, FR-1.4/FR-1.5).

    - Gated per source memory: if any ``legacy_related_keys`` row already exists
      for that ``(scope, scope_id, source_key)``, the source is skipped, so
      re-running ``init_db()`` is a no-op (idempotent).
    - ``related_keys IS NULL`` or ``""`` yields zero rows (never-computed /
      computed-empty carry no edge). The NULL-vs-"" marker stays on
      ``related_keys`` UNCHANGED — this backfill only READS it (ADR-4).
    - ``confidence`` is always NULL (never fabricated — NFR-2.1). Order is
      preserved as ``rank``.
    - A target that no longer resolves to an in-scope memory, a self-link, or a
      key that fails the sanitiser is REPORTED (logged) and NOT written active
      (FR-1.5) — never silently activated.
    - ``scope_id`` is normalised to the sentinel ``""`` for global/federated so
      the dedup index is total.

    Best-effort: any failure is logged at debug and never propagated (the
    service can compute relationships later; a partial backfill is safe because
    the per-source gate resumes cleanly).
    """
    # Lazy import to avoid a circular import (memory_service imports database).
    try:
        from cli_agent_orchestrator.services.memory_service import MemoryService
    except Exception as e:  # pragma: no cover - import guard
        logger.debug(f"backfill skipped (memory_service import): {e}")
        return

    now_iso = _utcnow().isoformat()
    reported: list[str] = []
    try:
        rows = conn.execute(
            "SELECT key, scope, scope_id, related_keys, updated_at "
            "FROM memory_metadata "
            "WHERE related_keys IS NOT NULL AND related_keys != ''"
        ).fetchall()
    except Exception as e:
        logger.debug(f"backfill skipped (memory_metadata read): {e}")
        return

    for key, scope, scope_id, related_keys, src_updated_at in rows:
        sentinel = scope_id if scope_id is not None else RELATIONSHIP_SCOPE_ID_SENTINEL
        # Per-source idempotency gate (exact = on the sentinel, never IS NULL).
        existing = conn.execute(
            "SELECT 1 FROM memory_relationships "
            "WHERE source_key = ? AND scope = ? AND scope_id = ? "
            "AND origin = 'legacy_related_keys' LIMIT 1",
            (key, scope, sentinel),
        ).fetchone()
        if existing is not None:
            continue

        targets = MemoryService._parse_related_keys(related_keys, scope)
        # Resolve which target keys actually exist in the SAME (scope, scope_id).
        for rank, target in enumerate(targets):
            if target == key:
                reported.append(f"{scope}/{scope_id}/{key}->{target}: self-link")
                continue
            # Endpoint existence against memory_metadata: scope_id is genuinely
            # nullable there (real NULL for global), so match logical NULL, NOT
            # the sentinel.
            if scope_id is None:
                found = conn.execute(
                    "SELECT 1 FROM memory_metadata "
                    "WHERE key = ? AND scope = ? AND scope_id IS NULL LIMIT 1",
                    (target, scope),
                ).fetchone()
            else:
                found = conn.execute(
                    "SELECT 1 FROM memory_metadata "
                    "WHERE key = ? AND scope = ? AND scope_id = ? LIMIT 1",
                    (target, scope, scope_id),
                ).fetchone()
            if found is None:
                reported.append(f"{scope}/{scope_id}/{key}->{target}: dangling")
                continue
            try:
                conn.execute(
                    "INSERT INTO memory_relationships "
                    "(id, scope, scope_id, source_key, target_key, type, origin, "
                    "status, confidence, rank, attributes_json, source_updated_at, "
                    "created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, 'relates_to', 'legacy_related_keys', "
                    "'active', NULL, ?, NULL, ?, ?, ?) "
                    "ON CONFLICT (scope, scope_id, source_key, target_key, type, origin) "
                    "DO NOTHING",
                    (
                        str(uuid.uuid4()),
                        scope,
                        sentinel,
                        key,
                        target,
                        rank,
                        src_updated_at,
                        now_iso,
                        now_iso,
                    ),
                )
            except Exception as e:
                logger.debug(f"backfill insert skipped for {key}->{target}: {e}")
    try:
        conn.commit()
    except Exception:  # pragma: no cover
        pass
    if reported:
        logger.warning(
            "memory_relationships backfill reported %d stale/malformed legacy "
            "links (NOT activated): %s",
            len(reported),
            "; ".join(reported[:20]),
        )


def _migrate_workflow_index() -> None:
    """Create/upgrade the derived ``workflow_index`` table (issue #312, N2).

    The table is a **derived, non-authoritative** projection of the workflow
    spec YAML files on disk (B2-BR-2): it can be dropped and rebuilt
    byte-identically from the files alone (``rebuild_index_from_files``). It
    carries no run/execution state — runs and per-step state are N5/N6.

    Idempotent (``CREATE TABLE IF NOT EXISTS``), zero-arg and self-connecting —
    mirrors the existing ``_migrate_memory_indexes`` pattern. Failure is logged
    at debug and never propagated (a missing index table is recoverable: the
    next ``list`` rebuilds it).

    U5 additively widens ``step_count`` to nullable: script-tier rows carry
    NULL (step count is run-time-determined, unknowable at index time), while
    YAML rows keep populating an int. ``CREATE TABLE IF NOT EXISTS`` only
    covers fresh DBs — on a pre-U5 DB the column already exists as NOT NULL,
    and SQLite cannot ``ALTER COLUMN`` to relax a NOT NULL constraint in
    place. Same drop/rebuild precedent as ``_migrate_project_aliases_schema``:
    the table is fully derived, so dropping it is safe — the next ``list``
    rebuilds it from the workflow files on disk.
    """
    import sqlite3

    from cli_agent_orchestrator.constants import DATABASE_FILE

    try:
        with closing_transaction(sqlite3.connect(str(DATABASE_FILE))) as conn:
            row = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='workflow_index'"
            ).fetchone()
            if row is not None:
                cols = conn.execute("PRAGMA table_info(workflow_index)").fetchall()
                # PRAGMA row: (cid, name, type, notnull, dflt_value, pk).
                step_count_col = next((c for c in cols if c[1] == "step_count"), None)
                # A table from before the YAML format version has no format_version
                # column. It is derived, so it is dropped and rebuilt the same way.
                missing_format = not any(c[1] == "format_version" for c in cols)
                if (step_count_col is not None and step_count_col[3]) or missing_format:
                    conn.execute("DROP TABLE workflow_index")
                    conn.commit()
                    logger.info(
                        "Migration: rebuilt workflow_index with nullable step_count and "
                        "format_version (dropped legacy table; rebuilt from workflow files "
                        "on next list)"
                    )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS workflow_index ("
                "name TEXT PRIMARY KEY, "
                "source_path TEXT NOT NULL, "
                "mode TEXT NOT NULL, "
                "step_count INTEGER, "  # nullable: script-tier rows carry NULL
                "description TEXT NOT NULL DEFAULT '', "
                "indexed_at TEXT NOT NULL, "
                "format_version INTEGER"  # the YAML file's format; NULL for a script
                ")"
            )
    except Exception as e:  # noqa: BLE001 — derived table; rebuilt on next list
        logger.debug(f"workflow_index migration skipped: {e}")


def _migrate_workflow_run() -> None:
    """Create the durable ``workflow_run`` journal table if missing (issue #312, N6).

    The run aggregate root: one row per run, keyed by ``run_id`` (E1,
    domain-entities). Per Q1=B this is the **source of truth** for run execution
    state; the Bolt-3 in-memory ``run_registry`` is a cache over it. No loop
    columns (``iteration_counter`` etc.) — deferred to N8 (Q4=B, B4-BR-12).

    Idempotent (``CREATE TABLE IF NOT EXISTS``), zero-arg and self-connecting —
    mirrors ``_migrate_workflow_index`` (B2, B4-BR-1). Failure is logged at debug
    and never propagated: a missing table is recoverable, the next write retries
    the path and the live run completes on the in-memory floor (B4-RD-4).

    U3 (issue #312, script-tier journal extension) additively appends two
    columns — ``tier`` and ``generation`` (E1, domain-entities) — via the same
    idempotent ``PRAGMA table_info`` gate used by ``_migrate_add_access_count`` /
    ``_migrate_add_related_keys``. Both default to values that make a pre-U3 /
    YAML row read identically to its pre-extension form (INV-1/INV-2): existing
    rows back-fill to ``tier='yaml'``, ``generation='1'``. ``generation`` is TEXT,
    not INTEGER, so it compares byte-identically against the env-var-transported
    string generation value (domain-entities B4 fix).

    ``manifest-column`` (issue #583 Bolt 2, ADR-583-12) additively appends ONE
    column, ``manifest_json``, through the same PRAGMA-gated idiom — the frozen
    execution manifest envelope, carrying source hash, inputs, repository and
    worktree baseline, provider, model, profile, permissions, limits, retry
    policy, the resolved-memory record, and the ``plan_id`` derived from them.
    ``DEFAULT NULL`` means "manifest absent", which every pre-Bolt-2 row is, so
    such a row reads back observably identical to its pre-extension form
    (INV-1/INV-2) and no back-fill is attempted — a manifest records how a run was
    LAUNCHED, which is not recoverable for a run that already started.

    Because this body's failure is silent (see the ``except`` below), the column's
    existence is VERIFIED rather than assumed: ``test_workflow_run_columns`` in
    ``test/clients/test_workflow_run_migration.py`` asserts it on a fresh database,
    with its TEXT type and NULL default. A silent failure would otherwise surface
    far from its cause, as every run losing its manifest — which the Bolt 2
    approval gate reads as "never approved" and refuses. That direction is
    fail-closed, but the diagnosis is still remote, hence the assertion.

    This column is NOT indexed (ADR-583-12: re-approval compares a ``plan_id``
    read out of the envelope and no query filters on it). Writing and reading it
    belong to the ``manifest-freeze`` unit, not to this migrator.

    Issue #753 additively appends nullable ``error`` for the redacted, bounded
    script-level failure diagnostic. Existing and non-script rows remain NULL.

    PR #849 review additively appends nullable ``kind`` for the run-level terminal
    verdict.  Existing rows keep NULL so cold reads retain the step-derived fallback.
    """
    import sqlite3

    from cli_agent_orchestrator.constants import DATABASE_FILE

    try:
        with closing_transaction(sqlite3.connect(str(DATABASE_FILE))) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS workflow_run ("
                "run_id TEXT PRIMARY KEY, "
                "workflow_name TEXT NOT NULL, "
                "spec_snapshot TEXT NOT NULL, "
                "inputs_json TEXT NOT NULL, "
                "state TEXT NOT NULL, "
                "current_step_id TEXT, "
                "started_at TEXT NOT NULL, "
                "finished_at TEXT"
                ")"
            )
            columns = {row[1] for row in conn.execute("PRAGMA table_info(workflow_run)")}
            if "tier" not in columns:
                conn.execute(
                    "ALTER TABLE workflow_run ADD COLUMN tier TEXT NOT NULL DEFAULT 'yaml'"
                )
                logger.info("Migration: added tier column to workflow_run")
            if "generation" not in columns:
                conn.execute(
                    "ALTER TABLE workflow_run ADD COLUMN generation TEXT NOT NULL DEFAULT '1'"
                )
                logger.info("Migration: added generation column to workflow_run")
            if "manifest_json" not in columns:
                conn.execute("ALTER TABLE workflow_run ADD COLUMN manifest_json TEXT DEFAULT NULL")
                logger.info("Migration: added manifest_json column to workflow_run")
            if "memory_digest" not in columns:
                conn.execute("ALTER TABLE workflow_run ADD COLUMN memory_digest TEXT DEFAULT NULL")
            if "error" not in columns:
                conn.execute("ALTER TABLE workflow_run ADD COLUMN error TEXT DEFAULT NULL")
                logger.info("Migration: added error column to workflow_run")
            if "kind" not in columns:
                conn.execute("ALTER TABLE workflow_run ADD COLUMN kind TEXT DEFAULT NULL")
                logger.info("Migration: added kind column to workflow_run")
            if "caller_id" not in columns:
                # The terminal that started the run; lets a resumed or recovered
                # run re-bind to the ORIGINAL caller's delegation ceiling. NULL
                # for operator-started runs and every pre-existing row.
                conn.execute("ALTER TABLE workflow_run ADD COLUMN caller_id TEXT DEFAULT NULL")
                logger.info("Migration: added caller_id column to workflow_run")
    except Exception as e:  # noqa: BLE001 — derived/recoverable; logged at debug (B4-RD-4)
        logger.debug(f"workflow_run migration skipped: {e}")


def _migrate_workflow_run_step() -> None:
    """Create the durable ``workflow_run_step`` table if missing (issue #312, N6).

    Per-step durable state: one row per ``(run_id, step_id)`` (E2,
    domain-entities). ``reprompted``/``terminal_id`` are deliberately NOT
    journaled (F3) — they are in-memory-only and defaulted on rebuild. No
    ``which_guard_fired``/``iterations_run`` columns — N8 adds them via its own
    additive migrator (Q4=B, B4-BR-12).

    Idempotent, zero-arg, self-connecting; failure logged at debug and never
    propagated (B4-BR-1 / B4-RD-4), same precedent as ``_migrate_workflow_index``.

    U3 (issue #312, script-tier journal extension) additively appends
    ``call_fingerprint`` (E2, domain-entities) via the same idempotent
    ``PRAGMA table_info`` gate. Defaults to ``NULL`` so a pre-U3 / YAML row is
    indistinguishable from its pre-extension form (INV-1/INV-2); ``append_step``
    is the sole write path for the column (``update_step`` stays untouched — the
    fingerprint is set once, at the RUNNING insert).

    U1 (issue #504, event-log substrate) additively appends three nullable
    columns via the same PRAGMA-gated ``ALTER TABLE ADD COLUMN`` idiom:
    ``terminal_id`` (associated terminal), ``reprompted`` (reprompt flag), and
    ``error_kind`` (structured error kind). All default to ``NULL`` so a
    pre-U1 row reads back observably identical to its pre-extension form
    (additive-only, C-1/C-4). ``workflow_run`` itself is untouched.

    ``result-envelope`` (issue #583, BR-7) then additively appends ONE column,
    ``result_json``, through the same gate — the serialised ``StepResultEnvelope``
    that replay returns (FR-1). ``DEFAULT NULL`` means every pre-#583 row reads as
    "envelope absent" (BR-10), which is safe rather than a gap: such a row's
    fingerprint is legacy-scheme or NULL, so FR-6 already keeps it off the replay
    path and the two guards agree instead of disagreeing.

    Because the failure is silent, the column's existence is VERIFIED rather than
    assumed (BR-8): see ``test/services/test_step_result.py`` for the
    ``PRAGMA table_info`` assertion on a fresh database. A silent failure would
    otherwise surface far away as every settle losing its envelope, which the
    replay gate would read as crash-window rows and halt on.

    MERGE NOTE (2026-08-17, #583 x #504). #583's original rationale for adding ONE
    column rather than three read: "three statements would triple the chance of a
    partial, silent migration", because this body is wrapped in
    ``except Exception`` -> ``logger.debug``. **That argument is overtaken by the
    merge** — #504 independently added three columns to the same silently-failing
    block, so the combined body now issues FOUR guarded ``ALTER`` statements, not
    one. The risk #583 minimised is materially larger than either change assumed
    alone. #583's mitigation (assert the column exists on a fresh database) is
    therefore MORE load-bearing after this merge. Flagged rather than silently
    reconciled.

    CORRECTION (2026-08-18, issue #583 Bolt 2, unit ``manifest-column``). The
    sentence above previously ended by claiming that "#504's three columns have no
    equivalent assertion". **That claim was false and has been removed.** All three
    ARE asserted, in ``test/clients/test_workflow_run_migration.py``: ``terminal_id``,
    ``reprompted`` and ``error_kind`` appear in ``test_workflow_run_step_columns``'s
    exact ``set(cols) == {...}`` column set, and each carries a nullable check
    (``[3] == 0``) plus a default check (``[4] == "NULL"``) in the same test. The
    locations are named here so the denial cannot rot back: a reader who believed it
    would add a duplicate assertion to close a gap that does not exist. What DOES
    survive from the note above is the crowding itself — four guarded ``ALTER``
    statements under one silent ``except`` is a real and growing risk, and adopting a
    migration framework for it is recorded as a candidate decision (out of scope for
    a single additive column).
    """
    import sqlite3

    from cli_agent_orchestrator.constants import DATABASE_FILE

    try:
        with closing_transaction(sqlite3.connect(str(DATABASE_FILE))) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS workflow_run_step ("
                "run_id TEXT NOT NULL, "
                "step_id TEXT NOT NULL, "
                "state TEXT NOT NULL, "
                "attempts INTEGER NOT NULL, "
                "output_json TEXT, "
                "error TEXT, "
                "updated_at TEXT NOT NULL, "
                "PRIMARY KEY (run_id, step_id)"
                ")"
            )
            columns = {row[1] for row in conn.execute("PRAGMA table_info(workflow_run_step)")}
            if "call_fingerprint" not in columns:
                conn.execute(
                    "ALTER TABLE workflow_run_step ADD COLUMN call_fingerprint TEXT DEFAULT NULL"
                )
                logger.info("Migration: added call_fingerprint column to workflow_run_step")
            if "terminal_id" not in columns:
                conn.execute(
                    "ALTER TABLE workflow_run_step ADD COLUMN terminal_id TEXT DEFAULT NULL"
                )
                logger.info("Migration: added terminal_id column to workflow_run_step")
            if "reprompted" not in columns:
                conn.execute(
                    "ALTER TABLE workflow_run_step ADD COLUMN reprompted INTEGER DEFAULT NULL"
                )
                logger.info("Migration: added reprompted column to workflow_run_step")
            if "error_kind" not in columns:
                conn.execute(
                    "ALTER TABLE workflow_run_step ADD COLUMN error_kind TEXT DEFAULT NULL"
                )
                logger.info("Migration: added error_kind column to workflow_run_step")
            if "result_json" not in columns:
                conn.execute(
                    "ALTER TABLE workflow_run_step ADD COLUMN result_json TEXT DEFAULT NULL"
                )
                logger.info("Migration: added result_json column to workflow_run_step")
    except Exception as e:  # noqa: BLE001 — derived/recoverable; logged at debug (B4-RD-4)
        logger.debug(f"workflow_run_step migration skipped: {e}")


def _migrate_workflow_outcome_indexes() -> None:
    """Add indexes on workflow_outcomes for retrospector queries.

    The table itself is created by ``Base.metadata.create_all`` (it ships in
    the model, so fresh and existing DBs both get it). Retrospection filters
    by session and by agent profile over a recency window — index both.
    Idempotent, self-connecting, failure logged at debug — mirrors
    ``_migrate_memory_indexes``.
    """
    import sqlite3

    from cli_agent_orchestrator.constants import DATABASE_FILE

    try:
        with closing_transaction(sqlite3.connect(str(DATABASE_FILE))) as conn:
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_outcome_session "
                "ON workflow_outcomes (session_name, created_at)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_outcome_agent "
                "ON workflow_outcomes (agent_profile, created_at)"
            )
    except Exception as e:
        logger.debug(f"workflow_outcomes index migration skipped: {e}")


def _migrate_workflow_run_event() -> None:
    """Create the durable append-only ``workflow_run_event`` table if missing (issue #504, U1).

    The event log root: one row per emitted workflow domain event, keyed by the
    composite ``(run_id, seq)`` PRIMARY KEY (ADR-1, domain-entities). Per
    NFR-DUR-1 this table is the authoritative, append-only, versioned record of
    workflow execution — rows are inserted and never updated or reordered; ``seq``
    (a per-run monotonically increasing sequence) is the SOLE ordering authority,
    ``ts`` is display/duration only (BR-5). ``run_id``, ``seq``, ``event_type``,
    ``event_schema_version`` (FR-1.1) and ``ts`` are NOT NULL; the remaining
    columns are nullable and populated where applicable. ``iteration`` and
    ``which_guard_fired`` are RESERVED for a later deterministic-loops feature
    (FR-1.5) and stay NULL in the MVP.

    Idempotent (``CREATE TABLE IF NOT EXISTS``), zero-arg and self-connecting —
    mirrors ``_migrate_workflow_run`` (C-1/C-4, additive-only). Failure is logged
    at debug and never propagated: a missing table is recoverable, the next
    best-effort append retries the path.
    """
    import sqlite3

    from cli_agent_orchestrator.constants import DATABASE_FILE

    try:
        with closing_transaction(sqlite3.connect(str(DATABASE_FILE))) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS workflow_run_event ("
                "run_id TEXT NOT NULL, "
                "seq INTEGER NOT NULL, "
                "event_type TEXT NOT NULL, "
                "event_schema_version INTEGER NOT NULL, "
                "ts TEXT NOT NULL, "
                "step_id TEXT, "
                "attempt INTEGER, "
                "state TEXT, "
                "elapsed_ms INTEGER, "
                "provider TEXT, "
                "agent_profile TEXT, "
                "engine TEXT, "
                "terminal_id TEXT, "
                "terminal_offset_start INTEGER, "
                "terminal_offset_len INTEGER, "
                "error_kind TEXT, "
                "reason TEXT, "
                "validation_result TEXT, "
                "output_ref TEXT, "
                "iteration INTEGER, "
                "which_guard_fired TEXT, "
                "PRIMARY KEY (run_id, seq)"
                ")"
            )
    except Exception as e:  # noqa: BLE001 — derived/recoverable; logged at debug
        logger.debug(f"workflow_run_event migration skipped: {e}")


def _migrate_workflow_run_seq() -> None:
    """Create the durable ``workflow_run_seq`` high-water table if missing (issue #504, U1).

    One row per run: ``high_water`` records the highest per-run ``seq`` ever
    ALLOCATED (best-effort persisted before the matching event append), so a
    rebuild can resume strictly above any allocated slot even when its append was
    swallowed (BR-3). ``high_water`` advances monotonically (BR-11) and is NOT
    NULL; ``run_id`` is the PRIMARY KEY.

    Idempotent (``CREATE TABLE IF NOT EXISTS``), zero-arg and self-connecting —
    same additive-only posture as ``_migrate_workflow_run_event``. Failure is
    logged at debug and never propagated.
    """
    import sqlite3

    from cli_agent_orchestrator.constants import DATABASE_FILE

    try:
        with closing_transaction(sqlite3.connect(str(DATABASE_FILE))) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS workflow_run_seq ("
                "run_id TEXT PRIMARY KEY, "
                "high_water INTEGER NOT NULL"
                ")"
            )
    except Exception as e:  # noqa: BLE001 — derived/recoverable; logged at debug
        logger.debug(f"workflow_run_seq migration skipped: {e}")


def _migrate_workflow_run_indexes() -> None:
    """Add explicit indexes on ``workflow_run`` for list-query performance (U1, FR-3.2).

    Two single-column indexes serving the two shapes ``list_runs`` produces: the
    unfiltered newest-first list orders by ``started_at`` alone (served by
    ``idx_workflow_run_started_at``), and the state-filtered list narrows on
    ``state`` (served by ``idx_workflow_run_state``). Two single-column indexes
    cover both paths; a single composite ``(state, started_at)`` would not serve
    the unfiltered ``started_at``-only ordering (ADR-6, IR-1).

    Zero-arg, self-connecting, and idempotent — mirrors ``_migrate_memory_indexes``.
    Each statement uses ``CREATE INDEX IF NOT EXISTS`` so a second ``init_db()`` is
    a no-op (IR-2); no destructive migration, no Alembic (NFR-5). It creates only
    indexes, never columns — so the C-4 exact-column migration test is untouched
    (IR-4). Registered AFTER ``_migrate_workflow_run`` in ``init_db`` so the base
    table exists first. Failure is logged at debug and never raised: a missing
    index degrades to a table scan, not a crash (IR-3).
    """
    import sqlite3

    from cli_agent_orchestrator.constants import DATABASE_FILE

    try:
        with closing_transaction(sqlite3.connect(str(DATABASE_FILE))) as conn:
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_workflow_run_started_at "
                "ON workflow_run (started_at)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_workflow_run_state ON workflow_run (state)"
            )
    except Exception as e:  # noqa: BLE001 — missing index degrades to a scan (IR-3)
        logger.debug(f"workflow_run index migration skipped: {e}")


def _migrate_terminals_schema() -> None:
    """Add terminal metadata columns to existing SQLite databases."""
    import sqlite3

    from cli_agent_orchestrator.constants import DATABASE_FILE

    try:
        with closing_transaction(sqlite3.connect(str(DATABASE_FILE))) as conn:
            cursor = conn.execute("PRAGMA table_info(terminals)")
            columns = {row[1] for row in cursor.fetchall()}
            if "description" not in columns:
                conn.execute("ALTER TABLE terminals ADD COLUMN description TEXT")
                conn.commit()
                logger.info("Migration: added description column to terminals table")
            if "allowed_tools" not in columns:
                conn.execute("ALTER TABLE terminals ADD COLUMN allowed_tools TEXT")
                conn.commit()
                logger.info("Migration: added allowed_tools column to terminals table")
            if "shell_command" not in columns:
                conn.execute("ALTER TABLE terminals ADD COLUMN shell_command TEXT")
                conn.commit()
                logger.info("Migration: added shell_command column to terminals table")
            if "caller_id" not in columns:
                conn.execute("ALTER TABLE terminals ADD COLUMN caller_id TEXT")
                conn.commit()
                logger.info("Migration: added caller_id column to terminals table")
            if "engine" not in columns:
                conn.execute("ALTER TABLE terminals ADD COLUMN engine TEXT")
                conn.commit()
                logger.info("Migration: added engine column to terminals table")
            if "provider_variant" not in columns:
                conn.execute("ALTER TABLE terminals ADD COLUMN provider_variant TEXT")
                conn.commit()
                logger.info("Migration: added provider_variant column to terminals table")
            if "group" not in columns:
                # "group" is a SQL reserved word in some dialects but not SQLite;
                # quoted defensively so this ALTER survives if that ever changes.
                conn.execute('ALTER TABLE terminals ADD COLUMN "group" TEXT')
                conn.commit()
                logger.info("Migration: added group column to terminals table")
            if "metadata" not in columns:
                conn.execute('ALTER TABLE terminals ADD COLUMN "metadata" TEXT')
                conn.commit()
                logger.info("Migration: added metadata column to terminals table")
            if "working_directory" not in columns:
                conn.execute("ALTER TABLE terminals ADD COLUMN working_directory TEXT")
                conn.commit()
                logger.info("Migration: added working_directory column to terminals table")
            if "deferred_init_failure" not in columns:
                conn.execute("ALTER TABLE terminals ADD COLUMN deferred_init_failure TEXT")
                conn.commit()
                logger.info("Migration: added deferred_init_failure column to terminals table")
            if "initial_delivery" not in columns:
                conn.execute("ALTER TABLE terminals ADD COLUMN initial_delivery TEXT")
                conn.commit()
                logger.info("Migration: added initial_delivery column to terminals table")
            if "memory_briefing" not in columns:
                conn.execute("ALTER TABLE terminals ADD COLUMN memory_briefing TEXT")
                conn.commit()
            if "deferred_init_external_owner" not in columns:
                conn.execute(
                    "ALTER TABLE terminals ADD COLUMN deferred_init_external_owner "
                    "INTEGER NOT NULL DEFAULT 0"
                )
                conn.commit()
                logger.info(
                    "Migration: added deferred_init_external_owner column to terminals table"
                )
            if "deferred_init_runtime_reclaimed" not in columns:
                conn.execute(
                    "ALTER TABLE terminals ADD COLUMN deferred_init_runtime_reclaimed "
                    "INTEGER NOT NULL DEFAULT 0"
                )
                conn.commit()
                logger.info(
                    "Migration: added deferred_init_runtime_reclaimed column to terminals table"
                )
            if "session_incarnation_id" not in columns:
                conn.execute("ALTER TABLE terminals ADD COLUMN session_incarnation_id TEXT")
                conn.commit()
                logger.info("Migration: added session_incarnation_id column to terminals table")
            if "model" not in columns:
                conn.execute("ALTER TABLE terminals ADD COLUMN model TEXT")
                conn.commit()
                logger.info("Migration: added model column to terminals table")
            if "model_honored" not in columns:
                conn.execute("ALTER TABLE terminals ADD COLUMN model_honored BOOLEAN")
                conn.commit()
                logger.info("Migration: added model_honored column to terminals table")
            if "delegate_tools" not in columns:
                # Nullable on purpose: rows from before the column have no recorded
                # ceiling and read back as None, which create_terminal treats as
                # "bounded by its own allowed_tools" (utils/delegation.ceiling_from_row).
                conn.execute("ALTER TABLE terminals ADD COLUMN delegate_tools TEXT")
                conn.commit()
                logger.info("Migration: added delegate_tools column to terminals table")
            if "identity_verified" not in columns:
                # Nullable with no default (#1074): existing rows read back NULL, a
                # legacy row, never False, so a Kiro pane running across the upgrade
                # is not mistaken for one this version created and failed to verify.
                conn.execute("ALTER TABLE terminals ADD COLUMN identity_verified BOOLEAN")
                conn.commit()
                logger.info("Migration: added identity_verified column to terminals table")
    except Exception as e:
        logger.warning(f"Migration check for terminals schema failed: {e}")


def terminal_id_in_use(terminal_id: str) -> bool:
    """Whether ``terminal_id`` must not be issued to a new terminal (#1088).

    ``terminals.id`` proves the id is live. The retained tables can make a
    DELETED id dangerous after ``delete_terminal`` removes that row.
    ``idempotency_keys`` and ``inbox`` are purged by ``cleanup_service`` after
    ``RETENTION_DAYS``; ``memory_briefing_records`` has no retention.

    - ``idempotency_keys.terminal_id``: a retry resolves its key to this id and
      then looks the row up. If a new terminal reused it, ``get_terminal``
      succeeds against the wrong terminal and hands the caller somebody else's
      running worker.
    - ``inbox.receiver_id``: reconciliation joins a PENDING message's receiver
      id to ``terminals``, so a reused id types the deleted receiver's stale
      message into the new terminal's live session.
    - ``memory_briefing_records.terminal_id``: reusing a briefed id collides
      with its permanent audit record when the new worker is briefed.

    Checking every status, not just PENDING: a delivered row still makes the
    new terminal look like the receiver of history it never received. Even after
    retained rows age out, a briefing audit row reserves its id permanently.
    """
    with SessionLocal() as db:
        if db.query(TerminalModel.id).filter(TerminalModel.id == terminal_id).first():
            return True
        if (
            db.query(IdempotencyKeyModel.key)
            .filter(IdempotencyKeyModel.terminal_id == terminal_id)
            .first()
        ):
            return True
        if db.query(InboxModel.id).filter(InboxModel.receiver_id == terminal_id).first():
            return True
        if (
            db.query(MemoryBriefingRecordModel.terminal_id)
            .filter_by(terminal_id=terminal_id)
            .first()
        ):
            return True
        return False


def create_terminal(
    terminal_id: str,
    tmux_session: str,
    tmux_window: str,
    provider: str,
    agent_profile: Optional[str] = None,
    allowed_tools: Optional[List[str]] = None,
    shell_command: Optional[str] = None,
    caller_id: Optional[str] = None,
    engine: Optional[str] = None,
    provider_variant: Optional[str] = None,
    group: Optional[List[str]] = None,
    metadata: Optional[Dict[str, Any]] = None,
    working_directory: Optional[str] = None,
    deferred_init_external_owner: bool = False,
    session_incarnation_id: Optional[str] = None,
    idempotency_key: Optional[str] = None,
    request_fingerprint: Optional[str] = None,
    new_session_incarnation: bool = False,
    model: Optional[str] = None,
    model_honored: Optional[bool] = None,
    initial_delivery: Optional[Dict[str, Any]] = None,
    description: Optional[str] = None,
    delegate_tools: Optional[List[str]] = None,
    identity_verified: Optional[bool] = None,
    launch: Optional[LaunchInput] = None,
) -> Dict[str, Any]:
    """Create terminal metadata record.

    ``launch`` writes the launch record in the SAME transaction as the terminal
    row: both exist or neither does. If the record cannot be written, this
    raises and no terminal row is left behind.

    ``delegate_tools`` is the terminal's delegation ceiling as resolved and
    capped by ``terminal_service.create_terminal``; it is persisted so children
    of this terminal are bounded by the stored value rather than by a profile.

    ``identity_verified`` is stored as given (#1074). ``terminal_service`` passes
    False for every kiro_cli row; the default None is the value a row from before
    the column reads, so a caller that leaves it out writes such a row.

    ``idempotency_key``, when given, is persisted in the SAME ``SessionLocal``
    session as the terminal row -- one ``commit()``, so SQLite's single-writer
    transaction covers both inserts atomically (review on PR #634, issue
    #616). This is what lets a retry with the same key find the terminal even
    if the ORIGINAL caller never saw the HTTP response: the mapping is
    durably committed server-side before any response is sent, regardless of
    what happens to that response afterward.

    ``key`` is this table's primary key, so a genuine collision (a second,
    concurrent caller committing a DIFFERENT terminal for the SAME key before
    either saw the other's mapping -- the narrow race this single-transaction
    design does not fully close, only the sequential-retry gap it targets)
    raises ``IntegrityError`` and rolls back BOTH inserts together; neither
    row is left half-committed. The caller (``terminal_service.create_terminal``)
    is responsible for translating that into cleanup of whatever tmux/provider
    resources it had already allocated before this call.
    """
    import json as _json

    with SessionLocal() as db:
        if new_session_incarnation:
            if not session_incarnation_id:
                raise ValueError("A new session incarnation requires an incarnation id")
            incarnation = db.get(SessionIncarnationModel, tmux_session)
            if incarnation is None:
                db.add(
                    SessionIncarnationModel(
                        session_name=tmux_session, incarnation_id=session_incarnation_id
                    )
                )
            else:
                incarnation.incarnation_id = session_incarnation_id
        terminal = TerminalModel(
            id=terminal_id,
            tmux_session=tmux_session,
            tmux_window=tmux_window,
            provider=provider,
            agent_profile=agent_profile,
            description=description,
            model=model,
            model_honored=model_honored,
            working_directory=working_directory,
            # ``[]`` is an explicit deny-all and must round-trip as ``[]``: a
            # falsiness test stores it as SQL NULL, and every reader treats
            # NULL as "nothing resolved", which is unrestricted.
            allowed_tools=_json.dumps(allowed_tools) if allowed_tools is not None else None,
            delegate_tools=_json.dumps(delegate_tools) if delegate_tools is not None else None,
            shell_command=shell_command,
            caller_id=caller_id,
            # The column's one writer stores the canonical spelling, so a
            # ``kas`` that reaches here is stored as ``v3`` (#1167).
            engine=canonical_kiro_engine(engine),
            provider_variant=provider_variant,
            group=_json.dumps(group) if group else None,
            metadata_json=_json.dumps(metadata) if metadata else None,
            deferred_init_external_owner=bool(deferred_init_external_owner),
            session_incarnation_id=session_incarnation_id,
            initial_delivery_json=_json.dumps(initial_delivery) if initial_delivery else None,
            identity_verified=identity_verified,
            launch_uid=launch.launch_uid if launch is not None else None,
        )
        db.add(terminal)
        if launch is not None:
            _add_launch_record(
                db,
                launch.spawn_edge,
                launch.record_ids,
                launch_uid=launch.launch_uid,
                terminal_id=terminal_id,
                session_name=tmux_session,
                provider=provider,
                target_name=agent_profile,
                target_kind=launch.target_kind,
                launched_model=model,
                model_honored=model_honored,
                provider_session_id=launch.provider_session_id,
                caller_id=caller_id,
            )
        if idempotency_key:
            # `or ""` keeps this insert in the SAME transaction as the terminal
            # row (the property haofeif approved) without a nullable column: a
            # caller that supplies a key but no fingerprint stores a blank one,
            # which every later comparison simply mismatches. Failing loud beats
            # a skip-on-blank branch that would silently hand back a terminal
            # nobody verified.
            db.add(
                IdempotencyKeyModel(
                    key=idempotency_key,
                    terminal_id=terminal_id,
                    request_fingerprint=request_fingerprint or "",
                )
            )
        db.commit()
        return {
            "id": terminal.id,
            "tmux_session": terminal.tmux_session,
            "tmux_window": terminal.tmux_window,
            "provider": terminal.provider,
            "agent_profile": terminal.agent_profile,
            "description": terminal.description,
            "model": terminal.model,
            "model_honored": terminal.model_honored,
            "ephemeral": _is_ephemeral_terminal(db, str(terminal.id)),
            "working_directory": terminal.working_directory,
            "allowed_tools": allowed_tools,
            "delegate_tools": delegate_tools,
            "shell_command": terminal.shell_command,
            "caller_id": terminal.caller_id,
            "engine": terminal.engine,
            "provider_variant": terminal.provider_variant,
            # Normalized the same way as what was actually stored (an empty
            # container is stored as NULL, same as omitted) -- self-ROAST
            # finding: echoing the raw `group`/`metadata` input here made
            # create_terminal(group=[]) return {"group": []} while an
            # immediately-following get_terminal_metadata() on the same row
            # returns {"group": None}, an API-consistency gap.
            "group": group if group else None,
            "metadata": metadata if metadata else None,
            "deferred_init_external_owner": bool(deferred_init_external_owner),
            "initial_delivery": initial_delivery if initial_delivery else None,
            "deferred_init_runtime_reclaimed": False,
            "session_incarnation_id": session_incarnation_id,
            "identity_verified": identity_verified,
            "launch_uid": terminal.launch_uid,
        }


class IdempotencyRecord(NamedTuple):
    """A key's stored mapping: which terminal, and for WHICH request."""

    terminal_id: str
    request_fingerprint: str


def get_idempotency_record(key: str) -> Optional[IdempotencyRecord]:
    """Return the full mapping for ``key``, or ``None`` if never used.

    Review on PR #634, issue #616. A plain read, no locking: the caller
    (``terminal_service.create_terminal``) uses this to decide whether to do
    any real work at all, before generating a terminal id or touching tmux.

    Returns the fingerprint together with the terminal id in ONE read. Since
    issue #944 the caller passes the fingerprint-scoped key, so a row found here
    was written for the same request. This deliberately
    REPLACES an earlier ``get_terminal_id_by_idempotency_key`` that returned
    the id alone (review on PR #634): keeping a fingerprint-BLIND public
    lookup beside this one would invite a future caller to reintroduce exactly
    the bug class the fingerprint exists to close.
    """
    with SessionLocal() as db:
        row = db.query(IdempotencyKeyModel).filter(IdempotencyKeyModel.key == key).first()
        if row is None:
            return None
        return IdempotencyRecord(
            terminal_id=cast(str, row.terminal_id),
            request_fingerprint=cast(str, row.request_fingerprint),
        )


def delete_idempotency_key(key: str, expected_terminal_id: str) -> bool:
    """Delete an idempotency-key mapping, but only if it still points to
    ``expected_terminal_id``.

    Review on PR #634, issue #616: ``create_terminal``'s fallthrough
    for a mapping whose terminal no longer exists must clear this row FIRST.
    ``delete_terminal`` does not cascade to ``idempotency_keys``, so leaving
    a stale row in place would make the replacement terminal's own
    idempotency insert collide on the same primary key and raise
    ``IntegrityError``.

    The ``expected_terminal_id`` guard is a compare-and-delete: if a
    concurrent caller already replaced this mapping (it now points to
    SOME OTHER terminal), this deletes nothing and this caller's own
    create falls through to the normal atomic insert below, which then
    correctly raises ``IntegrityError`` for the loser -- the same
    already-accepted race behavior as two concurrent callers sharing a
    brand-new key. Without this guard, an unconditional delete-by-key
    could silently erase a concurrent winner's fresh, valid mapping
    instead.
    """
    with SessionLocal() as db:
        deleted = (
            db.query(IdempotencyKeyModel)
            .filter(
                IdempotencyKeyModel.key == key,
                IdempotencyKeyModel.terminal_id == expected_terminal_id,
            )
            .delete()
        )
        db.commit()
        return deleted > 0


def terminal_exists(terminal_id: str) -> bool:
    """Whether ``terminal_id`` names a terminal CAO currently has a row for.

    A plain, quiet existence check (``get_terminal_metadata`` logs a warning on a
    miss). The AG-UI ambient stream uses it so that a sender label such as
    ``"operator"`` is never announced as a subagent.
    """
    if not terminal_id:
        return False
    with SessionLocal() as db:
        return (
            db.query(TerminalModel.id).filter(TerminalModel.id == terminal_id).first() is not None
        )


def get_terminal_label(terminal_id: str) -> Optional[Dict[str, Optional[str]]]:
    """The ``agent_profile`` and ``provider`` of a terminal CAO has a row for, or ``None``.

    Quiet, like ``terminal_exists``. The AG-UI ambient stream names a terminal it
    first meets mid-replay from this, instead of the generic name "terminal".
    """
    if not terminal_id:
        return None
    with SessionLocal() as db:
        row = (
            db.query(TerminalModel.agent_profile, TerminalModel.provider)
            .filter(TerminalModel.id == terminal_id)
            .first()
        )
        return None if row is None else {"agent_profile": row[0], "provider": row[1]}


# What ``_decode_initial_delivery`` returns for a record that is stored but is not
# a JSON object. Not None, which means that no initial message was accepted, and
# not a dict, so no reader takes it for a real outcome.
DAMAGED_INITIAL_DELIVERY = "damaged"


def _decode_initial_delivery(raw: Any) -> Any:
    """The stored ``initial_delivery``: a dict, None for SQL NULL, or DAMAGED_INITIAL_DELIVERY.

    CAO stores an object as text or SQL NULL, so the JSON text ``null`` and a BLOB
    are damaged too.
    Text that is not JSON must not raise: a ``ValueError`` here reads as "no such
    terminal" to the callers of ``get_terminal``.
    """
    import json as _json

    if raw is None:
        return None
    if not isinstance(raw, str):
        return DAMAGED_INITIAL_DELIVERY
    try:
        value = _json.loads(raw)
    except (ValueError, RecursionError):
        return DAMAGED_INITIAL_DELIVERY
    return value if isinstance(value, dict) else DAMAGED_INITIAL_DELIVERY


# How to select ``initial_delivery`` when it may be damaged: SQLite refuses to
# return text that is not UTF-8, and one such row fails a query over all rows.
# As a BLOB every value can be read; the type tells text from a stored BLOB.
_INITIAL_DELIVERY_BYTES = sql_cast(TerminalModel.initial_delivery_json, LargeBinary)
_INITIAL_DELIVERY_TYPE = func.typeof(TerminalModel.initial_delivery_json)


def _decode_selected_initial_delivery(raw: Optional[bytes], stored_as: str) -> Any:
    """``_decode_initial_delivery`` for a record selected as bytes and type."""
    if raw is None or stored_as != "text":
        return _decode_initial_delivery(raw)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return DAMAGED_INITIAL_DELIVERY
    return _decode_initial_delivery(text)


def _is_damaged_initial_delivery(raw: Optional[bytes], stored_as: str) -> bool:
    """Whether a record selected as bytes and type is what ``_decode_initial_delivery`` calls damaged."""
    return bool(_decode_selected_initial_delivery(raw, stored_as) == DAMAGED_INITIAL_DELIVERY)


def _is_pending_initial_delivery(raw: Optional[bytes], stored_as: str) -> bool:
    """Whether a record selected as bytes and type is what ``_decode_initial_delivery`` reads as pending."""
    delivery = _decode_selected_initial_delivery(raw, stored_as)
    return isinstance(delivery, dict) and delivery.get("state") == "pending"


class TerminalRecordCorruptError(Exception):
    """A stored terminal row exists but cannot be read.

    A column does not decode, or the row does not satisfy the ``Terminal``
    model. ``JSONDecodeError`` and pydantic's ``ValidationError`` both subclass
    ``ValueError``, which callers and routes read as "no such terminal" (404) or
    as a bad request (400), so either one would blame the caller for a corrupt
    server-side row (review on PR #634). As a plain ``Exception`` this reaches
    each endpoint's catch-all and is reported as a 500.
    """


def unreadable_terminal_row(terminal_id: str, reason: str) -> TerminalRecordCorruptError:
    """The error for a row that exists but cannot be read, naming the terminal."""
    return TerminalRecordCorruptError(
        f"Terminal '{terminal_id}' exists but its stored row cannot be read: {reason}"
    )


def get_terminal_metadata(terminal_id: str) -> Optional[Dict[str, Any]]:
    """Get terminal metadata by ID, or ``None`` when the terminal has no row.

    Raises:
        TerminalRecordCorruptError: the row exists but a column does not decode.
    """
    import json as _json

    def decode(column: str, raw: Any) -> Any:
        try:
            return _json.loads(raw)
        except (ValueError, RecursionError) as exc:  # RecursionError: nested too deep
            raise unreadable_terminal_row(terminal_id, f"{column} is not valid JSON") from exc

    with SessionLocal() as db:
        try:
            terminal = db.query(TerminalModel).filter(TerminalModel.id == terminal_id).first()
        except (ValueError, TypeError) as exc:
            # ``last_active`` is the one column decoded while the row is fetched;
            # a number in it is a TypeError.
            raise unreadable_terminal_row(
                terminal_id, "last_active is not a valid timestamp"
            ) from exc
        if not terminal:
            logger.warning(f"Terminal metadata not found for terminal_id: {terminal_id}")
            return None
        logger.debug(
            f"Retrieved terminal metadata for {terminal_id}: provider={terminal.provider}, session={terminal.tmux_session}"
        )
        allowed_tools = (
            decode("allowed_tools", terminal.allowed_tools) if terminal.allowed_tools else None
        )
        raw_delegate_tools = getattr(terminal, "delegate_tools", None)
        delegate_tools = (
            decode("delegate_tools", raw_delegate_tools)
            if isinstance(raw_delegate_tools, str)
            else None
        )
        group = decode("group", terminal.group) if terminal.group else None
        metadata = decode("metadata", terminal.metadata_json) if terminal.metadata_json else None
        raw_deferred_failure = getattr(terminal, "deferred_init_failure_json", None)
        deferred_init_failure = (
            decode("deferred_init_failure", raw_deferred_failure)
            if isinstance(raw_deferred_failure, str)
            else None
        )
        initial_delivery = _decode_initial_delivery(
            getattr(terminal, "initial_delivery_json", None)
        )
        raw_briefing = getattr(terminal, "memory_briefing_json", None)
        memory_briefing = (
            decode("memory_briefing", raw_briefing) if isinstance(raw_briefing, str) else None
        )
        return {
            "id": terminal.id,
            "tmux_session": terminal.tmux_session,
            "tmux_window": terminal.tmux_window,
            "provider": terminal.provider,
            "agent_profile": terminal.agent_profile,
            "description": terminal.description,
            "model": terminal.model,
            "model_honored": terminal.model_honored,
            "ephemeral": _is_ephemeral_terminal(db, str(terminal.id)),
            "working_directory": terminal.working_directory,
            "allowed_tools": allowed_tools,
            "delegate_tools": delegate_tools,
            "shell_command": terminal.shell_command,
            "caller_id": terminal.caller_id,
            "engine": terminal.engine or ("v2" if terminal.provider == "kiro_cli" else None),
            "provider_variant": terminal.provider_variant,
            "group": group,
            "metadata": metadata,
            "deferred_init_failure": deferred_init_failure,
            "initial_delivery": initial_delivery,
            **({"memory_briefing": memory_briefing} if memory_briefing is not None else {}),
            "deferred_init_external_owner": bool(
                getattr(terminal, "deferred_init_external_owner", False)
            ),
            "deferred_init_runtime_reclaimed": bool(
                getattr(terminal, "deferred_init_runtime_reclaimed", False)
            ),
            "session_incarnation_id": getattr(terminal, "session_incarnation_id", None),
            # As stored, None included (#1074): None is a non-Kiro or legacy row,
            # which the Kiro input gate treats differently from False.
            "identity_verified": getattr(terminal, "identity_verified", None),
            # None included: a row from before the column existed.
            "launch_uid": getattr(terminal, "launch_uid", None),
            "last_active": terminal.last_active,
        }


def update_terminal_description(terminal_id: str, description: Optional[str]) -> bool:
    """Update only the description; clearing it still returns True for an existing row."""
    with SessionLocal() as db:
        count = (
            db.query(TerminalModel)
            .filter(TerminalModel.id == terminal_id)
            .update({TerminalModel.description: description})
        )
        db.commit()
        return bool(count)


def update_terminal_group(terminal_id: str, group: Optional[List[str]]) -> bool:
    """Replace a terminal's group array. ``None``/``[]`` clears it (opts out of discovery)."""
    import json as _json

    with SessionLocal() as db:
        terminal = db.query(TerminalModel).filter(TerminalModel.id == terminal_id).first()
        if not terminal:
            return False
        terminal.group = _json.dumps(group) if group else None
        db.commit()
        return True


def update_terminal_metadata(terminal_id: str, metadata: Optional[Dict[str, Any]]) -> bool:
    """Replace a terminal's free-form metadata dict. ``None``/``{}`` clears it."""
    import json as _json

    with SessionLocal() as db:
        terminal = db.query(TerminalModel).filter(TerminalModel.id == terminal_id).first()
        if not terminal:
            return False
        terminal.metadata_json = _json.dumps(metadata) if metadata else None
        db.commit()
        return True


def update_terminal_deferred_init_failure(
    terminal_id: str, failure: Optional[Dict[str, Any]]
) -> bool:
    """Replace CAO-owned deferred-init failure state for one terminal."""

    import json as _json

    with SessionLocal() as db:
        terminal = db.query(TerminalModel).filter(TerminalModel.id == terminal_id).first()
        if not terminal:
            return False
        terminal.deferred_init_failure_json = _json.dumps(failure) if failure else None
        db.commit()
        return True


def _select_initial_delivery(db: Session, terminal_id: str) -> Any:
    """The stored initial delivery as a (bytes, type) row, or None when the terminal is gone."""
    return (
        db.query(_INITIAL_DELIVERY_BYTES, _INITIAL_DELIVERY_TYPE)
        .filter(TerminalModel.id == terminal_id)
        .first()
    )


def _replace_unchanged_initial_delivery(
    db: Session, terminal_id: str, raw: bytes, stored_as: str, value: Optional[str]
) -> bool:
    """Store ``value`` in one UPDATE, only while the record is still the one that was read."""
    replaced = (
        db.query(TerminalModel)
        .filter(
            TerminalModel.id == terminal_id,
            _INITIAL_DELIVERY_BYTES == raw,
            _INITIAL_DELIVERY_TYPE == stored_as,
        )
        .update({TerminalModel.initial_delivery_json: value}, synchronize_session=False)
    )
    db.commit()
    return bool(replaced)


# How often ``update_terminal_initial_delivery`` tries to settle a record that other
# writers keep changing. One repair of a damaged record costs one extra attempt.
_SETTLE_INITIAL_DELIVERY_ATTEMPTS = 5


def update_terminal_initial_delivery(
    terminal_id: str,
    delivery: Optional[Dict[str, Any]],
    *,
    only_if_pending: bool = False,
) -> bool:
    """Replace the server-owned initial-delivery outcome for one terminal.

    ``only_if_pending`` makes the write conditional on the row still reading
    ``pending`` -- a failure recorded after the task was already confirmed
    delivered must not rewrite history, and a terminal created without an
    initial message has nothing to settle. A damaged record counts as ``pending``:
    it holds no outcome to keep, and if the delivery that runs could not settle it,
    a repair after that would leave the row ``pending`` for good.
    ``_decode_initial_delivery`` decides which of these the record is, and the
    write is one UPDATE that matches only while the record is still the one that
    was read, so of two writers that settle the same row only the first succeeds.
    When another writer changed the record after the read, it is read and decided
    again: a settled record is kept, and one that is still pending or damaged (a
    repair made it ``pending`` again, for example) gets another such UPDATE, up to
    ``_SETTLE_INITIAL_DELIVERY_ATTEMPTS`` in all.
    Returns False when the row is gone, the condition did not hold, or the record
    changed during every attempt. That last case, and a damaged record that is
    replaced, are logged without the stored text.
    """

    import json as _json

    with SessionLocal() as db:
        if not only_if_pending:
            terminal = db.query(TerminalModel).filter(TerminalModel.id == terminal_id)
            # Do not serialize a value that nobody will store.
            if terminal.with_entities(TerminalModel.id).first() is None:
                return False
            changed = terminal.update(
                {TerminalModel.initial_delivery_json: _json.dumps(delivery) if delivery else None},
                synchronize_session=False,
            )
            db.commit()
            return changed > 0

        for _ in range(_SETTLE_INITIAL_DELIVERY_ATTEMPTS):
            row = _select_initial_delivery(db, terminal_id)
            if row is None:
                return False
            damaged = _is_damaged_initial_delivery(row[0], row[1])
            if not damaged and not _is_pending_initial_delivery(row[0], row[1]):
                return False
            value = _json.dumps(delivery) if delivery else None
            if _replace_unchanged_initial_delivery(db, terminal_id, row[0], row[1], value):
                if damaged:
                    logger.warning(
                        "Initial delivery of terminal %s replaced: its stored record was damaged "
                        "(not readable as a JSON object)",
                        terminal_id,
                    )
                return True
        logger.warning(
            "Initial delivery of terminal %s not updated: its stored record changed during "
            "each of %d attempts",
            terminal_id,
            _SETTLE_INITIAL_DELIVERY_ATTEMPTS,
        )
        return False


def repair_damaged_initial_delivery(terminal_id: str, delivery: Dict[str, Any]) -> bool:
    """Replace an initial-delivery outcome that is stored but is not an object.

    Every other row is left alone: SQL NULL is no initial message, and an object
    is a real outcome. The write is a compare-and-set on the damaged value, so an
    outcome that another writer stores after the read is kept. Returns True when
    this call replaced the record.
    """

    import json as _json

    with SessionLocal() as db:
        row = _select_initial_delivery(db, terminal_id)
        if row is None or not _is_damaged_initial_delivery(row[0], row[1]):
            return False
        return _replace_unchanged_initial_delivery(
            db, terminal_id, row[0], row[1], _json.dumps(delivery)
        )


def list_damaged_initial_delivery_terminal_ids() -> List[str]:
    """Terminals whose initial-delivery outcome is stored but is not an object."""

    with SessionLocal() as db:
        rows = (
            db.query(TerminalModel.id, _INITIAL_DELIVERY_BYTES, _INITIAL_DELIVERY_TYPE)
            .filter(TerminalModel.initial_delivery_json.isnot(None))
            .all()
        )
    return [
        str(terminal_id)
        for terminal_id, raw, stored_as in rows
        if _is_damaged_initial_delivery(raw, stored_as)
    ]


def list_pending_initial_delivery_terminal_ids() -> List[str]:
    """Terminals whose initial message was accepted but never settled.

    After a cao-server restart the deferred task that owned the delivery is
    gone, so these rows can only be settled by the restart sweep. A row is listed
    when ``_decode_initial_delivery`` reads its record as pending, which is also how
    ``update_terminal_initial_delivery`` decides. A damaged record is not listed
    here but by ``list_damaged_initial_delivery_terminal_ids``.
    """

    with SessionLocal() as db:
        rows = (
            db.query(TerminalModel.id, _INITIAL_DELIVERY_BYTES, _INITIAL_DELIVERY_TYPE)
            .filter(TerminalModel.initial_delivery_json.isnot(None))
            .all()
        )
    return [
        str(terminal_id)
        for terminal_id, raw, stored_as in rows
        if _is_pending_initial_delivery(raw, stored_as)
    ]


def update_terminal_deferred_init_external_owner(terminal_id: str, owned: bool) -> bool:
    """Update server-owned deferred-init lifecycle ownership for one terminal."""

    with SessionLocal() as db:
        terminal = db.query(TerminalModel).filter(TerminalModel.id == terminal_id).first()
        if not terminal:
            return False
        terminal.deferred_init_external_owner = bool(owned)
        db.commit()
        return True


def update_terminal_deferred_init_runtime_reclaimed(terminal_id: str, reclaimed: bool) -> bool:
    """Persist whether a retained deferred-init row still owns live runtime resources."""

    with SessionLocal() as db:
        terminal = db.query(TerminalModel).filter(TerminalModel.id == terminal_id).first()
        if not terminal:
            return False
        terminal.deferred_init_runtime_reclaimed = bool(reclaimed)
        db.commit()
        return True


def mark_terminal_identity_verified(terminal_id: str) -> bool:
    """Record that this terminal's Kiro identity check passed (#1074).

    One way only: there is no call that writes False back, because a later
    failure on a verified pane does not make it a different agent. Returns False
    when the row is gone.
    """

    with SessionLocal() as db:
        terminal = db.query(TerminalModel).filter(TerminalModel.id == terminal_id).first()
        if not terminal:
            return False
        terminal.identity_verified = True
        db.commit()
        return True


def get_session_incarnation(session_name: str) -> Optional[str]:
    """Read the durable current pointer, including for an already-deleted session."""

    if not session_name:
        return None
    with SessionLocal() as db:
        incarnation = db.get(SessionIncarnationModel, session_name)
        return str(incarnation.incarnation_id) if incarnation is not None else None


def get_session_incarnations(session_names: List[str]) -> Dict[str, str]:
    """Read current pointers in one query for a fleet listing."""

    names = [name for name in session_names if name]
    if not names:
        return {}
    with SessionLocal() as db:
        return {
            str(row.session_name): str(row.incarnation_id)
            for row in db.query(SessionIncarnationModel)
            .filter(SessionIncarnationModel.session_name.in_(names))
            .all()
        }


def update_terminals_session_incarnation(
    terminal_ids: List[str], incarnation_id: str, *, session_name: Optional[str] = None
) -> bool:
    """Atomically assign one session incarnation to the specified terminal rows.

    Used while the per-session lifecycle lock is held. All requested rows must
    exist and have no conflicting identity. When session_name is supplied, its
    durable pointer is committed atomically with the backfill. A conflicting
    pointer or a row belonging to another session rejects the whole assignment.
    """

    unique_ids = list(dict.fromkeys(str(terminal_id) for terminal_id in terminal_ids))
    if not unique_ids and session_name is None:
        return True
    with SessionLocal() as db:
        terminals = db.query(TerminalModel).filter(TerminalModel.id.in_(unique_ids)).all()
        if len(terminals) != len(unique_ids) or any(
            (terminal.session_incarnation_id not in (None, incarnation_id))
            or (session_name is not None and terminal.tmux_session != session_name)
            for terminal in terminals
        ):
            db.rollback()
            return False
        if session_name is not None:
            current = db.get(SessionIncarnationModel, session_name)
            if current is not None and current.incarnation_id != incarnation_id:
                db.rollback()
                return False
            if current is None:
                db.add(
                    SessionIncarnationModel(
                        session_name=session_name, incarnation_id=incarnation_id
                    )
                )
        for terminal in terminals:
            terminal.session_incarnation_id = str(incarnation_id)
        db.commit()
        return True


def list_pending_deferred_init_external_owner_terminal_ids() -> List[str]:
    """External-owner deferred inits whose background task cannot resume after restart."""

    with SessionLocal() as db:
        rows = (
            db.query(TerminalModel.id)
            .filter(TerminalModel.deferred_init_external_owner.is_(True))
            .all()
        )
        return [str(row[0]) for row in rows]


def count_runtime_allocated_terminals() -> int:
    """Count terminal rows that still represent live/allocated provider runtime."""

    with SessionLocal() as db:
        return int(
            db.query(TerminalModel)
            .filter(TerminalModel.deferred_init_runtime_reclaimed.is_(False))
            .count()
        )


def get_terminal_group(terminal_id: str) -> Optional[List[str]]:
    """Return a terminal's own group array, or None if unset or the terminal doesn't exist."""
    import json as _json

    with SessionLocal() as db:
        terminal = db.query(TerminalModel).filter(TerminalModel.id == terminal_id).first()
        if not terminal or not terminal.group:
            return None
        return cast(List[str], _json.loads(terminal.group))


def list_siblings_by_group_prefix(
    caller_id: str,
    prefix: List[str],
    caller_session: Optional[str] = None,
    cross_session: bool = False,
) -> List[Dict[str, Any]]:
    """Return ``{id, group, metadata}`` for every OTHER terminal sharing ``prefix``.

    ``prefix`` is the caller's own group truncated to the (already-clamped)
    depth — this function does no clamping itself, it only matches. A
    candidate terminal with no group, or a group shorter than ``len(prefix)``,
    is excluded rather than compared partially or raising (#432).

    Session-scoped by default (issue #432 design discussion, tedswinyar +
    klabulan, 2026-07-17/18): ``caller_session`` (the caller's own
    ``tmux_session``) is an implicit, non-bypassable first filter ON TOP of
    the group-prefix match, unless ``cross_session=True`` is explicitly
    passed. Without this, two unrelated CAO sessions that happen to reuse
    the same ``group`` prefix (a naming collision, a copy-pasted template,
    two features that picked the same tenant/project id) would silently
    discover each other -- the same class of "implicitly-scoped state that
    turns out not to be" mistake cited in that discussion's incident
    history. Cross-session discovery is a legitimate use case and stays
    available, just opt-in rather than the unstated default.

    ``group`` is stored JSON-encoded (see ``TerminalModel.group``), so the
    query prefilters with a SQL ``LIKE`` prefix match on that encoding before
    loading/decoding candidate rows in Python (Copilot review, PR #433) —
    without it this scanned and JSON-decoded every grouped terminal on the
    server regardless of how narrow ``prefix`` is. Because ``json.dumps``
    closes each string element in a quote immediately, the encoded prefix
    (full array minus its trailing ``]``) can't false-positive match a
    longer sibling element that merely shares a text prefix (e.g. prefix
    element ``"project_5"`` vs. a sibling group containing ``"project_50"``
    — the sibling's extra ``0`` before its closing ``"`` breaks the SQL
    match). The exact Python-level comparison below is kept regardless, as
    the source of truth — the SQL match only narrows candidates (a prefilter
    defect can only cause a false negative here, i.e. a missed perf win,
    never a false positive / correctness or security regression).

    This SQL-level match assumes the stored ``group`` was encoded with the
    same ``json.dumps`` defaults used below (notably ``ensure_ascii=True``,
    the default) — true today of both write paths (``create_terminal`` and
    ``update_terminal_group``), which both use plain ``json.dumps(group)``.
    If either write path ever changes its encoding, this prefilter must
    change with it.

    A single row with corrupt ``group`` JSON (e.g. hand-edited DB, a future
    write-path bug) is logged and excluded rather than raising and failing
    discovery for every OTHER terminal in the same request (tedswinyar, PR
    #433 review). Corrupt ``metadata`` JSON on an otherwise-matching sibling
    is likewise logged and reported back as ``metadata=None`` -- the sibling
    itself is still real and discoverable, only its metadata is unreadable.
    """
    import json as _json

    depth = len(prefix)
    # Encode the prefix array and drop its trailing ']' so this matches both
    # a sibling group of the same length and a longer one that starts with
    # it, e.g. prefix ["a", "b"] -> '["a", "b"' matches '["a", "b"]' and
    # '["a", "b", "c"]'.
    like_prefix = _json.dumps(prefix)[:-1]
    with SessionLocal() as db:
        query = db.query(TerminalModel).filter(
            TerminalModel.id != caller_id,
            TerminalModel.group.isnot(None),
            TerminalModel.group.startswith(like_prefix, autoescape=True),
        )
        if not cross_session and caller_session is not None:
            query = query.filter(TerminalModel.tmux_session == caller_session)
        rows = query.all()
        siblings = []
        for row in rows:
            try:
                sibling_group = _json.loads(row.group)
                if not isinstance(sibling_group, list):
                    raise ValueError(f"decoded to {type(sibling_group).__name__}, expected list")
            except (TypeError, ValueError) as e:
                logger.warning(
                    "list_siblings_by_group_prefix: skipping terminal %s -- "
                    "corrupt group JSON (%s)",
                    row.id,
                    e,
                )
                continue
            if len(sibling_group) < depth:
                continue
            if sibling_group[:depth] == prefix:
                metadata = None
                if row.metadata_json:
                    try:
                        metadata = _json.loads(row.metadata_json)
                    except (TypeError, ValueError) as e:
                        logger.warning(
                            "list_siblings_by_group_prefix: terminal %s has "
                            "corrupt metadata JSON (%s); returning it with "
                            "metadata=None",
                            row.id,
                            e,
                        )
                siblings.append(
                    {
                        "id": row.id,
                        "group": sibling_group,
                        "metadata": metadata,
                    }
                )
        return siblings


def list_terminals_by_session(tmux_session: str) -> List[Dict[str, Any]]:
    """List a tmux session's terminals, oldest first.

    **Index 0 is the session's oldest surviving terminal -- normally its
    conductor.** That is a contract, not an accident of the query plan:
    ``flow_service`` decides whether to kill a session by whether index 0 is
    busy, ``cao session status``/``list`` label index 0 as the Conductor over
    HTTP, and ``session_service`` derives a session's reported profile and
    directory from the earliest terminal that HAS either (#497) -- a first-match
    scan rather than a bare index, so a conductor row with both fields NULL
    still cedes ownership to a worker. Callers should cite this docstring rather
    than restate the rule.

    Ordered by ``rowid``, which is insertion order, and normally creation order:
    every row is written at one site (``db_create_terminal``, called from
    ``terminal_service.create_terminal``), and a worker's row cannot precede its
    conductor's because the MCP handoff either resolves a caller that already
    has a row (``GET /terminals/{caller_id}``, which raises if the id is stale)
    or, when it is running outside a CAO terminal, records no caller at all and
    starts a NEW session in which the worker is itself the conductor. Reuse
    after deletion does not reorder surviving rows -- see ``TerminalModel`` for
    the mechanism and its limits.

    Two known gaps, both pre-existing and neither introduced here:

    * ``session_lifecycle_lock`` serialises creation against teardown, but it is
      a ``threading.Lock`` and therefore per-PROCESS. ``cao schedule run`` calls
      ``execute_flow`` in the CLI process, and ``flow_service`` does not take the
      lock at all, so its kill-and-recreate is not serialised against cao-server.
      A worker insert landing inside that window can take index 0.
    * Index 0 is the oldest SURVIVING row, which is not the conductor once the
      conductor's own row is gone -- ``DELETE /terminals/{id}`` has no guard, the
      MCP tool exposes it, and ghost-terminal cleanup deletes rows while the
      session lives on.

    Both mean consumers should treat index 0 as best-effort, which is what
    ``_enrich_session_ownership`` already does. The ordering is what makes it
    *predictable*; it does not make it an identity.

    This ORDER BY does not change what this function returned before it was
    added -- an unordered scan of a rowid table already yielded rowid order.
    It states the order instead of inheriting it, so an index added later
    cannot quietly change which terminal is the conductor.
    """
    with SessionLocal() as db:
        terminal_query = (
            db.query(TerminalModel)
            .filter(TerminalModel.tmux_session == tmux_session)
            .order_by(literal_column("terminals.rowid"))
        )
        terminals_kept = _with_kept_until(terminal_query)
        ephemeral_ids = _ephemeral_terminal_ids(db, terminal_query)
        return [
            {
                "id": t.id,
                "tmux_session": t.tmux_session,
                "tmux_window": t.tmux_window,
                "provider": t.provider,
                "agent_profile": t.agent_profile,
                "description": t.description,
                "model": t.model,
                "model_honored": t.model_honored,
                "ephemeral": str(t.id) in ephemeral_ids,
                "working_directory": t.working_directory,
                "engine": t.engine or ("v2" if t.provider == "kiro_cli" else None),
                "deferred_init_failure": (
                    _json.loads(t.deferred_init_failure_json)
                    if isinstance(t.deferred_init_failure_json, str)
                    and t.deferred_init_failure_json
                    else None
                ),
                "deferred_init_external_owner": bool(t.deferred_init_external_owner),
                "deferred_init_runtime_reclaimed": bool(t.deferred_init_runtime_reclaimed),
                "session_incarnation_id": t.session_incarnation_id,
                # As stored, None included (#1131), read from the row already
                # fetched here: no extra query per terminal.
                "identity_verified": t.identity_verified,
                "launch_uid": t.launch_uid,
                # #1225: end of the keep window for a kept child, else None.
                "kept_until": kept_until,
                "last_active": t.last_active,
            }
            for t, kept_until in terminals_kept
        ]


def update_last_active(terminal_id: str) -> bool:
    """Update last active timestamp."""
    with SessionLocal() as db:
        terminal = db.query(TerminalModel).filter(TerminalModel.id == terminal_id).first()
        if terminal:
            terminal.last_active = _utcnow()
            db.commit()
            return True
        return False


def update_terminal_shell_command(terminal_id: str, shell_command: str) -> bool:
    """Update the shell_command baseline for a terminal."""
    with SessionLocal() as db:
        terminal = db.query(TerminalModel).filter(TerminalModel.id == terminal_id).first()
        if terminal:
            terminal.shell_command = shell_command
            db.commit()
            return True
        return False


def update_terminal_provider_variant(terminal_id: str, provider_variant: str) -> bool:
    """Persist a resolved provider runtime variant for restart reconstruction."""

    with SessionLocal() as db:
        terminal = db.query(TerminalModel).filter(TerminalModel.id == terminal_id).first()
        if terminal:
            terminal.provider_variant = provider_variant
            db.commit()
            return True
        return False


def list_terminals_in_sessions(tmux_sessions: List[str]) -> List[Dict[str, Any]]:
    """List terminals for several tmux sessions in one query.

    Exists so ``list_sessions`` can enrich N sessions without N queries (issue
    #629) while still reading only the rows it will use. ``list_all_terminals``
    would also collapse the query count, but its cost scales with the whole
    table — including rows for sessions tmux no longer reports, which accumulate
    because ``cleanup_service.cleanup_old_data`` only runs at server startup, so
    a long-uptime server never sweeps them. Bounding the read by the live
    session names keeps the cost proportional to the workload instead of to the
    leak.

    Ordered by ``rowid``, identically to ``list_terminals_by_session`` -- see
    that function for the index-0-is-the-conductor contract and why rowid
    expresses creation order. The two MUST order the same way: the caller picks
    a session's "first known terminal", so the pick is order-sensitive, and an
    ordered batched read beside an unordered per-session read is what let this
    function silently disagree with the one it replaced.

    The ORDER BY is not decoration. Without it the order is whatever the engine
    plans: today every plan is a rowid scan (there is no index on
    ``tmux_session``), but adding one -- the obvious reaction to a slow
    per-session lookup -- reorders the probe. Measured, a plain ASC index on
    ``(tmux_session, id)`` makes an unordered read return a worker ahead of the
    session creator; ordering here is what keeps the conductor first.

    Ordering by ``id`` would NOT do that: ``id`` is ``uuid4().hex[:8]``
    (utils/terminal.generate_terminal_id), so it makes the conductor a
    deterministic *random* terminal, and a session whose creator happens to sort
    above one of its own workers advertises the worker's profile and directory as
    the session's.

    Returns an empty list without querying when given no session names.
    """
    if not tmux_sessions:
        return []
    with SessionLocal() as db:
        terminal_query = (
            db.query(TerminalModel)
            .filter(TerminalModel.tmux_session.in_(tmux_sessions))
            .order_by(literal_column("terminals.rowid"))
        )
        terminals_kept = _with_kept_until(terminal_query)
        ephemeral_ids = _ephemeral_terminal_ids(db, terminal_query)
        return [
            {
                "id": t.id,
                "tmux_session": t.tmux_session,
                "tmux_window": t.tmux_window,
                "provider": t.provider,
                "agent_profile": t.agent_profile,
                "description": t.description,
                "model": t.model,
                "model_honored": t.model_honored,
                "ephemeral": str(t.id) in ephemeral_ids,
                "working_directory": t.working_directory,
                "engine": t.engine or ("v2" if t.provider == "kiro_cli" else None),
                "deferred_init_failure": (
                    _json.loads(t.deferred_init_failure_json)
                    if isinstance(t.deferred_init_failure_json, str)
                    and t.deferred_init_failure_json
                    else None
                ),
                "deferred_init_external_owner": bool(t.deferred_init_external_owner),
                "deferred_init_runtime_reclaimed": bool(t.deferred_init_runtime_reclaimed),
                "session_incarnation_id": t.session_incarnation_id,
                # As stored, None included (#1131), read from the row already
                # fetched here: no extra query per terminal.
                "identity_verified": t.identity_verified,
                "launch_uid": t.launch_uid,
                # #1225: end of the keep window for a kept child, else None.
                "kept_until": kept_until,
                "last_active": t.last_active,
            }
            for t, kept_until in terminals_kept
        ]


def list_all_terminals() -> List[Dict[str, Any]]:
    """List all terminals."""
    with SessionLocal() as db:
        terminal_query = db.query(TerminalModel)
        terminals_kept = _with_kept_until(terminal_query)
        ephemeral_ids = _ephemeral_terminal_ids(db, terminal_query)
        return [
            {
                "id": t.id,
                "tmux_session": t.tmux_session,
                "tmux_window": t.tmux_window,
                "provider": t.provider,
                "agent_profile": t.agent_profile,
                "description": t.description,
                "model": t.model,
                "model_honored": t.model_honored,
                "ephemeral": str(t.id) in ephemeral_ids,
                "working_directory": t.working_directory,
                "engine": t.engine or ("v2" if t.provider == "kiro_cli" else None),
                "deferred_init_failure": (
                    _json.loads(t.deferred_init_failure_json)
                    if isinstance(t.deferred_init_failure_json, str)
                    and t.deferred_init_failure_json
                    else None
                ),
                "deferred_init_external_owner": bool(t.deferred_init_external_owner),
                "deferred_init_runtime_reclaimed": bool(t.deferred_init_runtime_reclaimed),
                "session_incarnation_id": t.session_incarnation_id,
                # As stored, None included (#1131), read from the row already
                # fetched here: no extra query per terminal.
                "identity_verified": t.identity_verified,
                "launch_uid": t.launch_uid,
                # #1225: end of the keep window for a kept child, else None.
                "kept_until": kept_until,
                "last_active": t.last_active,
            }
            for t, kept_until in terminals_kept
        ]


def list_pending_receiver_ids_by_provider(provider: str) -> List[str]:
    """List receiver terminal IDs with pending messages for a specific provider."""
    with SessionLocal() as db:
        rows = (
            db.query(InboxModel.receiver_id)
            .join(TerminalModel, TerminalModel.id == InboxModel.receiver_id)
            .filter(
                TerminalModel.provider == provider,
                InboxModel.status == MessageStatus.PENDING.value,
            )
            .distinct()
            .all()
        )
        return [row[0] for row in rows]


def list_pending_receiver_ids_older_than(min_age_seconds: int) -> List[str]:
    """List receiver terminal IDs whose messages have been PENDING too long.

    Returns the distinct receivers of any message still PENDING for longer than
    ``min_age_seconds``. Used by the inbox reconciliation sweep to find messages
    the immediate and watchdog delivery paths missed, without competing with
    them for freshly queued ones (issue #131).

    The join on ``terminals`` drops messages whose receiver terminal no longer
    exists, so the sweep does not keep retrying deliveries to deleted agents.

    ``created_at`` is stored in UTC, so the cutoff uses the same clock.
    """
    cutoff = _utcnow() - timedelta(seconds=min_age_seconds)
    with SessionLocal() as db:
        rows = (
            db.query(InboxModel.receiver_id)
            .join(TerminalModel, TerminalModel.id == InboxModel.receiver_id)
            .filter(
                InboxModel.status == MessageStatus.PENDING.value,
                InboxModel.created_at < cutoff,
            )
            .distinct()
            .all()
        )
        return [row[0] for row in rows]


def fail_orphaned_pending_messages(min_age_seconds: int) -> List[str]:
    """Fail PENDING messages whose receiver terminal row is gone (#708).

    The counterpart to the join in ``list_pending_receiver_ids_older_than``:
    that join drops these rows so the sweep does not retry deliveries to
    deleted agents, which leaves them claiming PENDING forever with no log
    line, no state change, and nothing to tell them apart from a message that
    is about to be delivered. They are not pending -- they are undeliverable,
    and this says so.

    ``create_inbox_message`` rejects an unknown receiver, and delivery requires
    a row that ``list_pending_receiver_ids_older_than`` can join to, so a
    missing receiver row makes the message undeliverable by every path
    regardless of why the row is gone -- this does not depend on row deletion
    being race-free. The same ``min_age_seconds`` grace window as the sweep
    still applies.

    Returns the ids of the messages that were failed, for logging.
    """
    cutoff = _utcnow() - timedelta(seconds=min_age_seconds)
    with SessionLocal() as db:
        orphaned = (
            db.query(InboxModel)
            .outerjoin(TerminalModel, TerminalModel.id == InboxModel.receiver_id)
            .filter(
                InboxModel.status == MessageStatus.PENDING.value,
                InboxModel.created_at < cutoff,
                TerminalModel.id.is_(None),
            )
            .all()
        )
        failed_ids = []
        for message in orphaned:
            message.status = MessageStatus.FAILED.value
            failed_ids.append(str(message.id))
        if failed_ids:
            db.commit()
            for message in orphaned:
                _event(
                    "message.failed",
                    subject_type="message",
                    subject_id=str(message.id),
                    payload={
                        "inbox_id": message.id,
                        "attempts": int(message.delivery_attempts or 0),
                        "error_kind": "orphaned_receiver",
                        "final": True,
                    },
                )
        return failed_ids


def _finalize_launch_records_best_effort(
    launch_uids: Mapping[str, Optional[str]], end_reason: str
) -> None:
    """Defense in depth around ``finalize_launch_records`` (issue #1082).

    ``finalize_launch_records`` already swallows its own exceptions; this
    second layer additionally protects every teardown caller below from a bad
    ``end_reason``/``launch_uids`` value raising before that function's own
    try/except is even reached -- same double-wrap convention as
    ``_bind_decision_launch`` around ``bind_launch``.
    """
    try:
        finalize_launch_records(list(launch_uids), end_reason, launch_uids)
    except Exception as e:
        logger.warning(f"Launch record finalize failed for {list(launch_uids)}: {e}")


def _delete_terminal_rows(
    db: Session,
    terminal_ids: Collection[str],
    only_launch: Optional[str] = None,
    only_session: Optional[str] = None,
) -> Dict[str, Optional[str]]:
    """Delete these rows. Returns the ``launch_uid`` of each row THIS call deleted, by id.

    The delete names the ``launch_uid`` that was read, so the returned one is always that
    of the deleted row: a row that another create wrote under the same id in between stays.
    ``only_launch`` and ``only_session`` delete nothing but a row of that launch or session.
    """
    removed: Dict[str, Optional[str]] = {}
    for terminal_id in terminal_ids:
        conditions = [TerminalModel.id == terminal_id]
        if only_session is not None:
            conditions.append(TerminalModel.tmux_session == only_session)
        row = db.query(TerminalModel.launch_uid).filter(*conditions).first()
        if row is None or only_launch not in (None, row[0]):
            continue
        if (
            db.query(TerminalModel)
            .filter(*conditions, TerminalModel.launch_uid.is_not_distinct_from(row[0]))
            .delete(synchronize_session=False)
        ):
            removed[terminal_id] = row[0]
    return removed


def _delete_kept_rows(db: Any, terminal_ids: List[str]) -> None:
    """Drop the keep marks of terminals deleted in the caller's transaction (#1225)."""
    if terminal_ids:
        db.query(KeptTerminalModel).filter(
            KeptTerminalModel.terminal_id.in_(list(terminal_ids))
        ).delete(synchronize_session=False)


def _release_tasks_best_effort(terminal_ids: List[str]) -> None:
    """Release linked tasks after the terminal deletion has committed."""
    if not terminal_ids:
        return
    try:
        from cli_agent_orchestrator.services.settings_service import is_tasks_enabled

        if not is_tasks_enabled():
            return
    except Exception as exc:
        logger.warning("Task release setting check failed: %s", type(exc).__name__)
        return
    for terminal_id in terminal_ids:
        try:
            from cli_agent_orchestrator.services.task_service import terminal_ended

            terminal_ended(terminal_id)
        except Exception as exc:
            logger.warning(
                "Task release failed for terminal %s: %s", terminal_id, type(exc).__name__
            )
    try:
        # Best effort: a refresh hint never fails teardown. The backlog timer stays the guarantee.
        from cli_agent_orchestrator.services.backlog import refresh as backlog_refresh

        backlog_refresh.hint()
    except Exception as exc:
        logger.debug("Backlog refresh hint failed: %s", type(exc).__name__)


def mark_terminal_kept(
    terminal_id: str,
    session_name: str,
    *,
    kept_until: datetime,
    reason: str,
    evict: Sequence[str] = (),
) -> Optional[KeptMark]:
    """Record ``terminal_id`` as kept until ``kept_until`` (#1225).

    ``evict`` names kept terminals whose marks are removed in the SAME
    transaction, so a session at its cap never shows one keep more than allowed,
    not even between two commits. Only marks that exist are removed, and only those
    are reported in ``KeptMark.evicted``; ``terminal_id`` itself is never evicted.

    Returns None, writing nothing (and evicting nothing), when the terminal row no
    longer exists: a child deleted between its keep decision and this write must
    not leave a mark behind or cost another child its keep. An existing mark is
    left as it is (the first keep wins) and nothing is evicted.
    """
    if reason not in KEEP_REASONS:
        raise ValueError(f"unknown keep reason {reason!r}")
    with SessionLocal() as db:
        if not db.query(TerminalModel.id).filter(TerminalModel.id == terminal_id).first():
            return None
        existing = db.get(KeptTerminalModel, terminal_id)
        if existing is not None:
            return KeptMark(False, cast(datetime, as_utc(existing.kept_until)), ())
        removed = tuple(
            tid
            for tid in dict.fromkeys(evict)
            if tid != terminal_id and db.get(KeptTerminalModel, tid) is not None
        )
        _delete_kept_rows(db, list(removed))
        db.add(
            KeptTerminalModel(
                terminal_id=terminal_id,
                session_name=session_name,
                kept_at=_utcnow(),
                kept_until=kept_until,
                reason=reason,
            )
        )
        db.commit()
        return KeptMark(True, kept_until, removed)


def unmark_terminal_kept(terminal_id: str) -> bool:
    """Remove a keep mark without touching the terminal. True when one was removed."""
    with SessionLocal() as db:
        removed = (
            db.query(KeptTerminalModel)
            .filter(KeptTerminalModel.terminal_id == terminal_id)
            .delete(synchronize_session=False)
        )
        db.commit()
    return removed > 0


def get_kept_terminal(terminal_id: str) -> Optional[Dict[str, Any]]:
    """The keep mark of one terminal, or None."""
    with SessionLocal() as db:
        row = db.get(KeptTerminalModel, terminal_id)
        return _kept_row_dict(row) if row is not None else None


def list_kept_terminals(session_name: Optional[str] = None) -> List[Dict[str, Any]]:
    """Keep marks, oldest keep first, optionally for one session."""
    with SessionLocal() as db:
        query = db.query(KeptTerminalModel)
        if session_name is not None:
            query = query.filter(KeptTerminalModel.session_name == session_name)
        rows = query.order_by(KeptTerminalModel.kept_at, KeptTerminalModel.terminal_id).all()
        return [_kept_row_dict(row) for row in rows]


def extend_kept_until(terminal_id: str, kept_until: datetime) -> bool:
    """Move a kept terminal's window end to ``kept_until``. False when not kept."""
    with SessionLocal() as db:
        row = db.get(KeptTerminalModel, terminal_id)
        if row is None:
            return False
        row.kept_until = kept_until
        db.commit()
        return True


def delete_orphan_kept_rows() -> int:
    """Drop keep marks whose terminal row is gone. Returns how many."""
    with SessionLocal() as db:
        live = db.query(TerminalModel.id)
        removed = (
            db.query(KeptTerminalModel)
            .filter(~KeptTerminalModel.terminal_id.in_(live))
            .delete(synchronize_session=False)
        )
        db.commit()
    return removed


def _kept_row_dict(row: Any) -> Dict[str, Any]:
    return {
        "terminal_id": row.terminal_id,
        "session_name": row.session_name,
        "kept_at": as_utc(row.kept_at),
        "kept_until": as_utc(row.kept_until),
        "reason": row.reason,
    }


def delete_terminal(terminal_id: str, *, end_reason: str, launch_uid: Optional[str] = None) -> bool:
    """Delete terminal metadata.

    With ``launch_uid``, only while the row still belongs to that launch: the rollback
    of a failed create must not remove a later terminal that got the same id.

    Finalizes the launch record of the deleted row (issue #1082) with ``end_reason``
    (one of ``LAUNCH_END_REASONS``) AFTER the delete commits, in a separate
    transaction, so a finalize failure can never roll back or block the
    teardown itself.
    """
    with SessionLocal() as db:
        removed = _delete_terminal_rows(db, [terminal_id], launch_uid)
        if removed or launch_uid is None:
            _delete_kept_rows(db, [terminal_id])
        db.commit()
    if removed:
        _finalize_launch_records_best_effort(removed, end_reason)
        _release_tasks_best_effort([terminal_id])
        _event(
            "terminal.ended",
            subject_type="terminal",
            subject_id=terminal_id,
            payload={"reason": end_reason},
        )
    return bool(removed)


def delete_terminals_by_session(tmux_session: str, *, end_reason: str) -> int:
    """Delete all terminals in a session.

    Finalizes each deleted terminal's launch record (issue #1082); see
    ``delete_terminal`` for why that runs after commit, in its own transaction.
    A defensive path: nothing in ``src/`` calls it today (session teardown
    uses ``delete_terminal_row`` and ``delete_terminals_by_ids``), but the
    name is still exported for older integrations, so it keeps finalizing.
    """
    with SessionLocal() as db:
        ids = [
            row[0]
            for row in db.query(TerminalModel.id)
            .filter(TerminalModel.tmux_session == tmux_session)
            .all()
        ]
        removed = _delete_terminal_rows(db, ids, only_session=tmux_session)
        ids = list(removed)
        _delete_kept_rows(db, ids)
        db.commit()
    if ids:
        from cli_agent_orchestrator.services.event_store import emit, maybe_emit_session_ended

        for terminal_id in ids:
            emit(
                "terminal.ended",
                subject_type="terminal",
                subject_id=terminal_id,
                payload={"reason": end_reason},
            )
        maybe_emit_session_ended(tmux_session, existed=True)
        _finalize_launch_records_best_effort(removed, end_reason)
        _release_tasks_best_effort(ids)
    return len(removed)


def delete_terminals_by_ids(terminal_ids: List[str], *, end_reason: str) -> int:
    """Delete specific terminal rows by id. Returns the number deleted.

    Unlike ``delete_terminals_by_session`` (which deletes EVERY row for a
    session name), this deletes only the given ids. Session teardown uses it to
    scope its reconciliation sweep to the incarnation it started tearing down,
    so a concurrent same-name recreate — whose rows carry freshly generated ids
    — is never swept (#498).

    Finalizes the launch record (issue #1082) of each id whose row THIS call
    deleted, the same rule as ``delete_terminal``: an id whose row another
    teardown already removed has been finalized by that teardown, and stamping
    it again could close an older launch left open under the same id. Each id
    is deleted on its own so its row count says who deleted it; see
    ``delete_terminal`` for why the finalize runs after commit.

    Every delegation edge still open on one of the ids, in either direction, is
    closed as worker_ended in the same commit, without a notice, as
    ``terminal_service.delete_terminal_row`` does for a single row: an edge left
    open would stay armed with no terminal behind it and be re-evaluated by
    every sweep. Like there, this covers ids whose row another owner deleted.
    """
    if not terminal_ids:
        return 0
    ids = list(dict.fromkeys(terminal_ids))
    with SessionLocal() as db:
        session_names = [
            row[0]
            for row in db.query(TerminalModel.tmux_session)
            .filter(TerminalModel.id.in_(ids))
            .distinct()
            .all()
        ]
        closed_edge_ids = [
            row[0]
            for row in db.query(DelegationEdgeModel.id)
            .filter(
                DelegationEdgeModel.state == EdgeState.OPEN.value,
                or_(DelegationEdgeModel.worker_id.in_(ids), DelegationEdgeModel.caller_id.in_(ids)),
            )
            .all()
        ]
        removed = _delete_terminal_rows(db, ids)
        deleted_ids = list(removed)
        _delete_kept_rows(db, deleted_ids)
        db.query(DelegationEdgeModel).filter(
            DelegationEdgeModel.state == EdgeState.OPEN.value,
            or_(DelegationEdgeModel.worker_id.in_(ids), DelegationEdgeModel.caller_id.in_(ids)),
        ).update(
            {
                DelegationEdgeModel.state: EdgeState.WORKER_ENDED.value,
                DelegationEdgeModel.closed_at: _utcnow(),
            },
            synchronize_session=False,
        )
        db.commit()
    for edge_id in closed_edge_ids:
        _closed_event(edge_id, EdgeState.WORKER_ENDED)
    if deleted_ids:
        from cli_agent_orchestrator.services.event_store import emit, maybe_emit_session_ended

        for terminal_id in deleted_ids:
            emit(
                "terminal.ended",
                subject_type="terminal",
                subject_id=terminal_id,
                payload={"reason": end_reason},
            )
        for session_name in session_names:
            maybe_emit_session_ended(session_name, existed=True)
    if deleted_ids:
        _finalize_launch_records_best_effort(removed, end_reason)
        _release_tasks_best_effort(deleted_ids)
    return len(deleted_ids)


def create_inbox_message(
    sender_id: str,
    receiver_id: str,
    message: str,
    *,
    is_system_notice: bool = False,
    orchestration_type: Optional[str] = None,
) -> InboxMessage:
    """Create inbox message with status=MessageStatus.PENDING.

    ``is_system_notice`` marks a notice CAO queues itself, so a failure of that
    notice is never reported back as a failure (see ``handle_messages_failed``).
    Only server code sets it; the inbox POST never does.

    Raises:
        ValueError: If the receiver terminal does not exist.
    """
    with SessionLocal() as db:
        if not db.query(TerminalModel).filter(TerminalModel.id == receiver_id).first():
            raise ValueError(f"Terminal '{receiver_id}' not found")
        from cli_agent_orchestrator.services.settings_service import is_memory_receipt_enabled

        if is_memory_receipt_enabled():
            from cli_agent_orchestrator.services.memory_gateway import remote_memory_url
            from cli_agent_orchestrator.services.memory_write_receipt import (
                append_receipt_block,
                append_unavailable,
                neutralize_receipt_delimiters,
                receipt_with_watermark_in_session,
            )

            message = neutralize_receipt_delimiters(message)
            edge = (
                db.query(DelegationEdgeModel)
                .filter(
                    DelegationEdgeModel.worker_id == sender_id,
                    DelegationEdgeModel.caller_id == receiver_id,
                    DelegationEdgeModel.state == EdgeState.OPEN.value,
                    DelegationEdgeModel.source == EdgeSource.ASSIGN.value,
                )
                .first()
            )
            worker = db.query(TerminalModel).filter(TerminalModel.id == sender_id).first()
            if (
                not is_system_notice
                and edge is not None
                and worker is not None
                and worker.caller_id == receiver_id
            ):
                try:
                    if edge.reply_message_id is not None:
                        edge.receipt_after_id = -1
                        message = append_unavailable(message)
                    elif remote_memory_url() or edge.receipt_after_id < 0:
                        message = append_unavailable(message)
                    else:
                        receipt, last_id = receipt_with_watermark_in_session(
                            db, sender_id, edge.receipt_after_id
                        )
                        message = append_receipt_block(message, receipt)
                        edge.receipt_after_id = last_id
                except Exception as exc:
                    db.rollback()
                    logger.warning(
                        "Memory receipt decoration unavailable for terminal %s: %s",
                        sender_id,
                        type(exc).__name__,
                    )
                    message = append_unavailable(message)
        inbox_msg = InboxModel(
            sender_id=sender_id,
            receiver_id=receiver_id,
            message=message,
            status=MessageStatus.PENDING.value,
            is_system_notice=1 if is_system_notice else 0,
        )
        db.add(inbox_msg)
        db.commit()
        db.refresh(inbox_msg)
        _queued_event(inbox_msg.id, sender_id, receiver_id, message, orchestration_type)
        return InboxMessage(
            id=inbox_msg.id,
            sender_id=inbox_msg.sender_id,
            receiver_id=inbox_msg.receiver_id,
            message=inbox_msg.message,
            status=MessageStatus(inbox_msg.status),
            created_at=inbox_msg.created_at,
            delivery_attempts=inbox_msg.delivery_attempts or 0,
            last_error=inbox_msg.last_error,
            is_system_notice=bool(inbox_msg.is_system_notice),
        )


def get_pending_inbox_counts(receiver_ids: List[str]) -> Dict[str, int]:
    """Count pending messages grouped by the requested receivers."""
    return {
        receiver_id: count
        for receiver_id, (count, _) in get_pending_inbox_summaries(receiver_ids).items()
    }


def get_pending_inbox_summaries(
    receiver_ids: List[str],
) -> Dict[str, Tuple[int, Optional[datetime]]]:
    """Return each pending count and the oldest creation time in one query."""
    if not receiver_ids:
        return {}

    with SessionLocal() as db:
        summaries = (
            db.query(
                InboxModel.receiver_id,
                func.count(InboxModel.id),
                func.min(InboxModel.created_at, type_=String),
                func.count(InboxModel.created_at),
            )
            .filter(
                InboxModel.status == MessageStatus.PENDING.value,
                InboxModel.receiver_id.in_(receiver_ids),
            )
            .group_by(InboxModel.receiver_id)
            .all()
        )
    result = {}
    for receiver_id, count, oldest, dated_count in summaries:
        oldest_at = None
        if count == dated_count and isinstance(oldest, str):
            try:
                oldest_at = as_utc(datetime.fromisoformat(oldest))
            except ValueError:
                pass
        result[receiver_id] = (int(count), oldest_at)
    return result


def _inbox_message_from_row(row: InboxModel) -> InboxMessage:
    return InboxMessage(
        id=row.id,
        sender_id=row.sender_id,
        receiver_id=row.receiver_id,
        message=row.message,
        status=MessageStatus(row.status),
        created_at=row.created_at,
        delivery_attempts=row.delivery_attempts or 0,
        last_error=row.last_error,
        is_system_notice=bool(row.is_system_notice),
    )


def get_pending_messages(receiver_id: str, limit: int = 1) -> List[InboxMessage]:
    """Get pending messages ordered by created_at ASC (oldest first)."""
    return get_inbox_messages(receiver_id, limit=limit, status=MessageStatus.PENDING)


def get_inbox_messages(
    receiver_id: str,
    limit: int = 10,
    status: Optional[MessageStatus] = None,
    sender_id: Optional[str] = None,
    newest_first: bool = False,
    after_id: Optional[int] = None,
) -> List[InboxMessage]:
    """Get inbox messages with optional status and sender filters.

    Ordered by created_at ascending (oldest first) unless ``newest_first`` is set.
    ``limit`` is applied after ordering. The defaults match historical callers,
    including ``get_pending_messages``.

    Args:
        receiver_id: Terminal ID to get messages for
        limit: Maximum number of messages to return (default: 10)
        status: Optional filter by message status (None = all statuses)
        sender_id: Optional filter by sender id (None = all senders)
        newest_first: When True, order by created_at descending so ``limit``
            keeps the newest messages. Defaults to False.
        after_id: Only messages with a higher id. Oldest-first results are then
            ordered by id, so the last id returned is a cursor that skips none.

    Returns:
        List of inbox messages ordered by creation time, or by id (see ``after_id``)
    """
    with SessionLocal() as db:
        query = db.query(InboxModel).filter(InboxModel.receiver_id == receiver_id)

        if status is not None:
            query = query.filter(InboxModel.status == status.value)

        if sender_id is not None:
            query = query.filter(InboxModel.sender_id == sender_id)

        order = InboxModel.created_at.desc() if newest_first else InboxModel.created_at.asc()
        if after_id is not None:
            query = query.filter(InboxModel.id > after_id)
            if not newest_first:
                order = InboxModel.id.asc()
        messages = query.order_by(order).limit(limit).all()

        return [_inbox_message_from_row(msg) for msg in messages]


def mark_messages_read(receiver_id: str, message_ids: List[int]) -> List[InboxMessage]:
    """Mark ``receiver_id``'s own PENDING messages as read; return the ones this call marked.

    A marked message becomes DELIVERED, the status every settling rule looks
    for, so no delivery types it. The update is conditional, so a message that
    a delivery has claimed, or that is not the receiver's, is left alone. The
    waits that the marked messages opened start in the same commit, as for a
    typed message (``mark_message_edges_delivered``): nothing starts them later.
    """
    with SessionLocal() as db:
        marked = [
            message_id
            for message_id in message_ids
            if db.query(InboxModel)
            .filter(
                InboxModel.id == message_id,
                InboxModel.receiver_id == receiver_id,
                InboxModel.status == MessageStatus.PENDING.value,
            )
            .update({InboxModel.status: MessageStatus.DELIVERED.value}, synchronize_session=False)
        ]
        _arm_message_edges(db, marked)
        rows = db.query(InboxModel).filter(InboxModel.id.in_(marked)).order_by(InboxModel.id)
        messages = [_inbox_message_from_row(row) for row in rows]
        db.commit()
        return messages


def record_project_alias(project_id: str, alias: str, kind: str) -> None:
    """Idempotently record a project_id ↔ alias mapping (Phase 2.5 U6).

    Used opportunistically by ``resolve_project_id`` to track historical
    cwd-hash and git-remote-url aliases for a canonical project_id. Best-effort
    only — DB errors are swallowed so identity resolution is never blocked.
    """
    if not project_id or not alias or project_id == alias:
        return
    try:
        with SessionLocal() as db:
            # Upsert by alias (the primary key). If the same alias was already
            # mapped — e.g. recorded against an override id, then re-resolved
            # via git remote — repoint it to the current canonical project_id
            # so reverse lookups stay deterministic instead of duplicating.
            existing = db.query(ProjectAliasModel).filter(ProjectAliasModel.alias == alias).first()
            if existing is None:
                db.add(ProjectAliasModel(project_id=project_id, alias=alias, kind=kind))
                db.commit()
            elif existing.project_id != project_id or existing.kind != kind:
                existing.project_id = project_id
                existing.kind = kind
                db.commit()
    except Exception as e:
        logger.debug(f"record_project_alias failed (non-fatal): {e}")


class ProjectAliasLookupUnavailableError(RuntimeError):
    """Raised when a required project-alias lookup cannot reach the database."""


def get_project_id_by_alias(alias: str, *, fail_closed: bool = False) -> Optional[str]:
    """Return the canonical ``project_id`` for an alias, or None if unknown.

    Callers that enforce a vault boundary can request ``fail_closed`` so a
    database outage cannot be mistaken for an unrecognized alias.
    """
    if not alias:
        return None
    try:
        with SessionLocal() as db:
            row = db.query(ProjectAliasModel).filter(ProjectAliasModel.alias == alias).first()
            return cast(Optional[str], row.project_id) if row else None
    except Exception as e:
        if fail_closed:
            raise ProjectAliasLookupUnavailableError(str(e)) from e
        logger.debug(f"get_project_id_by_alias failed (non-fatal): {e}")
        return None


def list_aliases_for_project(project_id: str) -> List[Dict[str, Any]]:
    """List all aliases recorded for a canonical ``project_id``."""
    if not project_id:
        return []
    try:
        with SessionLocal() as db:
            rows = (
                db.query(ProjectAliasModel).filter(ProjectAliasModel.project_id == project_id).all()
            )
            return [{"project_id": r.project_id, "alias": r.alias, "kind": r.kind} for r in rows]
    except Exception as e:
        logger.debug(f"list_aliases_for_project failed (non-fatal): {e}")
        return []


# ---------------------------------------------------------------------------
# Handoff result durability helpers (issue #447)
# ---------------------------------------------------------------------------


def upsert_handoff_result(
    job_id: str,
    state: str,
    *,
    terminal_id: Optional[str] = None,
    last_message: Optional[str] = None,
    error_message: Optional[str] = None,
    memory_written: Optional[List[Dict[str, str]]] = None,
    memory_receipt_error: Optional[str] = None,
) -> None:
    """Create or update the durable record for a handoff step (issue #447).

    Called from three places, NOT two, and only one of them is the handler:

    1. ``api.main.run_step``, at request start — ``state="running"``.
    2. ``services.agent_step.run_agent_step``, between result extraction and
       terminal teardown — ``state="completed"``. NOT the handler after
       ``run_agent_step`` returns: by then the terminal holding the only other
       copy of the result is already gone.
    3. ``api.main.run_step``'s failure arms — ``state="error"``. The handler owns
       these because only it can distinguish the exception types.

    Together, 2 and 3 make the result retrievable via
    ``GET /handoff-results/{job_id}`` even if the transport closes before the
    response arrives.

    Idempotent per key: a second call for the same ``job_id`` updates the existing
    row. That is last-write-wins bookkeeping, NOT execution deduplication -- there
    is no mechanism by which a concurrent or retried call observes ``"running"``
    and waits; a second call with the same key runs a second step.
    """
    now = _utcnow()
    with SessionLocal() as db:
        row = db.query(HandoffResultModel).filter(HandoffResultModel.job_id == job_id).first()
        if row is None:
            row = HandoffResultModel(
                job_id=job_id,
                state=state,
                terminal_id=terminal_id,
                last_message=last_message,
                error_message=error_message,
                memory_written=_json.dumps(memory_written) if memory_written is not None else None,
                memory_receipt_error=memory_receipt_error,
                created_at=now,
                updated_at=now,
            )
            db.add(row)
        else:
            row.state = state
            if terminal_id is not None:
                row.terminal_id = terminal_id
            if last_message is not None:
                row.last_message = last_message
            if error_message is not None:
                row.error_message = error_message
            if memory_written is not None:
                row.memory_written = _json.dumps(memory_written)
            if memory_receipt_error is not None:
                row.memory_receipt_error = memory_receipt_error
            row.updated_at = now
        db.commit()


def get_handoff_result(job_id: str) -> Optional[dict]:
    """Return the handoff result record for ``job_id``, or None if not found."""
    with SessionLocal() as db:
        row = db.query(HandoffResultModel).filter(HandoffResultModel.job_id == job_id).first()
        if row is None:
            return None
        result = {
            "job_id": row.job_id,
            "state": row.state,
            "terminal_id": row.terminal_id,
            "last_message": row.last_message,
            "error_message": row.error_message,
            "created_at": row.created_at,
            "updated_at": row.updated_at,
        }
        if row.memory_written is not None:
            result["memory_written"] = _json.loads(row.memory_written)
        if row.memory_receipt_error is not None:
            result["memory_receipt_error"] = row.memory_receipt_error
        return result


def delete_old_handoff_results(cutoff: datetime) -> int:
    """Delete handoff result rows older than ``cutoff`` (retention sweep).

    Returns the number of rows deleted.
    """
    with SessionLocal() as db:
        deleted = (
            db.query(HandoffResultModel).filter(HandoffResultModel.created_at < cutoff).delete()
        )
        db.query(MemoryWriteEventModel).filter(
            MemoryWriteEventModel.created_at < cutoff,
            ~exists().where(TerminalModel.id == MemoryWriteEventModel.terminal_id),
            ~exists().where(
                and_(
                    DelegationEdgeModel.worker_id == MemoryWriteEventModel.terminal_id,
                    DelegationEdgeModel.state == EdgeState.OPEN.value,
                )
            ),
            ~exists().where(HandoffResultModel.terminal_id == MemoryWriteEventModel.terminal_id),
        ).delete(synchronize_session=False)
        db.commit()
        return deleted


def update_message_status(
    message_id: int,
    status: MessageStatus,
    *,
    expected_status: Optional[MessageStatus] = None,
) -> bool:
    """Set a message's status; with ``expected_status``, only if it still has that status.

    Without ``expected_status`` the write is unconditional, and False means
    the row does not exist.

    With it, the write is one ``UPDATE ... WHERE id = ? AND status = ?``, and
    the result is True only for the caller whose statement changed the row.
    False then means the row does not exist or no longer has the expected
    status; the two are not told apart.

    SQLite runs that statement under its write lock, so of several callers
    claiming one PENDING row (#406, #709) one gets True and the others, after
    waiting on the lock for up to the connection's busy timeout, get False.
    The claim is a single statement in its own transaction and uses no
    ``RETURNING``, so it does not depend on the SQLite version.
    """
    with SessionLocal() as db:
        if expected_status is not None:
            changed = (
                db.query(InboxModel)
                .filter(
                    InboxModel.id == message_id,
                    InboxModel.status == expected_status.value,
                )
                .update({InboxModel.status: status.value}, synchronize_session=False)
            )
            db.commit()
            return bool(changed == 1)
        message = db.query(InboxModel).filter(InboxModel.id == message_id).first()
        if message:
            message.status = status.value
            if status == MessageStatus.PENDING:  # back in the queue: its wait has not started
                db.query(DelegationEdgeModel).filter_by(
                    message_id=message_id, closed_at=None
                ).update({DelegationEdgeModel.delivered_at: None}, synchronize_session=False)
            db.commit()
            return True
        return False


def withdraw_pending_message(message_id: int, note: str) -> bool:
    """Take back a system notice that no delivery has claimed yet: FAILED, with ``note``.

    For the server code that queued the notice and no longer wants it typed. It is one
    compare-and-set, as in :func:`update_message_status`. True means that the text was never
    typed and never will be. False means that a delivery came first, or that the row is not a
    pending system notice.
    """
    with SessionLocal() as db:
        changed = (
            db.query(InboxModel)
            .filter(
                InboxModel.id == message_id,
                InboxModel.status == MessageStatus.PENDING.value,
                InboxModel.is_system_notice == 1,
            )
            .update(
                {InboxModel.status: MessageStatus.FAILED.value, InboxModel.last_error: note},
                synchronize_session=False,
            )
        )
        db.commit()
        return bool(changed == 1)


def move_messages(message_ids: List[int], old: MessageStatus, new: MessageStatus) -> List[int]:
    """Move the messages that still have status ``old`` to ``new`` in one commit; return them.

    A claim (``new`` is DELIVERED) takes nothing without the first message. It ends
    before one that an open wait is about, or after the first if that is one (#1904).
    """
    waits = DelegationEdgeModel
    moved: List[int] = []
    with SessionLocal() as db:
        for message_id in message_ids:
            row = db.query(InboxModel).filter_by(id=message_id, status=old.value)
            # From the first UPDATE on, SQLite's write lock keeps new waits out.
            about = db.query(waits).filter(waits.message_id.in_([message_id, *moved[:1]]))
            behind = new == MessageStatus.DELIVERED and message_id != message_ids[0]
            if behind and (not moved or about.filter_by(closed_at=None).first()):
                break
            if row.update({InboxModel.status: new.value}, False):
                moved.append(message_id)
        if new == MessageStatus.PENDING:  # back in the queue: their waits have not started
            db.query(waits).filter(waits.message_id.in_(moved)).filter_by(closed_at=None).update(
                {waits.delivered_at: None}, False
            )
        db.commit()
    return moved


# Delegation edge functions (assign-callback-guarantee)


def _edge_reason(value: str) -> EdgeReason:
    # A stored row can carry a reason value this version does not define;
    # it reads as the default so the edge stays usable.
    try:
        return EdgeReason(value)
    except ValueError:
        return EdgeReason.NO_CALLBACK


def _edge_from_row(row: DelegationEdgeModel) -> DelegationEdge:
    return DelegationEdge(
        id=row.id,
        caller_id=row.caller_id,
        worker_id=row.worker_id,
        source=EdgeSource(row.source),
        state=EdgeState(row.state),
        reason=_edge_reason(row.reason),
        message_id=row.message_id,
        created_at=row.created_at,
        delivered_at=row.delivered_at,
        closed_at=row.closed_at,
        reply_message_id=row.reply_message_id,
    )


def _task_state(db: Session, edge: Any) -> Optional[str]:
    """``pending``, ``delivered`` or ``failed``: the message or first task ``edge`` waits for.

    None if nothing is stored about it, or if the worker was created without a task.
    """
    if edge.message_id is not None:
        found = db.query(InboxModel.status).filter(InboxModel.id == edge.message_id).first()
        return found[0] if found else None
    row = db.query(TerminalModel.initial_delivery_json).filter_by(id=edge.worker_id).first()
    try:
        return (_json.loads((row and row[0]) or "null") or {}).get("state")
    except (ValueError, TypeError, AttributeError):
        return None


def _take_over(db: Session, edge: Any) -> None:
    """Give an OPEN, unarmed ``edge`` the state that its message or first task has by now.

    Call it after a write in the same transaction. That write holds the lock: a delivery
    has stored its result before it, or stores it later and then finds the edge (#1977).
    If the edge stays open although its worker is gone or did not start, its caller has
    not been told yet: ``end_late_wait`` does that, or the start that failed.
    """
    if edge.message_id is None and edge.source != EdgeSource.ASSIGN.value:
        return  # not known which message it is for
    state = _task_state(db, edge)
    lost = db.query(TerminalModel.id).filter_by(id=edge.worker_id).first() is None
    if not lost and state not in ("delivered", "failed"):
        return
    since = db.query(InboxModel.id).filter(
        InboxModel.sender_id == edge.worker_id,
        InboxModel.receiver_id == edge.caller_id,
        InboxModel.id > (edge.message_id or 0),
    )
    answers = since.filter(InboxModel.is_system_notice == 0)
    # Only the notice about a failed start has no "[CAO ...]" in front.
    told_of_its_end = since.filter(
        InboxModel.is_system_notice == 1,
        or_(
            InboxModel.message.startswith("[CAO worker ended]", autoescape=True),
            ~InboxModel.message.startswith("[CAO ", autoescape=True),
        ),
    )
    coming = answers.filter(InboxModel.status == MessageStatus.PENDING.value)
    newest = coming.order_by(InboxModel.id.desc()).first()
    if state == "failed" and edge.message_id is not None:  # its sender is told on its own
        if edge.source == EdgeSource.ASSIGN.value:
            edge.message_id = None  # see give_waits_back
            return
        edge.state = EdgeState.WORKER_ENDED.value
    elif answers.filter(InboxModel.status == MessageStatus.DELIVERED.value).first():
        edge.state = EdgeState.REPLIED.value
    elif newest:
        edge.reply_message_id = newest[0]
    elif (lost or state == "failed") and told_of_its_end.first():
        edge.state = EdgeState.WORKER_ENDED.value
    if edge.state != EdgeState.OPEN.value:
        edge.closed_at = _utcnow()
    elif state == "delivered":
        edge.delivered_at = _utcnow()


def take_over_state(edge_id: int, message_id: Optional[int] = None) -> Optional[EdgeState]:
    """``_take_over`` for an edge that is open already; with ``message_id``, it waits for that.

    Only an edge without a message, whose worker had no first task, gets one. Returns
    its state after that, or None if it was closed, started, or had a message or a reply for it.
    """
    with SessionLocal() as db:
        found = db.query(DelegationEdgeModel).filter_by(
            id=edge_id, state=EdgeState.OPEN.value, delivered_at=None, message_id=None
        )
        if message_id is not None:
            found = found.filter_by(reply_message_id=None)  # that reply is about to end it
        if not found.update({DelegationEdgeModel.message_id: message_id}):
            return None
        edge = db.query(DelegationEdgeModel).filter_by(id=edge_id).one()
        _take_over(db, edge)
        state = EdgeState(edge.state)
        db.commit()
        if state != EdgeState.OPEN:
            _closed_event(edge_id, state)
        return state


def give_waits_back(message_ids: List[int]) -> None:
    """Let the open waits that these failed messages took over wait for the next message.

    Only a wait on a worker created without a task has a message and the source ``assign``.
    """
    with SessionLocal() as db:
        db.query(DelegationEdgeModel).filter(
            DelegationEdgeModel.message_id.in_(message_ids),
            DelegationEdgeModel.source == EdgeSource.ASSIGN.value,
            DelegationEdgeModel.state == EdgeState.OPEN.value,
        ).update({"message_id": None, "delivered_at": None}, synchronize_session=False)
        db.commit()


def create_delegation_edge(
    caller_id: str,
    worker_id: str,
    source: EdgeSource,
    reason: EdgeReason = EdgeReason.NO_CALLBACK,
    message_id: Optional[int] = None,
    *,
    once: bool = False,
) -> DelegationEdge:
    """Insert an edge caller -> worker: OPEN and unarmed, unless its task was faster.

    What is already stored about the task or message counts (``_take_over``).
    With ``once``, the pair's oldest edge of this source, open or closed, is returned if there
    is one, and nothing is stored: creates repeated at the same time all get the same edge,
    and only the one that closes it sends a notice. A retry after a refused commit relies on
    the engine's ``RollbackOnFailedCommitConnection``: without it, the retry can find the
    refused row and return an edge that is not stored.
    """
    with SessionLocal() as db:
        row = DelegationEdgeModel(
            caller_id=caller_id,
            worker_id=worker_id,
            source=source.value,
            state=EdgeState.OPEN.value,
            reason=reason.value,
            message_id=message_id,
        )
        db.add(row)
        # Read the edge back from the flushed row, before commit expires it. A
        # reload after commit raised ObjectDeletedError in test runs and would
        # turn a stored edge into a failed create.
        db.flush()
        if source == EdgeSource.ASSIGN:
            from cli_agent_orchestrator.services.settings_service import is_memory_receipt_enabled

            if is_memory_receipt_enabled():
                from cli_agent_orchestrator.services.memory_write_receipt import latest_event_id

                try:
                    row.receipt_after_id = latest_event_id(db, worker_id)
                except Exception as exc:
                    db.rollback()
                    logger.warning(
                        "Memory receipt watermark unavailable for terminal %s: %s",
                        worker_id,
                        type(exc).__name__,
                    )
                    row = DelegationEdgeModel(
                        caller_id=caller_id,
                        worker_id=worker_id,
                        source=source.value,
                        state=EdgeState.OPEN.value,
                        reason=reason.value,
                        message_id=message_id,
                    )
                    db.add(row)
                    db.flush()
                    row.receipt_after_id = -1
        if once:
            # The insert above holds the write lock, so no other create can add one in between.
            # Not a unique index: older databases can already hold duplicates. Those stay.
            # ``handle_task_never_delivered`` closes the unarmed ones with one notice, except
            # one with a reply in flight, which its reply settles. Armed ones stay for the forward.
            first = (
                db.query(DelegationEdgeModel)
                .filter(
                    DelegationEdgeModel.caller_id == caller_id,
                    DelegationEdgeModel.worker_id == worker_id,
                    DelegationEdgeModel.source == source.value,
                    DelegationEdgeModel.id != row.id,
                )
                .order_by(DelegationEdgeModel.id)
                .first()
            )
            if first is not None:
                existing = _edge_from_row(first)
                db.rollback()
                return existing
        _take_over(db, row)
        edge = _edge_from_row(row)
        db.commit()
        _event(
            "assignment.opened",
            subject_type="assignment",
            subject_id=str(edge.id),
            payload={"caller_id": caller_id, "worker_id": worker_id, "source": source.value},
        )
        if edge.state != EdgeState.OPEN:
            _closed_event(edge.id, edge.state)
        return edge


def mark_assign_edges_delivered(worker_id: str) -> int:
    """Arm open, unarmed assign edges into ``worker_id`` (initial task delivered)."""
    with SessionLocal() as db:
        count = (
            db.query(DelegationEdgeModel)
            .filter(
                DelegationEdgeModel.worker_id == worker_id,
                DelegationEdgeModel.source == EdgeSource.ASSIGN.value,
                DelegationEdgeModel.state == EdgeState.OPEN.value,
                DelegationEdgeModel.delivered_at.is_(None),
            )
            .update({DelegationEdgeModel.delivered_at: _utcnow()}, synchronize_session=False)
        )
        db.commit()
        return count


def _arm_message_edges(db: Session, message_ids: Any) -> int:
    return (
        db.query(DelegationEdgeModel)
        .filter(
            DelegationEdgeModel.message_id.in_(message_ids),
            DelegationEdgeModel.state == EdgeState.OPEN.value,
            DelegationEdgeModel.delivered_at.is_(None),
        )
        .update({DelegationEdgeModel.delivered_at: _utcnow()}, synchronize_session=False)
    )


def mark_message_edges_delivered(message_ids: List[int]) -> int:
    """Arm open send_message edges opened by any of ``message_ids``."""
    if not message_ids:
        return 0
    with SessionLocal() as db:
        count = _arm_message_edges(db, message_ids)
        db.commit()
        return count


def list_open_message_edges(message_ids: List[int]) -> List[DelegationEdge]:
    """OPEN send_message edges opened by any of ``message_ids``, armed or not."""
    if not message_ids:
        return []
    with SessionLocal() as db:
        rows = (
            db.query(DelegationEdgeModel)
            .filter(
                DelegationEdgeModel.message_id.in_(message_ids),
                DelegationEdgeModel.state == EdgeState.OPEN.value,
            )
            .order_by(DelegationEdgeModel.id)
            .all()
        )
        return [_edge_from_row(r) for r in rows]


def mark_reply_in_flight(edge_id: int, message_id: int) -> bool:
    """Record ``message_id`` as the OPEN edge's reply in flight (design D1).

    A later reply replaces an earlier one: the latest message decides.

    Args:
        edge_id: The edge the worker replied on.
        message_id: Inbox id of the stored, not yet delivered reply.

    Returns:
        True when the edge is OPEN and now carries the mark; False for a
        closed or unknown edge, which is left unchanged.
    """
    with SessionLocal() as db:
        count = (
            db.query(DelegationEdgeModel)
            .filter(
                DelegationEdgeModel.id == edge_id,
                DelegationEdgeModel.state == EdgeState.OPEN.value,
            )
            .update({DelegationEdgeModel.reply_message_id: message_id}, synchronize_session=False)
        )
        db.commit()
        return count > 0


def close_edges_replied_by(message_ids: List[int]) -> int:
    """Close as replied the OPEN edges that a just-delivered message answers.

    A delivered message from a worker to the caller waiting on it ends that
    wait, as on ``main``: an OPEN edge ``caller -> worker`` with a reply in
    flight is closed when any message from the worker to the caller, sent
    after the edge opened, is delivered, even when the mark now names a later
    reply. An edge with no reply in flight is left open: it was opened by a
    follow-up, which an older reply must not answer. An edge whose mark is
    one of ``message_ids`` is closed too, whoever sent that message. A notice
    that CAO wrote about the worker is not a message from it (#1929).

    Args:
        message_ids: Inbox ids of messages just delivered.

    Returns:
        The number of edges this call closed.
    """
    if not message_ids:
        return 0
    with SessionLocal() as db:
        marked_by_these = DelegationEdgeModel.reply_message_id.in_(message_ids)
        delivered = db.query(InboxModel).filter(
            InboxModel.id.in_(message_ids), InboxModel.is_system_notice == 0
        )
        answered_by_these = [
            and_(
                DelegationEdgeModel.worker_id == message.sender_id,
                DelegationEdgeModel.caller_id == message.receiver_id,
                DelegationEdgeModel.reply_message_id.isnot(None),
                DelegationEdgeModel.created_at <= message.created_at,
            )
            for message in delivered
        ]
        query = db.query(DelegationEdgeModel).filter(
            or_(marked_by_these, *answered_by_these),
            DelegationEdgeModel.state == EdgeState.OPEN.value,
        )
        closed_ids = [row[0] for row in query.with_entities(DelegationEdgeModel.id).all()]
        count = query.update(
            {
                DelegationEdgeModel.state: EdgeState.REPLIED.value,
                DelegationEdgeModel.closed_at: _utcnow(),
            },
            synchronize_session=False,
        )
        db.commit()
        for edge_id in closed_ids:
            _closed_event(edge_id, EdgeState.REPLIED)
        return count


def close_edges_with_delivered_reply(caller_id: str, message_id: int) -> int:
    """Close as replied the OPEN edges marked ``message_id`` whose worker already got a reply through.

    The sweep's counterpart of ``close_edges_replied_by``, for a delivery whose
    settling was lost (a restart between the paste and the settlement). An
    edge ``caller_id -> worker`` whose mark names ``message_id`` is closed when
    some message from the worker to the caller, sent after the edge opened, is
    DELIVERED. A notice that CAO wrote does not count (#1929).

    Returns:
        The number of edges this call closed.
    """
    with SessionLocal() as db:
        edges = (
            db.query(DelegationEdgeModel)
            .filter(
                DelegationEdgeModel.caller_id == caller_id,
                DelegationEdgeModel.reply_message_id == message_id,
                DelegationEdgeModel.state == EdgeState.OPEN.value,
            )
            .all()
        )
        closed = 0
        closed_ids = []
        for edge in edges:
            replied = (
                db.query(InboxModel.id)
                .filter(
                    InboxModel.sender_id == edge.worker_id,
                    InboxModel.receiver_id == caller_id,
                    InboxModel.is_system_notice == 0,
                    InboxModel.status == MessageStatus.DELIVERED.value,
                    InboxModel.created_at >= edge.created_at,
                )
                .first()
            )
            if replied is not None:
                edge.state = EdgeState.REPLIED.value
                edge.closed_at = _utcnow()
                closed_ids.append(edge.id)
                closed += 1
        db.commit()
        for edge_id in closed_ids:
            _closed_event(edge_id, EdgeState.REPLIED)
        return closed


def clear_reply_in_flight(message_ids: List[int], keep_open: bool = False) -> List[DelegationEdge]:
    """Clear the reply mark of OPEN edges carrying one of ``message_ids`` (design D7).

    Args:
        message_ids: Inbox ids of replies that failed for good.

    Returns:
        The edges. One whose own message failed too is closed in this commit, unless its
        worker is gone or ``keep_open`` is set. Its state is new, but ``reply_message_id`` still
        names the failed reply. Closed edges are neither returned nor changed.
    """
    if not message_ids:
        return []
    with SessionLocal() as db:
        rows = (
            db.query(DelegationEdgeModel)
            .filter(
                DelegationEdgeModel.reply_message_id.in_(message_ids),
                DelegationEdgeModel.state == EdgeState.OPEN.value,
            )
            .order_by(DelegationEdgeModel.id)
            .all()
        )
        edges = [_edge_from_row(r) for r in rows]
        from cli_agent_orchestrator.services.settings_service import is_memory_receipt_enabled

        receipts_enabled = is_memory_receipt_enabled() if rows else False
        for row in rows:
            row.reply_message_id = None
            if receipts_enabled and row.source == EdgeSource.ASSIGN.value:
                row.receipt_after_id = -1
        # Takes the write lock: a message that fails from here on finds its edge without the mark.
        db.flush()
        for row, edge in zip(rows, edges):
            asked = None if keep_open else db.get(InboxModel, edge.message_id or 0)
            taken_over = edge.source == EdgeSource.ASSIGN  # see give_waits_back
            if asked and asked.status == MessageStatus.FAILED.value and not taken_over:
                if db.get(TerminalModel, edge.worker_id):
                    edge.state = EdgeState.WORKER_ENDED
                    row.state, row.closed_at = edge.state.value, _utcnow()
            elif row.message_id is None and _task_state(db, row) == "failed":
                # It answered although its start failed: only its next stop can end this wait.
                row.delivered_at = row.delivered_at or _utcnow()
        db.commit()
        for edge in [e for e in edges if e.state != EdgeState.OPEN]:
            _closed_event(edge.id, edge.state)
        return edges


def list_reply_in_flight_edges() -> List[DelegationEdge]:
    """OPEN edges that carry a reply in flight, oldest first (the sweep's input)."""
    with SessionLocal() as db:
        rows = (
            db.query(DelegationEdgeModel)
            .filter(
                DelegationEdgeModel.state == EdgeState.OPEN.value,
                DelegationEdgeModel.reply_message_id.isnot(None),
            )
            .order_by(DelegationEdgeModel.id)
            .all()
        )
        return [_edge_from_row(r) for r in rows]


def get_inbox_message(message_id: int) -> Optional[InboxMessage]:
    """The inbox message with id ``message_id``, or None when its row is gone."""
    with SessionLocal() as db:
        row = db.query(InboxModel).filter(InboxModel.id == message_id).first()
        return None if row is None else _inbox_message_from_row(row)


def record_delivery_failure(message_id: int, error: str, *, final: bool = True) -> int:
    """Count one failed delivery attempt for ``message_id`` and keep ``error``.

    Args:
        message_id: Inbox id of the message whose attempt failed.
        error: Text of the failure, stored verbatim as ``last_error``.

    Returns:
        The message's failed-attempt count after this one, or 0 when the
        message does not exist.
    """
    with SessionLocal() as db:
        row = db.query(InboxModel).filter(InboxModel.id == message_id).first()
        if row is None:
            return 0
        attempts = int(row.delivery_attempts or 0) + 1
        row.delivery_attempts = attempts
        row.last_error = error
        db.commit()
        _event(
            "message.failed",
            subject_type="message",
            subject_id=str(message_id),
            payload={
                "inbox_id": message_id,
                "attempts": attempts,
                "error_kind": "delivery_failure",
                "final": final,
            },
        )
        return attempts


def list_unarmed_assign_edges(worker_id: str) -> List[DelegationEdge]:
    """OPEN assign edges into ``worker_id`` whose task was never delivered."""
    with SessionLocal() as db:
        rows = (
            db.query(DelegationEdgeModel)
            .filter(
                DelegationEdgeModel.worker_id == worker_id,
                DelegationEdgeModel.source == EdgeSource.ASSIGN.value,
                DelegationEdgeModel.state == EdgeState.OPEN.value,
                DelegationEdgeModel.delivered_at.is_(None),
            )
            .order_by(DelegationEdgeModel.id)
        )
        return _read_each(rows, DelegationEdgeModel, _edge_from_row)


def close_delegation_edge(
    edge_id: int, state: EdgeState, *, exclude_reply_in_flight: bool = False
) -> bool:
    """Close an edge only if it is still OPEN. True when this call closed it.

    The conditional UPDATE is the claim: the status-event consumer and the
    sweep can evaluate the same terminal concurrently, and only the caller that
    wins the claim may forward, so a result is never forwarded twice.

    ``exclude_reply_in_flight`` also requires that the edge carries no reply in
    flight, so a reply marked after the caller listed the edge is left to its
    delivery outcome (design D8).
    """
    with SessionLocal() as db:
        query = db.query(DelegationEdgeModel).filter(
            DelegationEdgeModel.id == edge_id,
            DelegationEdgeModel.state == EdgeState.OPEN.value,
        )
        if exclude_reply_in_flight:
            query = query.filter(DelegationEdgeModel.reply_message_id.is_(None))
        count = query.update(
            {DelegationEdgeModel.state: state.value, DelegationEdgeModel.closed_at: _utcnow()},
            synchronize_session=False,
        )
        db.commit()
        if count:
            _closed_event(edge_id, state)
        return count > 0


def close_delegation_edge_with_message(
    edge_id: int,
    state: EdgeState,
    sender_id: str,
    receiver_id: str,
    message: str,
    *,
    is_system_notice: bool = False,
    also_close: Collection[int] = (),
) -> bool:
    """Close an OPEN edge and queue ``message`` for ``receiver_id`` in one commit.

    True when this call closed the edge; only then is the message queued, as
    PENDING. Doing both in one transaction leaves no moment where the edge is
    closed and the message not yet queued. In that gap an evaluator of the
    receiver would see no open edge out of it and no pending message, and
    could forward the receiver's previous answer before it had read this one.
    The message is skipped when the receiver row no longer exists.

    An edge with a reply in flight is never claimed this way: the worker has
    answered, so no auto-forward or worker-ended notice may go out for it, even
    when the reply was marked after the caller listed the edge (design D2, D8).
    ``is_system_notice`` marks the queued message as a notice CAO wrote.
    ``also_close`` names edges the same message covers. Those still open with no
    reply in flight close in the same commit, so a restart cannot leave one behind.
    """
    with SessionLocal() as db:
        from cli_agent_orchestrator.services.settings_service import is_memory_receipt_enabled

        edge = None
        last_id = None
        if is_memory_receipt_enabled():
            from cli_agent_orchestrator.services.memory_gateway import remote_memory_url
            from cli_agent_orchestrator.services.memory_write_receipt import (
                append_receipt_block,
                append_unavailable,
                neutralize_receipt_delimiters,
                receipt_with_watermark_in_session,
            )

            message = neutralize_receipt_delimiters(message)
            edge = db.query(DelegationEdgeModel).filter(DelegationEdgeModel.id == edge_id).first()
            worker = db.query(TerminalModel).filter(TerminalModel.id == sender_id).first()
            if (
                edge is not None
                and edge.worker_id == sender_id
                and edge.caller_id == receiver_id
                and edge.source == EdgeSource.ASSIGN.value
                and worker is not None
                and worker.caller_id == receiver_id
            ):
                try:
                    if remote_memory_url() or edge.receipt_after_id < 0:
                        message = append_unavailable(message)
                    else:
                        receipt, last_id = receipt_with_watermark_in_session(
                            db, sender_id, edge.receipt_after_id
                        )
                        message = append_receipt_block(message, receipt)
                except Exception as exc:
                    db.rollback()
                    last_id = None
                    logger.warning(
                        "Memory receipt decoration unavailable for terminal %s: %s",
                        sender_id,
                        type(exc).__name__,
                    )
                    message = append_unavailable(message)
        count = (
            db.query(DelegationEdgeModel)
            .filter(
                DelegationEdgeModel.id == edge_id,
                DelegationEdgeModel.state == EdgeState.OPEN.value,
                DelegationEdgeModel.reply_message_id.is_(None),
            )
            .update(
                {DelegationEdgeModel.state: state.value, DelegationEdgeModel.closed_at: _utcnow()},
                synchronize_session=False,
            )
        )
        closed_ids = [edge_id] if count else []
        # The update above holds the write lock, so no reply can be marked in between.
        for other in db.query(DelegationEdgeModel).filter(
            DelegationEdgeModel.id.in_(also_close if count else ()),
            DelegationEdgeModel.state == EdgeState.OPEN.value,
            DelegationEdgeModel.reply_message_id.is_(None),
        ):
            other.state, other.closed_at = state.value, _utcnow()
            closed_ids.append(other.id)
        if count and edge is not None and last_id is not None:
            edge.receipt_after_id = last_id
        queued = None
        if count and db.query(TerminalModel).filter(TerminalModel.id == receiver_id).first():
            queued = InboxModel(
                sender_id=sender_id,
                receiver_id=receiver_id,
                message=message,
                status=MessageStatus.PENDING.value,
                is_system_notice=1 if is_system_notice else 0,
            )
            db.add(queued)
            db.flush()
            queued_id = queued.id
        db.commit()
        for closed_id in closed_ids:
            _closed_event(closed_id, state)
        if queued is not None:
            _queued_event(queued_id, sender_id, receiver_id, message)
        return count > 0


def _read_each(query: Any, model: Any, read: Any) -> List[Any]:
    """``read`` the rows of ``query`` by age; a damaged one is logged by its id and skipped.

    Damaged means that a value cannot be read, now or by ``read``. A database error, such as a
    lock, says nothing about the row: it goes to the caller, who would else miss a good row.
    """
    damage = (ValueError, TypeError)
    try:
        return [read(row) for row in query.order_by(model.id)]
    except damage:  # find the damaged row and keep the others
        found = []
        for (row_id,) in query.with_entities(model.id).order_by(model.id).all():
            try:
                row = query.filter(model.id == row_id).one_or_none()
                if row is not None:  # else it was deleted or settled in between
                    found.append(read(row))
            except damage as exc:  # its text could hold a message's text
                name = f"{model.__tablename__} row {row_id}: {type(exc).__name__}"
                logger.warning("Skipped damaged %s", name)
        return found


def list_terminal_ids() -> Set[str]:
    """The id of every terminal CAO still has a row for."""
    with SessionLocal() as db:
        return {row.id for row in db.query(TerminalModel.id)}


def list_open_edges() -> List[DelegationEdge]:
    """Every readable OPEN edge, oldest first."""
    with SessionLocal() as db:
        query = db.query(DelegationEdgeModel).filter_by(closed_at=None)
        return _read_each(query, DelegationEdgeModel, _edge_from_row)


def _readable() -> Any:
    """That CAO knows the status and the date of a message, so that it can still settle it."""
    known = InboxModel.status.in_([status.value for status in MessageStatus])
    return and_(known, func.julianday(InboxModel.created_at).isnot(None))


def list_unreadable_messages() -> List[int]:
    """The ids of the messages that no delivery and no sweep will ever settle."""
    with SessionLocal() as db:
        return [row.id for row in db.query(InboxModel.id).filter(~_readable())]


def _newest_messages(db: Session) -> Any:
    """The newest message of each sender to each receiver, failed ones apart; no CAO notices."""
    pair = [InboxModel.sender_id, InboxModel.receiver_id]
    failed = (InboxModel.status == MessageStatus.FAILED.value).label("failed")
    query = db.query(*pair, failed, func.max(InboxModel.id).label("id")).filter(_readable())
    return query.filter(InboxModel.is_system_notice == 0).group_by(*pair, failed).subquery()


def newest_replies() -> Dict[Tuple[int, bool], int]:
    """The worker's newest message since each OPEN edge opened, by (edge id, whether it failed)."""
    with SessionLocal() as db:
        edge, newest = DelegationEdgeModel, _newest_messages(db).c
        rows = db.query(edge.id, newest.failed, newest.id).filter(
            edge.state == EdgeState.OPEN.value,
            newest.sender_id == edge.worker_id,
            newest.receiver_id == edge.caller_id,
            InboxModel.id == newest.id,
            InboxModel.created_at >= edge.created_at,
        )
        return {(edge_id, bool(failed)): reply_id for edge_id, failed, reply_id in rows}


def arm_typed_edges() -> None:
    """Arm each OPEN edge whose message was typed, is gone, or cannot be read."""
    with SessionLocal() as db:
        not_typed = InboxModel.status != MessageStatus.DELIVERED.value
        others = db.query(InboxModel.id).filter(not_typed, _readable())
        opener = DelegationEdgeModel.message_id
        _arm_message_edges(db, db.query(opener).filter(opener.notin_(others)))
        db.commit()


def list_untracked_messages() -> List[InboxMessage]:
    """PENDING messages to the sender's own worker that should have opened an edge but did not."""
    with SessionLocal() as db:
        newest = _newest_messages(db).c
        sender, receiver = InboxModel.sender_id, InboxModel.receiver_id
        stored, wait, both = InboxModel.created_at, aliased(DelegationEdgeModel), [sender, receiver]
        is_open = and_(wait.closed_at.is_(None), wait.created_at <= stored)
        # A wait of the two that ended later shows that the server ran on: nothing was cut off.
        covering = db.query(wait).filter(
            wait.caller_id.in_(both),
            wait.worker_id.in_(both),
            or_(wait.closed_at >= stored, and_(wait.caller_id == receiver, is_open)),
        )
        answer = and_(newest.sender_id == receiver, newest.receiver_id == sender, ~newest.failed)
        query = (
            db.query(InboxModel)
            .join(TerminalModel, TerminalModel.id == receiver)
            .outerjoin(DelegationEdgeModel, DelegationEdgeModel.message_id == InboxModel.id)
            .outerjoin(newest.id.table, answer)
            .filter(
                InboxModel.status == MessageStatus.PENDING.value,
                InboxModel.is_system_notice == 0,
                TerminalModel.caller_id == sender,
                DelegationEdgeModel.id.is_(None),
                # Any later message of the worker ends the wait, also one that this message shares.
                func.coalesce(newest.id, 0) < InboxModel.id,
                ~covering.exists(),
            )
        )
        return _read_each(query, InboxModel, _inbox_message_from_row)


def list_waits_without_a_task() -> List[Tuple[int, int]]:
    """OPEN edges of workers created without a task, each with the first message they can wait for.

    That is the caller's oldest message to the worker since then that has no edge of its own.
    ``take_over_state`` leaves out an edge that has started, or has a message or a reply.
    """
    with SessionLocal() as db:
        edge, message, own = DelegationEdgeModel, InboxModel, aliased(DelegationEdgeModel)
        rows = (
            db.query(edge.id, func.min(message.id))
            .join(TerminalModel, TerminalModel.id == edge.worker_id)
            .join(
                message,
                and_(message.sender_id == edge.caller_id, message.receiver_id == edge.worker_id),
            )
            .outerjoin(own, own.message_id == message.id)
            .filter(
                edge.state == EdgeState.OPEN.value,
                TerminalModel.initial_delivery_json.is_(None),
                message.is_system_notice == 0,
                message.status != MessageStatus.FAILED.value,
                message.created_at >= edge.created_at,
                own.id.is_(None),
            )
            .group_by(edge.id)
        )
        return [(edge_id, message_id) for edge_id, message_id in rows]


def list_failed_wait_messages() -> List[InboxMessage]:
    """The FAILED messages that hold an OPEN edge and may not be reported yet, oldest first."""
    with SessionLocal() as db:
        edge, is_open = DelegationEdgeModel, DelegationEdgeModel.state == EdgeState.OPEN.value
        ids = db.query(edge.message_id).filter(is_open, edge.delivered_at.is_(None))
        ids = ids.union(db.query(edge.reply_message_id).filter(is_open))
        failed = InboxModel.status == MessageStatus.FAILED.value
        query = db.query(InboxModel).filter(failed, InboxModel.id.in_(ids))
        return _read_each(query, InboxModel, _inbox_message_from_row)


def has_system_notice(
    sender_id: str, receiver_id: str, starts_with: str, *, other_than: bool = False
) -> bool:
    """True if CAO wrote ``receiver_id`` a notice about ``sender_id`` that starts this way.

    With ``other_than``: one that starts in any other way.
    """
    with SessionLocal() as db:
        notices = db.query(InboxModel.id).filter_by(
            sender_id=sender_id, receiver_id=receiver_id, is_system_notice=1
        )
        start = InboxModel.message.startswith(starts_with, autoescape=True)
        return notices.filter(~start if other_than else start).first() is not None


def has_written_to(worker_id: str, caller_id: str) -> bool:
    """True if ``worker_id`` wrote to ``caller_id``, and that arrived or is still on its way."""
    with SessionLocal() as db:
        wrote = db.query(InboxModel.id).filter_by(
            sender_id=worker_id, receiver_id=caller_id, is_system_notice=0
        )
        return wrote.filter(InboxModel.status != MessageStatus.FAILED.value).first() is not None


def list_open_edges_into(
    worker_id: str, armed_only: bool = False, exclude_reply_in_flight: bool = False
) -> List[DelegationEdge]:
    """Open edges where ``worker_id`` is the worker someone is waiting on.

    ``exclude_reply_in_flight`` drops edges whose reply is stored but not yet
    delivered: the worker has answered, the answer is on its way.
    """
    with SessionLocal() as db:
        query = db.query(DelegationEdgeModel).filter(
            DelegationEdgeModel.worker_id == worker_id,
            DelegationEdgeModel.state == EdgeState.OPEN.value,
        )
        if armed_only:
            query = query.filter(DelegationEdgeModel.delivered_at.isnot(None))
        if exclude_reply_in_flight:
            query = query.filter(DelegationEdgeModel.reply_message_id.is_(None))
        return _read_each(query, DelegationEdgeModel, _edge_from_row)


def list_open_edges_out_of(caller_id: str) -> List[DelegationEdge]:
    """Open edges where ``caller_id`` is itself waiting on other terminals."""
    with SessionLocal() as db:
        rows = (
            db.query(DelegationEdgeModel)
            .filter(
                DelegationEdgeModel.caller_id == caller_id,
                DelegationEdgeModel.state == EdgeState.OPEN.value,
            )
            .order_by(DelegationEdgeModel.id)
            .all()
        )
        return [_edge_from_row(r) for r in rows]


def count_open_edges_by_caller() -> Dict[str, int]:
    """How many terminals each caller waits on, from its open outbound edges.

    A worker counts once, however many edges the caller has open to it. A
    caller with no open edge is absent. This is what ``cao.waiting`` holds.
    """
    with SessionLocal() as db:
        rows = (
            db.query(
                DelegationEdgeModel.caller_id,
                func.count(DelegationEdgeModel.worker_id.distinct()),
            )
            .filter(DelegationEdgeModel.state == EdgeState.OPEN.value)
            .group_by(DelegationEdgeModel.caller_id)
            .all()
        )
        return {caller_id: int(count) for caller_id, count in rows}


def was_asked_something_else(edge: DelegationEdge) -> bool:
    """True if the worker's last answer may not be for ``edge``, whose wait has started.

    Either another wait on the worker, or an older one of the worker itself, still
    had no reply when this one started. Or this wait was opened or started late, after
    the worker had its first task or message and then another message.
    """
    with SessionLocal() as db:
        other, start = DelegationEdgeModel, edge.delivered_at
        at_the_same_time = (
            db.query(other.id)
            .outerjoin(InboxModel, InboxModel.id == other.reply_message_id)
            .filter(
                or_(
                    and_(other.worker_id == edge.worker_id, other.delivered_at.isnot(None)),
                    and_(other.caller_id == edge.worker_id, other.created_at < start),
                ),
                other.id != edge.id,
                or_(other.closed_at.is_(None), other.closed_at > start),
                or_(InboxModel.id.is_(None), InboxModel.created_at > start),
            )
        )
        since_then = db.query(InboxModel.id).filter(
            InboxModel.receiver_id == edge.worker_id,
            InboxModel.status == MessageStatus.DELIVERED.value,
            InboxModel.created_at < (start if edge.message_id else edge.created_at),
            InboxModel.id > (edge.message_id or 0),
        )
        return bool(since_then.first() or at_the_same_time.first())


def find_any_edge(
    caller_id: str, worker_id: str, source: Optional[EdgeSource] = None
) -> Optional[DelegationEdge]:
    """The oldest edge caller -> worker in any state, open or closed; only of ``source`` if given."""
    with SessionLocal() as db:
        query = db.query(DelegationEdgeModel).filter(
            DelegationEdgeModel.caller_id == caller_id,
            DelegationEdgeModel.worker_id == worker_id,
        )
        if source is not None:
            query = query.filter(DelegationEdgeModel.source == source.value)
        row = query.order_by(DelegationEdgeModel.id).first()
        return _edge_from_row(row) if row else None


def find_open_edge(
    caller_id: str,
    worker_id: str,
    *,
    exclude_reply_in_flight: bool = False,
    exclude_undelivered: bool = False,
) -> Optional[DelegationEdge]:
    """The oldest OPEN edge caller -> worker.

    ``exclude_reply_in_flight`` skips an edge whose reply is stored but not yet
    delivered. That reply closes it, so it cannot track a later message.
    ``exclude_undelivered`` skips an edge opened by a message that is not yet
    delivered. If that message fails for good, the edge closes with it.
    """
    with SessionLocal() as db:
        query = db.query(DelegationEdgeModel).filter(
            DelegationEdgeModel.caller_id == caller_id,
            DelegationEdgeModel.worker_id == worker_id,
            DelegationEdgeModel.state == EdgeState.OPEN.value,
        )
        if exclude_reply_in_flight:
            query = query.filter(DelegationEdgeModel.reply_message_id.is_(None))
        if exclude_undelivered:
            query = query.filter(
                or_(
                    DelegationEdgeModel.message_id.is_(None),
                    DelegationEdgeModel.delivered_at.isnot(None),
                )
            )
        row = query.order_by(DelegationEdgeModel.id).first()
        return _edge_from_row(row) if row else None


def list_armed_worker_ids() -> List[str]:
    """Distinct workers with at least one armed OPEN edge into them (sweep input)."""
    with SessionLocal() as db:
        rows = (
            db.query(DelegationEdgeModel.worker_id)
            .filter(
                DelegationEdgeModel.state == EdgeState.OPEN.value,
                DelegationEdgeModel.delivered_at.isnot(None),
            )
            .distinct()
            .all()
        )
        return sorted(r[0] for r in rows)


def close_open_edges_for_terminal(terminal_id: str, state: EdgeState) -> List[DelegationEdge]:
    """Close every OPEN edge touching ``terminal_id``; return the inbound ones closed.

    Inbound edges (someone waits on this terminal) need a notice; outbound
    edges (this terminal waited on others) are closed silently because their
    replies have no live receiver. An inbound edge with a reply in flight stays
    OPEN: the reply's delivery outcome settles it (design D8).
    """
    inbound = list_open_edges_into(terminal_id, exclude_reply_in_flight=True)
    closed = [
        e for e in inbound if close_delegation_edge(e.id, state, exclude_reply_in_flight=True)
    ]
    for edge in list_open_edges_out_of(terminal_id):
        close_delegation_edge(edge.id, state)
    return closed


# Flow database functions


def create_flow(
    name: str,
    file_path: str,
    schedule: str,
    agent_profile: str,
    provider: str,
    script: str,
    next_run: datetime,
    enabled: bool = True,
) -> Flow:
    """Create flow record."""
    with SessionLocal() as db:
        flow = FlowModel(
            name=name,
            file_path=file_path,
            schedule=schedule,
            agent_profile=agent_profile,
            provider=provider,
            script=script,
            next_run=next_run,
            enabled=enabled,
        )
        db.add(flow)
        db.commit()
        db.refresh(flow)
        return Flow(
            name=flow.name,
            file_path=flow.file_path,
            schedule=flow.schedule,
            agent_profile=flow.agent_profile,
            provider=flow.provider,
            script=flow.script,
            last_run=flow.last_run,
            next_run=flow.next_run,
            enabled=flow.enabled,
            prompt_template=None,
        )


def get_flow(name: str) -> Optional[Flow]:
    """Get flow by name."""
    with SessionLocal() as db:
        flow = db.query(FlowModel).filter(FlowModel.name == name).first()
        if not flow:
            return None
        return Flow(
            name=flow.name,
            file_path=flow.file_path,
            schedule=flow.schedule,
            agent_profile=flow.agent_profile,
            provider=flow.provider,
            script=flow.script,
            last_run=flow.last_run,
            next_run=flow.next_run,
            enabled=flow.enabled,
            prompt_template=None,
        )


def list_flows() -> List[Flow]:
    """List all flows."""
    with SessionLocal() as db:
        flows = db.query(FlowModel).order_by(FlowModel.next_run).all()
        return [
            Flow(
                name=f.name,
                file_path=f.file_path,
                schedule=f.schedule,
                agent_profile=f.agent_profile,
                provider=f.provider,
                script=f.script,
                last_run=f.last_run,
                next_run=f.next_run,
                enabled=f.enabled,
                prompt_template=None,
            )
            for f in flows
        ]


def update_flow_run_times(name: str, last_run: datetime, next_run: datetime) -> bool:
    """Update flow run times after execution."""
    with SessionLocal() as db:
        flow = db.query(FlowModel).filter(FlowModel.name == name).first()
        if flow:
            flow.last_run = last_run
            flow.next_run = next_run
            db.commit()
            return True
        return False


def update_flow_enabled(name: str, enabled: bool, next_run: Optional[datetime] = None) -> bool:
    """Update flow enabled status and optionally next_run."""
    with SessionLocal() as db:
        flow = db.query(FlowModel).filter(FlowModel.name == name).first()
        if flow:
            flow.enabled = enabled
            if next_run is not None:
                flow.next_run = next_run
            db.commit()
            return True
        return False


def update_flow_definition(
    name: str,
    schedule: str,
    agent_profile: str,
    provider: str,
    next_run: Optional[datetime] = None,
) -> bool:
    """Update an edited flow's definition columns; ``next_run`` only when given."""
    with SessionLocal() as db:
        flow = db.query(FlowModel).filter(FlowModel.name == name).first()
        if not flow:
            return False
        flow.schedule = schedule
        flow.agent_profile = agent_profile
        flow.provider = provider
        if next_run is not None:
            flow.next_run = next_run
        db.commit()
        return True


def delete_flow(name: str) -> bool:
    """Delete flow."""
    with SessionLocal() as db:
        deleted = db.query(FlowModel).filter(FlowModel.name == name).delete()
        db.commit()
        return deleted > 0


def get_flows_to_run() -> List[Flow]:
    """Get enabled flows where next_run <= now."""
    with SessionLocal() as db:
        now = datetime.now()
        flows = (
            db.query(FlowModel).filter(FlowModel.enabled == True, FlowModel.next_run <= now).all()
        )
        return [
            Flow(
                name=f.name,
                file_path=f.file_path,
                schedule=f.schedule,
                agent_profile=f.agent_profile,
                provider=f.provider,
                script=f.script,
                last_run=f.last_run,
                next_run=f.next_run,
                enabled=f.enabled,
                prompt_template=None,
            )
            for f in flows
        ]
