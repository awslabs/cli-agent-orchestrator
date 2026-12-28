"""Durable, content-free record of items that need a person (issue #1768, slice S1).

Stores lifecycle facts only: ids, kinds, UTC ISO timestamps, outcomes and how an item was closed.
Never stores prompt text, answer text or workflow names (workflow names stay in
``workflow_plan_request``).

A plan row's stored ``closed_at`` can lag an approval until the next refusal or server start,
because approval does not write to this table directly. Any reader of open plan items must
therefore join against ``workflow_plan_approval`` (as :func:`open_plan_records` does) and never
rely on ``closed_at IS NULL`` alone.

Slice S1 covers ``plan_approval`` rows and the ``approved`` outcome only. Later slices add
``worker_question``, dismissal and identity provenance.

Journal events (step 2). Each writer takes ``journal``. When it is true, every row the call opens
or closes also gets a ``needs_you.opened`` or ``needs_you.closed`` event in ``cao_events``, written
on the same connection and so in the same transaction: the two commit or roll back together. The
table stays the state and the journal a copy, so nothing here reads ``cao_events``. When
``journal`` is false the original single statements run unchanged and ``cao_events`` is never
touched. The caller owns the decision (one read of ``events.enabled`` per transaction) and must
have created ``cao_events`` on the connection first (:func:`event_store.migrate`). Writes with the
journal on avoid ``RETURNING``, which ``src/`` does not use, and instead close or open one row at a
time behind the same guards, so an event is written only for a row this call changed.
"""

import sqlite3
from dataclasses import dataclass
from typing import FrozenSet, List, Optional

from cli_agent_orchestrator.services import event_store

KIND_PLAN_APPROVAL = "plan_approval"
VALID_KINDS: FrozenSet[str] = frozenset({KIND_PLAN_APPROVAL})

OUTCOME_APPROVED = "approved"
VALID_OUTCOMES: FrozenSet[str] = frozenset({OUTCOME_APPROVED})

CLOSED_VIA_APPROVE = "approve"

JOURNAL_OPENED = "needs_you.opened"
JOURNAL_CLOSED = "needs_you.closed"
JOURNAL_SUBJECT_TYPE = "needs_you"
SOURCE_REFUSAL = "refusal"
SOURCE_BACKFILL = "backfill"


@dataclass(frozen=True)
class NeedsYouRecord:
    """One ``needs_you_record`` row. Frozen: a stored lifecycle record, not mutable state."""

    id: int
    kind: str
    subject_id: str
    launch_id: Optional[int]
    raised_at: str
    closed_at: Optional[str]
    outcome: Optional[str]
    closed_via: Optional[str]
    closed_by: Optional[str]


def validate_kind(kind: str) -> str:
    """Ensure ``kind`` is in the closed set before any write."""
    if kind not in VALID_KINDS:
        raise ValueError(f"Invalid needs_you_record kind: {kind!r}")
    return kind


def validate_outcome(outcome: str) -> str:
    """Ensure ``outcome`` is in the closed set before any write."""
    if outcome not in VALID_OUTCOMES:
        raise ValueError(f"Invalid needs_you_record outcome: {outcome!r}")
    return outcome


def _journal_opened(
    conn: sqlite3.Connection,
    record_id: int,
    *,
    kind: str,
    item_id: str,
    raised_at: str,
    source: str,
) -> None:
    """Append ``needs_you.opened`` for row ``record_id`` in the caller's transaction."""
    event_store.append_transactional(
        JOURNAL_OPENED,
        conn=conn,
        payload={"kind": kind, "item_id": item_id, "raised_at": raised_at, "source": source},
        subject_type=JOURNAL_SUBJECT_TYPE,
        subject_id=str(record_id),
        correlation_id=item_id,
    )


def _journal_closed(
    conn: sqlite3.Connection,
    record_id: int,
    *,
    kind: str,
    item_id: str,
    closed_at: str,
    outcome: str,
    closed_via: str,
) -> None:
    """Append ``needs_you.closed`` for row ``record_id`` in the caller's transaction."""
    event_store.append_transactional(
        JOURNAL_CLOSED,
        conn=conn,
        payload={
            "kind": kind,
            "item_id": item_id,
            "closed_at": closed_at,
            "outcome": outcome,
            "closed_via": closed_via,
        },
        subject_type=JOURNAL_SUBJECT_TYPE,
        subject_id=str(record_id),
        correlation_id=item_id,
    )


def _raised_at(conn: sqlite3.Connection, record_id: int) -> str:
    row = conn.execute(
        "SELECT raised_at FROM needs_you_record WHERE id = ?", (record_id,)
    ).fetchone()
    return str(row[0])


