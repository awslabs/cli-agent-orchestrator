"""Task state machine. The row and its task-local history commit atomically."""

import hashlib
import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import cast

from cli_agent_orchestrator import constants
from cli_agent_orchestrator.clients.database import _migrate_tasks
from cli_agent_orchestrator.clients.schema_migrations import (
    has_column,
    legacy_public_row,
    local_owner,
)
from cli_agent_orchestrator.models.task import TaskInput, WorkerReport, WorkerStatus
from cli_agent_orchestrator.services import event_store, task_events
from cli_agent_orchestrator.services.done_checks import (
    APPROVAL_POLICY,
    accepted_facts,
    baseline_facts,
    baseline_leaves,
    current_assignment,
    current_report,
    evaluate_facts,
    read_facts,
    validate_check,
    with_baseline,
)

JSON_FIELDS = ("depends_on", "done_check", "evidence", "correlation")
_PUBLIC_FIELDS = (
    "id title expected_output working_directory owner assignee state worker_status depends_on "
    "done_check check_hash approved_by check_result check_event_id evidence correlation version "
    "tenant_id owner_id created_at updated_at"
).split()
TERMINAL_STATES = frozenset({"done", "cancelled"})
NON_FINAL_STATES = frozenset({"draft", "waiting", "ready", "assigned", "held"})
WORKER_STATUSES = frozenset({"working", "blocked", "needs_input", "reported_done"})
ACCEPTANCE_TRUST_WITHOUT_AUTH = "advisory"
# Match the sqlite3.connect default busy timeout so task writes tolerate ordinary contention.
DB_BUSY_TIMEOUT_SECONDS = 5.0


def migrate() -> None:
    from cli_agent_orchestrator.clients.schema_migrations import require_writable_path

    if require_writable_path(constants.DATABASE_FILE) < 2:
        _migrate_tasks()
    with _db(write=True) as conn:
        event_store.migrate(conn)


@contextmanager
def _db(write: bool = False):
    from cli_agent_orchestrator.clients.schema_migrations import connect_checked

    conn = connect_checked(constants.DATABASE_FILE, timeout=DB_BUSY_TIMEOUT_SECONDS)
    conn.row_factory = sqlite3.Row
    try:
        if write:
            conn.execute("BEGIN IMMEDIATE")
        yield conn
        if write:
            conn.commit()
    except BaseException:
        if write:
            conn.rollback()
        raise
    finally:
        conn.close()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _row_to_task(row: sqlite3.Row) -> dict:
    result = legacy_public_row(row, _PUBLIC_FIELDS)
    for field in JSON_FIELDS:
        result[field] = json.loads(result[field]) if result[field] is not None else None
    return result


def _get(conn, task_id: str) -> dict:
    row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if row is None:
        raise KeyError("task not found")
    return _row_to_task(row)


def get(task_id: str) -> dict:
    with _db() as conn:
        return _get(conn, task_id)


def list_tasks() -> list[dict]:
    with _db() as conn:
        return [
            _row_to_task(row)
            for row in conn.execute("SELECT * FROM tasks ORDER BY created_at DESC")
        ]


def _update(conn, task: dict, actor: str, kind: str | None, payload: dict, **changes) -> dict:
    version = task["version"] + 1
    changes.update(version=version, updated_at=_now())
    assignments = ", ".join(f"{field}=?" for field in changes)
    values = [
        json.dumps(value, sort_keys=True) if field in JSON_FIELDS and value is not None else value
        for field, value in changes.items()
    ]
    cursor = conn.execute(
        f"UPDATE tasks SET {assignments} WHERE id=? AND version=?",
        (*values, task["id"], task["version"]),
    )
    if cursor.rowcount != 1:
        raise ValueError("stale task version")
    if kind is not None:
        task_events.record(conn, kind, task["id"], actor, payload)
    return _get(conn, task["id"])


def _require_owner(task: dict, actor: str, channel: str = "api") -> None:
    if actor != task["owner"] and (APPROVAL_POLICY != "owner_or_cli" or channel != "cli"):
        raise PermissionError("only the owner or advisory CLI may change this task")


def _provenance(channel: str) -> dict:
    return {"channel": "cli", "trust": ACCEPTANCE_TRUST_WITHOUT_AUTH} if channel == "cli" else {}


def _require_version(task: dict, version: int | None) -> None:
    if version is not None and version != task["version"]:
        raise ValueError("stale task version")


