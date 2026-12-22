"""Durable, content-free record of items that need a person (issue #1768, slice S1).

Stores lifecycle facts only: ids, kinds, UTC ISO timestamps, outcomes and how an item was closed.
Never stores prompt text, answer text or workflow names (workflow names stay in
``workflow_plan_request``).

A plan row's stored ``closed_at`` can lag an approval until the next refusal or server start,
because approval does not write to this table directly. Any reader of open plan items must
therefore join against ``workflow_plan_approval`` (as :func:`open_plan_records` does) and never
rely on ``closed_at IS NULL`` alone.

Slice S1 covers ``plan_approval`` rows and the ``approved`` outcome only. Later slices add
``worker_question``, dismissal, identity provenance and journal events.
"""

import sqlite3
from dataclasses import dataclass
from typing import FrozenSet, List, Optional

KIND_PLAN_APPROVAL = "plan_approval"
VALID_KINDS: FrozenSet[str] = frozenset({KIND_PLAN_APPROVAL})

OUTCOME_APPROVED = "approved"
VALID_OUTCOMES: FrozenSet[str] = frozenset({OUTCOME_APPROVED})

CLOSED_VIA_APPROVE = "approve"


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


def record_plan_refusal(
    conn: sqlite3.Connection,
    plan_id: str,
    *,
    first_requested_at: str,
    refused_at: str,
) -> bool:
    """Open a ``plan_approval`` row unless one is already open or the plan is already approved.

    Runs inside the caller's SQLite transaction. Uses ``first_requested_at`` as ``raised_at`` only
    when no row exists for the plan yet; when a closed row already exists, uses ``refused_at`` so
    a re-opened item does not inherit time spent closed. Guarding on ``workflow_plan_approval``
    closes the race where an approval commits between the gate's check and this refusal write; the
    partial unique index plus ``ON CONFLICT DO NOTHING`` ensures concurrent servers never open two
    rows for the same plan. Returns ``True`` if a new open row was inserted.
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
    return cursor.rowcount > 0


def reconcile_plan_approvals(conn: sqlite3.Connection) -> int:
    """Close open ``plan_approval`` rows whose plan already has a ``workflow_plan_approval`` row.

    One idempotent statement: already-closed rows are untouched. ``closed_by`` stays NULL because
    ``workflow_plan_approval.approved_by`` is the server's OS account, not an identity claim.
    Returns the number of rows closed.
    """
    kind = validate_kind(KIND_PLAN_APPROVAL)
    outcome = validate_outcome(OUTCOME_APPROVED)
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


def backfill_plan_records(conn: sqlite3.Connection, *, approvals_table: bool = True) -> int:
    """Seed one open row per ``workflow_plan_request`` that has no ``needs_you_record`` row at all.

    Checking for any row (open or closed) guarantees reruns never duplicate closed rows and never
    reopen a closed or dismissed plan. Approvals without a request row are skipped because they
    have no raise time. A request whose approval is no later than its first request is skipped
    too: it was refused only because it raced an approval, which ``record_plan_refusal`` records
    as no row, and seeding it would let reconcile close it before it was raised. Pass
    ``approvals_table=False`` when ``workflow_plan_approval`` does not exist. Returns the number
    of rows inserted.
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
