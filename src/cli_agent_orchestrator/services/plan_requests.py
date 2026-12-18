"""The refused-plan record: which plans are waiting for a person (issue #1669, ``needs-you``).

A refused script start writes no run row, on purpose, and an approval gets a row only once it is
granted (``approval_store``). So a plan that waits for a person leaves no durable trace, and a list
of "what needs me" has nothing to show for it. This module is that trace, and nothing more.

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

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import List

from cli_agent_orchestrator.clients.database import (
    _migrate_workflow_plan_approval,
    _migrate_workflow_plan_request,
)
from cli_agent_orchestrator.constants import DATABASE_FILE
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction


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
    _migrate_workflow_plan_approval()
    _migrate_workflow_plan_request()
    return sqlite3.connect(str(DATABASE_FILE))


def record_refusal(plan_id: str, workflow_name: str) -> None:
    """Remember that ``plan_id`` was refused, once per plan.

    The first refusal inserts the row. A repeat moves only ``last_requested_at`` (never backwards,
    so a slower writer that lands late cannot undo a newer time) and keeps the first workflow name
    and the first time. Raises on a database fault; the gate's wrapper logs it and carries on.
    """
    now = _now()
    with closing_transaction(_connect()) as conn:
        conn.execute(
            "INSERT INTO workflow_plan_request "
            "(plan_id, workflow_name, first_requested_at, last_requested_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(plan_id) DO UPDATE SET last_requested_at = "
            "MAX(last_requested_at, excluded.last_requested_at)",
            (plan_id, workflow_name, now, now),
        )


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