def _dependencies(conn, depends_on: list[str], task_id: str) -> bool:
    if len(set(depends_on)) != len(depends_on):
        raise ValueError("duplicate dependency")

    def reaches(current: str, visited: set[str]) -> bool:
        if current == task_id:
            return True
        if current in visited:
            return False
        visited.add(current)
        try:
            parent = _get(conn, current)
        except KeyError as exc:
            raise ValueError("unknown dependency") from exc
        return any(reaches(item, visited) for item in parent["depends_on"])

    for dependency in depends_on:
        if reaches(dependency, set()):
            raise ValueError("dependency cycle")
    return all(_get(conn, dependency)["state"] == "done" for dependency in depends_on)


def create(
    title: str,
    expected_output: str,
    *,
    actor: str,
    working_directory: str,
    depends_on: list[str] | None = None,
    correlation: dict[str, str] | None = None,
) -> dict:
    data = TaskInput(
        title=title,
        expected_output=expected_output,
        working_directory=working_directory,
        depends_on=depends_on or [],
        correlation=correlation or {},
    )
    root = Path(data.working_directory).resolve(strict=True)
    if not root.is_dir() or root in {Path(root.anchor), Path.home().resolve()}:
        raise ValueError("working_directory must be a bounded directory")
    task_id = str(uuid.uuid4())
    with _db(write=True) as conn:
        _dependencies(conn, data.depends_on, task_id)
        now = _now()
        owned = has_column(conn, "tasks", "owner_principal_id")
        owner_columns = ",tenant_id,owner_principal_id" if owned else ""
        owner_values = ",?,?" if owned else ""
        conn.execute(
            "INSERT INTO tasks (id,title,expected_output,working_directory,owner,state,"
            f"depends_on,evidence,correlation,created_at,updated_at{owner_columns}) "
            f"VALUES (?,?,?,?,?,?,?,?,?,?,?{owner_values})",
            (
                task_id,
                data.title,
                data.expected_output,
                str(root),
                actor,
                "draft",
                json.dumps(data.depends_on),
                "[]",
                json.dumps(data.correlation),
                now,
                now,
                *(local_owner(conn) if owned else ()),
            ),
        )
        task_events.record(
            conn, "task.created", task_id, actor, {"dependencies": len(data.depends_on)}
        )
        return _get(conn, task_id)


def approve(
    task_id: str, *, actor: str, check: dict, version: int | None = None, channel: str = "api"
) -> dict:
    with _db(write=True) as conn:
        task = _get(conn, task_id)
        _require_owner(task, actor, channel)
        _require_version(task, version)
        if task["state"] != "draft":
            raise ValueError("only a draft may be approved")
        check_hash = validate_check(check, task["working_directory"])
        state = "ready" if _dependencies(conn, task["depends_on"], task_id) else "waiting"
        return _update(
            conn,
            task,
            actor,
            "task.approved",
            {
                "check_hash": check_hash,
                "state": state,
                "approved_by": actor,
                **_provenance(channel),
            },
            state=state,
            done_check=check,
            check_hash=check_hash,
            approved_by=actor,
        )


def change_dependencies(
    task_id: str,
    *,
    actor: str,
    depends_on: list[str],
    version: int | None = None,
    channel: str = "api",
) -> dict:
    with _db(write=True) as conn:
        task = _get(conn, task_id)
        _require_owner(task, actor, channel)
        _require_version(task, version)
        if task["state"] != "draft":
            raise ValueError("dependencies are frozen at approval")
        _dependencies(conn, depends_on, task_id)
        return _update(
            conn,
            task,
            actor,
            "task.dependencies_changed",
            {"count": len(depends_on)},
            depends_on=depends_on,
        )


def request_check_change(task_id: str, *, actor: str, check: dict, channel: str = "api") -> dict:
    with _db(write=True) as conn:
        task = _get(conn, task_id)
        _require_owner(task, actor, channel)
        if task["state"] in {"draft", "done", "cancelled"}:
            raise ValueError("no approved check to change")
        requested_hash = validate_check(check, task["working_directory"])
        return _update(
            conn, task, actor, "task.check_change_requested", {"requested_hash": requested_hash}
        )


def _artifact_baseline(task: dict):
    """Read the artifact facts outside the write lock; ``None`` when the check has no artifact."""
    baseline = baseline_facts(task["done_check"], task["working_directory"])
    return baseline if baseline_leaves(baseline) else None


def _record_baseline(conn, task: dict, actor: str, assignment_id: str, baseline) -> None:
    conn.execute(
        "INSERT INTO task_baselines (task_id,assignment_id,check_hash,facts,created_at) "
        "VALUES (?,?,?,?,?)",
        (
            task["id"],
            assignment_id,
            task["check_hash"],
            json.dumps(baseline, sort_keys=True),
            _now(),
        ),
    )
    leaves = baseline_leaves(baseline)
    payload: dict = {
        "assignment_id": assignment_id,
        "check_hash": task["check_hash"],
        "artifacts": leaves,
    }
    if len(json.dumps(payload).encode()) > event_store.MAX_PAYLOAD_BYTES:
        # Long paths: keep the history bounded by naming each path by its hash.
        payload["artifacts"] = [
            {
                "path_sha256": hashlib.sha256(leaf["path"].encode()).hexdigest(),
                "exists": leaf["exists"],
                "sha256": leaf["sha256"],
            }
            for leaf in leaves
        ]
    task_events.record(conn, "task.baseline_recorded", task["id"], actor, payload)


