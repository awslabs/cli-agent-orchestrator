"""The durable workflow-gate record (issue #641): where a script run stopped for a person.

``script_runner`` records a gate that a script reached and settles the run
``awaiting_approval``. The process is gone by then, so all that a resume needs is here. Like
``approval_store``, this module decides nothing about execution: a resume passes the approved
names to the script, whose own ``gate()`` call returns or stops again.

An approval is written once and only while the run waits. ``approval_store`` is separate: it
approves a PLAN before a run starts, this approves a point INSIDE one run.
"""

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import List, Optional, Sequence

from cli_agent_orchestrator.clients.database import _migrate_workflow_run_gate
from cli_agent_orchestrator.models.workflow_runtime import RunState
from cli_agent_orchestrator.services.approval_provenance import local_account
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction


@dataclass(frozen=True)
class RunGate:
    """One ``workflow_run_gate`` row. The approval fields are ``None`` while it waits."""

    run_id: str
    gate: str
    summary: Optional[str]
    artifacts: List[str]
    reached_at: str
    approved_at: Optional[str]
    approved_by: Optional[str]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _connect() -> sqlite3.Connection:
    """Open a connection, ensuring the table exists first (see ``approval_store._connect``)."""
    from cli_agent_orchestrator.constants import DATABASE_FILE

    _migrate_workflow_run_gate()
    # The caller owns the connection and closes it (closing_transaction).
    return sqlite3.connect(str(DATABASE_FILE))


def record_reached(
    run_id: str, gate: str, summary: Optional[str], artifacts: Sequence[str]
) -> None:
    """Record that the run stopped at ``gate``. A repeat updates all but the approval, so the
    run's newest ``reached_at`` is where it stopped last."""
    with closing_transaction(_connect()) as conn:
        conn.execute(
            "INSERT INTO workflow_run_gate (run_id, gate, summary, artifacts_json, reached_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(run_id, gate) DO UPDATE SET "
            "summary = excluded.summary, artifacts_json = excluded.artifacts_json, "
            "reached_at = excluded.reached_at",
            (run_id, gate, summary, json.dumps(artifacts), _now()),
        )


def approve(run_id: str, gate: str) -> bool:
    """Approve a gate the run waits at. Returns whether the gate is approved now.

    ``False``: the run stopped last at another gate, or no longer waits, for example because it
    was cancelled. The state is part of the UPDATE, so a cancel cannot land in between. A repeat is
    ``True`` and keeps the first approval. ``approved_by`` is the local account, as for a plan: a
    note about who ran this, not a checked identity.
    """
    with closing_transaction(_connect()) as conn:
        conn.execute(
            "UPDATE workflow_run_gate SET approved_at = ?, approved_by = ? "
            "WHERE run_id = ? AND gate = ? AND approved_at IS NULL "
            "AND reached_at = (SELECT MAX(reached_at) FROM workflow_run_gate WHERE run_id = ?) "
            "AND EXISTS (SELECT 1 FROM workflow_run WHERE run_id = ? AND state = ?)",
            (
                _now(),
                local_account(),
                run_id,
                gate,
                run_id,
                run_id,
                RunState.AWAITING_APPROVAL.value,
            ),
        )
    return gate in approved_gates(run_id)


def get_gates(run_id: str) -> List[RunGate]:
    """Every gate the run has stopped at, the last stop last."""
    with closing_transaction(_connect()) as conn:
        rows = conn.execute(
            "SELECT run_id, gate, summary, artifacts_json, reached_at, approved_at, approved_by "
            "FROM workflow_run_gate WHERE run_id = ? ORDER BY reached_at, gate",
            (run_id,),
        ).fetchall()
    return [RunGate(r[0], r[1], r[2], json.loads(r[3]), *r[4:]) for r in rows]


def approved_gates(run_id: str) -> List[str]:
    """The names of the run's gates that a person approved."""
    return [g.gate for g in get_gates(run_id) if g.approved_at is not None]
