"""Task-local transactional history, mirrored into the durable event store when enabled."""

import json
import uuid
from datetime import datetime, timezone

from cli_agent_orchestrator.models.event_store import (
    EXTENSION_KINDS,
    TaskEvent,
    register_namespace,
)
from cli_agent_orchestrator.services import event_store
from cli_agent_orchestrator.services.settings_service import get_event_settings

if "task" not in EXTENSION_KINDS:
    register_namespace("task", TaskEvent)

EVENT_KINDS = frozenset(
    {
        "task.created",
        "task.approved",
        "task.assigned",
        "task.status_reported",
        "task.check_evaluated",
        "task.done",
        "task.held",
        "task.cancelled",
        "task.check_change_requested",
        "task.dependencies_changed",
        "task.released",
        "task.accepted",
        "task.baseline_recorded",
    }
)


def record(conn, kind: str, task_id: str, actor: str, payload: dict) -> str:
    """Append metadata in the caller's transaction, never a message or file body."""
    if kind not in EVENT_KINDS:
        raise ValueError("unsupported task event")
    event_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO task_events (id, task_id, kind, actor, created_at, payload) VALUES (?, ?, ?, ?, ?, ?)",
        (
            event_id,
            task_id,
            kind,
            actor,
            datetime.now(timezone.utc).isoformat(),
            json.dumps(payload, sort_keys=True),
        ),
    )
    if get_event_settings()["enabled"]:
        version, state = conn.execute(
            "SELECT version, state FROM tasks WHERE id=?", (task_id,)
        ).fetchone()
        mirror = {"task_id": task_id, "kind": kind, "version": version, "state": state}
        for field in ("status", "result"):
            if field in payload:
                mirror[field] = str(payload[field])[:48]
        if "worker_launch_id" in payload:
            mirror["worker_launch_id"] = payload["worker_launch_id"]
        if "facts" in payload:
            mirror["facts_summary"] = json.dumps(payload["facts"], sort_keys=True)[:512]
        event_store.append(
            kind,
            payload=mirror,
            conn=conn,
            subject_type="task",
            subject_id=task_id,
            actor_type="task_actor",
            actor_id=actor,
        )
    return event_id