def assign(task_id: str, *, actor: str, assignee: str, worker_launch_id: int | None = None) -> dict:
    # The artifact baseline is taken at the first assignment, not at approval: a waiting task's
    # dependency may write the same file, and that output must not count as this task's work.
    with _db() as conn:
        original = _get(conn, task_id)
        needs_baseline = original["state"] == "ready" and current_assignment(conn, task_id) is None
    baseline = _artifact_baseline(original) if needs_baseline else None
    with _db(write=True) as conn:
        task = _get(conn, task_id)
        _require_owner(task, actor)
        if task["state"] != "ready" or not assignee:
            raise ValueError("only ready tasks may be assigned")
        first_assignment = current_assignment(conn, task_id) is None
        if first_assignment and task["check_hash"] != original["check_hash"]:
            raise ValueError("stale task version")
        if first_assignment and not needs_baseline:
            baseline = _artifact_baseline(task)
        task = _update(
            conn, task, actor, None, {}, state="assigned", assignee=assignee, worker_status=None
        )
        assignment_id = task_events.record(
            conn,
            "task.assigned",
            task_id,
            actor,
            {"assignee": assignee, "worker_launch_id": worker_launch_id},
        )
        if first_assignment and baseline is not None:
            _record_baseline(conn, task, actor, assignment_id, baseline)
        return task


def report_status(
    task_id: str,
    *,
    actor: str,
    worker_status: str,
    evidence: list[str] | None = None,
    version: int | None = None,
) -> dict:
    if worker_status not in WORKER_STATUSES:
        raise ValueError("invalid worker status")
    with _db(write=True) as conn:
        task = _get(conn, task_id)
        _require_version(task, version)
        if task["state"] != "assigned" or task["assignee"] != actor:
            raise PermissionError("only the assigned worker may report status")
        refs = WorkerReport(
            worker_status=cast(WorkerStatus, worker_status), evidence=evidence or []
        ).evidence
        if any(len(reference) > 200 for reference in refs):
            raise ValueError("evidence references must be short")
        evidence_metadata = [
            {
                "sha256": hashlib.sha256(reference.encode()).hexdigest(),
                "bytes": len(reference.encode()),
            }
            for reference in refs
        ]
        task = _update(
            conn,
            task,
            actor,
            "task.status_reported",
            {"status": worker_status, "evidence_count": len(refs)},
            worker_status=worker_status,
            evidence=evidence_metadata,
        )
    if worker_status == "reported_done":
        return evaluate(task_id, actor=actor)
    return task


def evaluate(task_id: str, *, actor: str) -> dict:
    return _evaluate(task_id, actor=actor, party_only=True)


def _baseline(conn, task_id: str):
    row = conn.execute("SELECT facts FROM task_baselines WHERE task_id=?", (task_id,)).fetchone()
    return json.loads(row[0]) if row else None


def _evaluate(task_id: str, *, actor: str, party_only: bool) -> dict:
    """Run the frozen check. ``party_only=False`` is only for a CLI acceptance just recorded."""

    def refuse(task: dict) -> bool:
        if task["state"] != "assigned":
            return True
        return party_only and actor != task["assignee"] and actor != task["owner"]

    with _db() as conn:
        original = _get(conn, task_id)
    if refuse(original):
        raise PermissionError("only the owner or assigned worker may evaluate an assigned task")
    try:
        artifact_facts = read_facts(
            original["done_check"], original["working_directory"], None, task_id
        )
    except Exception:
        artifact_facts = None
    with _db(write=True) as conn:
        task = _get(conn, task_id)
        if task["version"] != original["version"] or task["state"] != original["state"]:
            raise ValueError("stale task version")
        if refuse(task):
            raise PermissionError("only the owner or assigned worker may evaluate an assigned task")
        try:
            facts = with_baseline(
                task["done_check"],
                accepted_facts(task["done_check"], artifact_facts, conn, task_id),
                _baseline(conn, task_id),
            )
            result = evaluate_facts(task["done_check"], facts)
        except Exception:
            facts, result = None, "unknown"
        event_id = task_events.record(
            conn,
            "task.check_evaluated",
            task_id,
            actor,
            {"result": result, "facts": facts, "check_hash": task["check_hash"]},
        )
        task = _update(
            conn,
            task,
            actor,
            "task.done" if result == "pass" else None,
            {"result": result},
            check_result=result,
            check_event_id=event_id,
            **({"state": "done"} if result == "pass" else {}),
        )
        if result == "pass":
            _release_dependents(conn, task_id, actor)
        return task


