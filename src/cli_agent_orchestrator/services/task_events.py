"""Task-local transactional history, not forwarded to the durable cao_events store."""

import json
import uuid
from datetime import datetime, timezone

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
    return event_id