def record_plan_refusal(
    conn: sqlite3.Connection,
    plan_id: str,
    *,
    first_requested_at: str,
    refused_at: str,
    journal: bool = False,
) -> bool:
    """Open a ``plan_approval`` row unless one is already open or the plan is already approved.

    Runs inside the caller's SQLite transaction. Uses ``first_requested_at`` as ``raised_at`` only
    when no row exists for the plan yet; when a closed row already exists, uses ``refused_at`` so
    a re-opened item does not inherit time spent closed. Guarding on ``workflow_plan_approval``
    closes the race where an approval commits between the gate's check and this refusal write; the
    partial unique index plus ``ON CONFLICT DO NOTHING`` ensures concurrent servers never open two
    rows for the same plan. Returns ``True`` if a new open row was inserted. With ``journal``, an
    inserted row also gets a ``needs_you.opened`` event with ``source`` ``refusal``.
    """
    kind = validate_kind(KIND_PLAN_APPROVAL)
    cursor = conn.execute(
        "INSERT INTO needs_you_record (kind, subject_id, launch_id, raised_at) "
        "SELECT ?, ?, NULL, "
        "CASE WHEN EXISTS ("
        "SELECT 1 FROM needs_you_record AS n "
        "WHERE n.kind = ? AND n.subject_id = ?"
        ") THEN ? ELSE ? END "
        "WHERE NOT EXISTS ("
        "SELECT 1 FROM workflow_plan_approval WHERE plan_id = ?"
        ") "
        "ON CONFLICT (kind, subject_id) WHERE closed_at IS NULL DO NOTHING",
        (kind, plan_id, kind, plan_id, refused_at, first_requested_at, plan_id),
    )
    opened = cursor.rowcount > 0
    if opened and journal and cursor.lastrowid is not None:
        record_id = cursor.lastrowid
        _journal_opened(
            conn,
            record_id,
            kind=kind,
            item_id=plan_id,
            raised_at=_raised_at(conn, record_id),
            source=SOURCE_REFUSAL,
        )
    return opened


def reconcile_plan_approvals(conn: sqlite3.Connection, *, journal: bool = False) -> int:
    """Close open ``plan_approval`` rows whose plan already has a ``workflow_plan_approval`` row.

    One idempotent statement: already-closed rows are untouched. ``closed_by`` stays NULL because
    ``workflow_plan_approval.approved_by`` is the server's OS account, not an identity claim.
    Returns the number of rows closed. With ``journal``, each closed row also gets a
    ``needs_you.closed`` event.
    """
    kind = validate_kind(KIND_PLAN_APPROVAL)
    outcome = validate_outcome(OUTCOME_APPROVED)
    if journal:
        return _reconcile_plan_approvals_journaled(conn, kind=kind, outcome=outcome)
    cursor = conn.execute(
        "UPDATE needs_you_record "
        "SET closed_at = ("
        "SELECT a.approved_at FROM workflow_plan_approval AS a "
        "WHERE a.plan_id = needs_you_record.subject_id"
        "), "
        "outcome = ?, "
        "closed_via = ?, "
        "closed_by = NULL "
        "WHERE kind = ? "
        "AND closed_at IS NULL "
        "AND EXISTS ("
        "SELECT 1 FROM workflow_plan_approval AS a "
        "WHERE a.plan_id = needs_you_record.subject_id"
        ")",
        (outcome, CLOSED_VIA_APPROVE, kind),
    )
    return cursor.rowcount


def _reconcile_plan_approvals_journaled(
    conn: sqlite3.Connection, *, kind: str, outcome: str
) -> int:
    """Close the same rows as the single statement, one at a time, with one event per row closed.

    Each ``UPDATE`` keeps the ``closed_at IS NULL`` guard, so a row another writer closed between
    the read and the write changes nothing here and gets no event from this call.
    """
    candidates = conn.execute(
        "SELECT n.id, n.subject_id, a.approved_at "
        "FROM needs_you_record AS n "
        "JOIN workflow_plan_approval AS a ON a.plan_id = n.subject_id "
        "WHERE n.kind = ? AND n.closed_at IS NULL "
        "ORDER BY n.id ASC",
        (kind,),
    ).fetchall()
    closed = 0
    for record_id, item_id, approved_at in candidates:
        cursor = conn.execute(
            "UPDATE needs_you_record "
            "SET closed_at = ?, outcome = ?, closed_via = ?, closed_by = NULL "
            "WHERE id = ? AND closed_at IS NULL",
            (approved_at, outcome, CLOSED_VIA_APPROVE, record_id),
        )
        if cursor.rowcount:
            closed += 1
            _journal_closed(
                conn,
                record_id,
                kind=kind,
                item_id=item_id,
                closed_at=approved_at,
                outcome=outcome,
                closed_via=CLOSED_VIA_APPROVE,
            )
    return closed


