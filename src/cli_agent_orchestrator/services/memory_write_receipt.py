"""Durable, content-free write receipts tied to the originating worker."""

import json
from typing import Optional

from cli_agent_orchestrator.clients import database

OPEN = "[CAO memory receipt]"
CLOSE = "[/CAO memory receipt]"


class MemoryReceiptWriteError(RuntimeError):
    """The note was saved but its required receipt could not be persisted."""

    error_kind = "memory_receipt_partial_write"


def record_event(db, terminal_id: str, key: str, scope: str, op: str, undo: Optional[str]):
    db.add(
        database.MemoryWriteEventModel(
            terminal_id=terminal_id, key=key, scope=scope, op=op, undo=undo
        )
    )


def record_after_store(
    terminal_id: str, key: str, scope: str, op: str, undo: Optional[str], session_factory=None
):
    try:
        with (session_factory or database.SessionLocal)() as db:
            record_event(db, terminal_id, key, scope, op, undo)
            db.commit()
    except Exception as exc:
        raise MemoryReceiptWriteError("memory saved but receipt could not be persisted") from exc


def read_receipt(terminal_id: str) -> list[dict[str, str]]:
    with database.SessionLocal() as db:
        return receipt_in_session(db, terminal_id)


def receipt_in_session(db, terminal_id: str) -> list[dict[str, str]]:
    rows = (
        db.query(database.MemoryWriteEventModel)
        .filter(database.MemoryWriteEventModel.terminal_id == terminal_id)
        .order_by(database.MemoryWriteEventModel.id)
        .all()
    )
    return [
        {
            "key": row.key,
            "scope": row.scope,
            "op": row.op,
            **({"undo": row.undo} if row.undo else {}),
        }
        for row in rows
    ]


def append_receipt_block(text: str, receipt: list[dict[str, str]]) -> str:
    safe_text = text.replace(OPEN, "[worker text: memory receipt]").replace(
        CLOSE, "[/worker text: memory receipt]"
    )
    payload = json.dumps(receipt, ensure_ascii=True, separators=(",", ":"))
    return f"{safe_text}\n{OPEN}\nmemory_written: {payload}\n{CLOSE}"