def _release_dependents(conn, task_id: str, actor: str) -> None:
    for row in conn.execute("SELECT id FROM tasks WHERE state='waiting'").fetchall():
        dependent = _get(conn, row[0])
        if task_id in dependent["depends_on"] and _dependencies(
            conn, dependent["depends_on"], dependent["id"]
        ):
            _update(conn, dependent, actor, "task.released", {"state": "ready"}, state="ready")


def terminal_ended(terminal_id: str) -> int:
    with _db(write=True) as conn:
        rows = conn.execute(
            "SELECT id FROM tasks WHERE state='assigned' AND assignee=?", (terminal_id,)
        ).fetchall()
        for row in rows:
            task = _get(conn, row[0])
            _update(
                conn,
                task,
                terminal_id,
                "task.released",
                {"reason": "terminal_ended"},
                state="ready",
                assignee=None,
                worker_status=None,
            )
        return len(rows)


def release_orphans() -> int:
    """Return assigned tasks without a live terminal row to ready at startup."""
    with _db(write=True) as conn:
        rows = conn.execute(
            "SELECT tasks.id, tasks.assignee FROM tasks "
            "LEFT JOIN terminals ON terminals.id=tasks.assignee "
            "WHERE tasks.state='assigned' AND terminals.id IS NULL"
        ).fetchall()
        for row in rows:
            task = _get(conn, row[0])
            _update(
                conn,
                task,
                row[1],
                "task.released",
                {"reason": "orphaned_terminal"},
                state="ready",
                assignee=None,
                worker_status=None,
            )
        return len(rows)


def _finish(task_id: str, *, actor: str, target: str, channel: str = "api") -> dict:
    if target not in {"held", "cancelled"}:
        raise ValueError("invalid task transition")
    with _db(write=True) as conn:
        task = _get(conn, task_id)
        _require_owner(task, actor, channel)
        if (
            task["state"] in TERMINAL_STATES
            or task["state"] not in NON_FINAL_STATES
            or task["state"] == target
        ):
            raise ValueError("invalid task transition")
        return _update(
            conn,
            task,
            actor,
            "task." + target,
            {"state": target, **_provenance(channel)},
            state=target,
        )


def hold(task_id: str, *, actor: str, channel: str = "api") -> dict:
    return _finish(task_id, actor=actor, target="held", channel=channel)


def cancel(task_id: str, *, actor: str, channel: str = "api") -> dict:
    return _finish(task_id, actor=actor, target="cancelled", channel=channel)


def accept(task_id: str, *, actor: str, channel: str) -> dict:
    """Accept the current assignment's latest ``reported_done``, then run the frozen check.

    The acceptance covers that report only: a later ``reported_done`` needs a new acceptance.
    """
    if channel != "cli":
        raise PermissionError("person acceptance requires the CLI channel")
    with _db(write=True) as conn:
        task = _get(conn, task_id)
        assignment_id = current_assignment(conn, task_id)
        report_id = current_report(conn, task_id)
        if (
            task["state"] != "assigned"
            or task["worker_status"] != "reported_done"
            or assignment_id is None
            or report_id is None
        ):
            raise ValueError("task not open for acceptance")
        who = actor
        now = _now()
        inserted = conn.execute(
            "INSERT OR IGNORE INTO task_assignment_acceptances "
            "(task_id,assignment_id,report_id,who,channel,trust,created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (task_id, assignment_id, report_id, who, channel, ACCEPTANCE_TRUST_WITHOUT_AUTH, now),
        )
        if inserted.rowcount:
            task_events.record(
                conn,
                "task.accepted",
                task_id,
                actor,
                {
                    "channel": channel,
                    "trust": ACCEPTANCE_TRUST_WITHOUT_AUTH,
                    "assignment_id": assignment_id,
                    "report_id": report_id,
                },
            )
        else:
            row = conn.execute(
                "SELECT created_at FROM task_assignment_acceptances "
                "WHERE task_id=? AND assignment_id=? AND report_id=? AND who=?",
                (task_id, assignment_id, report_id, who),
            ).fetchone()
            now = row[0]
    evaluated = _evaluate(task_id, actor=actor, party_only=False)
    return {
        "who": who,
        "channel": channel,
        "trust": ACCEPTANCE_TRUST_WITHOUT_AUTH,
        "accepted_at": now,
        "assignment_id": assignment_id,
        "report_id": report_id,
        "state": evaluated["state"],
        "check_result": evaluated["check_result"],
    }