def backfill_plan_records(
    conn: sqlite3.Connection, *, approvals_table: bool = True, journal: bool = False
) -> int:
    """Seed one open row per ``workflow_plan_request`` that has no ``needs_you_record`` row at all.

    Checking for any row (open or closed) guarantees reruns never duplicate closed rows and never
    reopen a closed or dismissed plan. Approvals without a request row are skipped because they
    have no raise time. A request whose approval is no later than its first request is skipped
    too: it was refused only because it raced an approval, which ``record_plan_refusal`` records
    as no row, and seeding it would let reconcile close it before it was raised. Pass
    ``approvals_table=False`` when ``workflow_plan_approval`` does not exist. Returns the number
    of rows inserted. With ``journal``, rows are inserted one at a time behind the same guards and
    each inserted row gets a ``needs_you.opened`` event with ``source`` ``backfill``.
    """
    kind = validate_kind(KIND_PLAN_APPROVAL)
    approval_guard = (
        "AND NOT EXISTS ("
        "SELECT 1 FROM workflow_plan_approval AS a "
        "WHERE a.plan_id = r.plan_id AND a.approved_at <= r.first_requested_at"
        ") "
        if approvals_table
        else ""
    )
    if journal:
        return _backfill_plan_records_journaled(conn, kind=kind, approval_guard=approval_guard)
    cursor = conn.execute(
        "INSERT INTO needs_you_record (kind, subject_id, launch_id, raised_at) "
        "SELECT ?, r.plan_id, NULL, r.first_requested_at "
        "FROM workflow_plan_request AS r "
        "WHERE NOT EXISTS ("
        "SELECT 1 FROM needs_you_record AS n "
        "WHERE n.kind = ? AND n.subject_id = r.plan_id"
        ") " + approval_guard + "ON CONFLICT (kind, subject_id) WHERE closed_at IS NULL DO NOTHING",
        (kind, kind),
    )
    return cursor.rowcount


def _backfill_plan_records_journaled(
    conn: sqlite3.Connection, *, kind: str, approval_guard: str
) -> int:
    """Insert the same rows as the single statement, one plan at a time, with one event each."""
    candidates = conn.execute(
        "SELECT r.plan_id, r.first_requested_at FROM workflow_plan_request AS r "
        "WHERE NOT EXISTS ("
        "SELECT 1 FROM needs_you_record AS n "
        "WHERE n.kind = ? AND n.subject_id = r.plan_id"
        ") " + approval_guard + "ORDER BY r.first_requested_at ASC, r.plan_id ASC",
        (kind,),
    ).fetchall()
    inserted = 0
    for plan_id, first_requested_at in candidates:
        cursor = conn.execute(
            "INSERT INTO needs_you_record (kind, subject_id, launch_id, raised_at) "
            "SELECT ?, r.plan_id, NULL, r.first_requested_at "
            "FROM workflow_plan_request AS r "
            "WHERE r.plan_id = ? AND NOT EXISTS ("
            "SELECT 1 FROM needs_you_record AS n "
            "WHERE n.kind = ? AND n.subject_id = r.plan_id"
            ") "
            + approval_guard
            + "ON CONFLICT (kind, subject_id) WHERE closed_at IS NULL DO NOTHING",
            (kind, plan_id, kind),
        )
        if cursor.rowcount and cursor.lastrowid is not None:
            inserted += 1
            record_id = cursor.lastrowid
            _journal_opened(
                conn,
                record_id,
                kind=kind,
                item_id=plan_id,
                raised_at=first_requested_at,
                source=SOURCE_BACKFILL,
            )
    return inserted


def open_plan_records(conn: sqlite3.Connection) -> List[NeedsYouRecord]:
    """Return open ``plan_approval`` rows that still have no approval, oldest first.

    This is the reference reader for open plan items: truth is computed by joining against
    ``workflow_plan_approval`` so a late reconcile never reports an approved plan as open.
    Nothing calls this function yet outside tests.
    """
    rows = conn.execute(
        "SELECT r.id, r.kind, r.subject_id, r.launch_id, r.raised_at, "
        "r.closed_at, r.outcome, r.closed_via, r.closed_by "
        "FROM needs_you_record AS r "
        "WHERE r.kind = ? "
        "AND r.closed_at IS NULL "
        "AND NOT EXISTS ("
        "SELECT 1 FROM workflow_plan_approval AS a WHERE a.plan_id = r.subject_id"
        ") "
        "ORDER BY r.raised_at ASC, r.subject_id ASC",
        (KIND_PLAN_APPROVAL,),
    ).fetchall()
    return [NeedsYouRecord(*row) for row in rows]
