"""The refused-plan record: which plans are waiting for a person (issue #1669, ``needs-you``).

A refused script start writes no run row, on purpose, and an approval gets a row only once it is
granted (``approval_store``). So a plan that waits for a person leaves no durable trace, and a list
of "what needs me" has nothing to show for it. This module is that trace. ``record_refusal``
also writes a second table, ``needs_you_record``: in the same transaction it opens a
``plan_approval`` row for an unapproved plan and closes open rows whose plan is now approved, and,
with the event journal on, appends a ``needs_you.*`` event to ``cao_events`` for each.

One row per refused ``plan_id``: the workflow name, and the first and last time it was refused. A
request is OPEN while ``workflow_plan_approval`` has no row for the same ``plan_id``. Nothing here
decides anything about execution, and the gate never reads this table: ``approval_store`` stays the
only authority on whether a plan is approved. Nothing deletes a row. An edited plan has a new
``plan_id``, so its old request stays listed until that old plan is approved or the rows are pruned
in a later change; that is intended for this first step.

The record holds no plan content, input, prompt or answer. ``workflow_name`` is the operator's own
label for the workflow, which the refusal already shows.

``plan_id`` is opaque, as in ``approval_store``: stored and compared verbatim.
"""

import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import List

from cli_agent_orchestrator.clients.database import (
    _ensure_needs_you_record_schema,
    _migrate_workflow_plan_approval,
    _migrate_workflow_plan_request,
)
from cli_agent_orchestrator.constants import DATABASE_FILE
from cli_agent_orchestrator.services import event_store, needs_you_record
from cli_agent_orchestrator.services.settings_service import get_event_settings
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PlanRequest:
    """One open ``workflow_plan_request`` row. Frozen: a request is a record, not a state."""

    plan_id: str
    workflow_name: str
    first_requested_at: str
    last_requested_at: str


def _now() -> str:
    """UTC ISO timestamp, the same convention as ``approval_store`` so the two compare alike."""
    return datetime.now(timezone.utc).isoformat()


def _connect() -> sqlite3.Connection:
    """Open a connection with both tables present.

    The migrators run on every connect for the reason ``approval_store._connect`` gives: several test
    modules repoint ``DATABASE_FILE`` mid-process, and a missing table would read as "nothing
    waiting". Both are idempotent ``CREATE TABLE IF NOT EXISTS``. The approval table is created too,
    because the open-request query joins against it. The caller owns the connection and closes it.
    """
    from cli_agent_orchestrator.clients.schema_migrations import (
        connect_checked,
        require_writable_path,
    )

    if require_writable_path(DATABASE_FILE) < 2:
        _migrate_workflow_plan_approval()
        _migrate_workflow_plan_request()
    return connect_checked(DATABASE_FILE)


def record_refusal(plan_id: str, workflow_name: str) -> None:
    """Remember that ``plan_id`` was refused, once per plan.

    The first refusal inserts the row. A repeat moves only ``last_requested_at`` (never backwards,
    so a slower writer that lands late cannot undo a newer time) and keeps the first workflow name
    and the first time. In the same transaction, inside a savepoint, opens a ``needs_you_record``
    row if the plan is still unapproved and reconciles any open plan records whose approval has
    already landed. A fault contained within the savepoint is logged and rolled back to the
    savepoint so the request upsert still commits. A fault that closes the whole SQLite
    transaction (such as disk full, I/O error, out of memory, or a transaction-aborting busy
    error) rolls back the request upsert too and is re-raised so the gate's wrapper logs the real
    loss and carries on.

    With the event journal on (``events.enabled``, read once here), the savepoint also appends a
    ``needs_you.opened`` or ``needs_you.closed`` event for each record row it opens or closes, so a
    failed event write undoes the record write with it and leaves the request upsert in place.
    With the journal off, ``cao_events`` is not touched.
    """
    journal = get_event_settings()["enabled"] is True
    now = _now()
    with closing_transaction(_connect()) as conn:
        inserted = conn.execute(
            "INSERT INTO workflow_plan_request "
            "(plan_id, workflow_name, first_requested_at, last_requested_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT DO NOTHING",
            (plan_id, workflow_name, now, now),
        )
        if not inserted.rowcount:
            conn.execute(
                "UPDATE workflow_plan_request SET last_requested_at = MAX(last_requested_at, ?) "
                "WHERE plan_id = ?",
                (now, plan_id),
            )
        row = conn.execute(
            "SELECT first_requested_at FROM workflow_plan_request WHERE plan_id = ?",
            (plan_id,),
        ).fetchone()
        first_requested_at = row[0] if row is not None else now
        conn.execute("SAVEPOINT needs_you_record_write")
        try:
            _ensure_needs_you_record_schema(conn)
            if journal:
                event_store.migrate(conn)
                needs_you_record.record_plan_refusal(
                    conn,
                    plan_id,
                    first_requested_at=first_requested_at,
                    refused_at=now,
                    journal=True,
                )
                needs_you_record.reconcile_plan_approvals(conn, journal=True)
            else:
                needs_you_record.record_plan_refusal(
                    conn, plan_id, first_requested_at=first_requested_at, refused_at=now
                )
                needs_you_record.reconcile_plan_approvals(conn)
        except Exception as exc:  # noqa: BLE001 — record failure must not undo the request upsert
            try:
                conn.execute("ROLLBACK TO SAVEPOINT needs_you_record_write")
                conn.execute("RELEASE SAVEPOINT needs_you_record_write")
            except sqlite3.Error:
                pass
            if not conn.in_transaction:
                raise
            logger.warning(
                "Could not update needs_you_record for plan_id %s: %s",
                plan_id,
                type(exc).__name__,
            )
        else:
            conn.execute("RELEASE SAVEPOINT needs_you_record_write")


def list_open() -> List[PlanRequest]:
    """The requests whose plan has no approval, oldest first.

    Ordered by first request, then plan id, so the order is the same every time. Raises
    ``sqlite3.Error`` on a database fault: an unreadable store is not an empty list.
    """
    with closing_transaction(_connect()) as conn:
        rows = conn.execute(
            "SELECT r.plan_id, r.workflow_name, r.first_requested_at, r.last_requested_at "
            "FROM workflow_plan_request AS r "
            "WHERE NOT EXISTS ("
            "SELECT 1 FROM workflow_plan_approval AS a WHERE a.plan_id = r.plan_id"
            ") ORDER BY r.first_requested_at ASC, r.plan_id ASC"
        ).fetchall()
    return [PlanRequest(*row) for row in rows]
