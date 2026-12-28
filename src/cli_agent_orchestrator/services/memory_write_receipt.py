"""Durable, content-free write receipts tied to the originating worker."""

import json
import re
import unicodedata
from typing import Optional

from cli_agent_orchestrator.clients import database

OPEN = "[CAO memory receipt]"
CLOSE = "[/CAO memory receipt]"
_DELIMITER = re.compile(r"\[\s*(?:(/)\s*)?CAO\s+memory\s+receipt\s*\]", re.IGNORECASE)
RECEIPT_LIMIT = 50
_CONFUSABLES = str.maketrans(
    "СсАаОоМмЕеРрТтІіΑαΟοΜμΕεΡρΤτΙιΝνΥυ",
    "CcAaOoMmEePpTtIiAaOoMmEePpTtIiNnYy",
)


class MemoryReceiptUnavailable(Exception):
    pass


def mark_receipt_unavailable(terminal_id: str, session_factory=None) -> None:
    with (session_factory or database.SessionLocal)() as db:
        db.add(
            database.MemoryWriteEventModel(
                terminal_id=terminal_id, key="", scope="", op="unavailable"
            )
        )
        db.commit()


def record_event(db, terminal_id: str, key: str, scope: str, op: str, undo: Optional[str]):
    db.add(
        database.MemoryWriteEventModel(
            terminal_id=terminal_id, key=key, scope=scope, op=op, undo=undo
        )
    )


def record_after_store(
    terminal_id: str, key: str, scope: str, op: str, undo: Optional[str], session_factory=None
):
    with (session_factory or database.SessionLocal)() as db:
        record_event(db, terminal_id, key, scope, op, undo)
        db.commit()


def read_receipt(terminal_id: str, after_id: int = 0) -> list[dict[str, str]]:
    with database.SessionLocal() as db:
        return receipt_in_session(db, terminal_id, after_id)


def receipt_in_session(db, terminal_id: str, after_id: int = 0) -> list[dict[str, str]]:
    receipt, _ = receipt_with_watermark_in_session(db, terminal_id, after_id)
    return receipt


def receipt_with_watermark_in_session(
    db, terminal_id: str, after_id: int = 0
) -> tuple[list[dict[str, str]], int]:
    failure = (
        db.query(database.MemoryWriteEventModel.id)
        .filter(database.MemoryWriteEventModel.terminal_id == terminal_id)
        .filter(database.MemoryWriteEventModel.id > after_id)
        .filter(database.MemoryWriteEventModel.op == "unavailable")
        .first()
    )
    if failure:
        raise MemoryReceiptUnavailable("memory receipt event missing")
    rows = (
        db.query(database.MemoryWriteEventModel)
        .filter(database.MemoryWriteEventModel.terminal_id == terminal_id)
        .filter(database.MemoryWriteEventModel.id > after_id)
        .order_by(database.MemoryWriteEventModel.id)
        .limit(RECEIPT_LIMIT + 1)
        .all()
    )
    receipt = [
        {
            "key": row.key,
            "scope": row.scope,
            "op": row.op,
            **({"undo": row.undo} if row.undo else {}),
        }
        for row in rows[:RECEIPT_LIMIT]
    ]
    if len(rows) > RECEIPT_LIMIT:
        receipt.append({"truncated": "at least 1"})
    return receipt, rows[min(len(rows), RECEIPT_LIMIT) - 1].id if rows else after_id


def latest_event_id(db, terminal_id: str) -> int:
    row = (
        db.query(database.MemoryWriteEventModel.id)
        .filter(database.MemoryWriteEventModel.terminal_id == terminal_id)
        .order_by(database.MemoryWriteEventModel.id.desc())
        .first()
    )
    return row[0] if row else 0


def neutralize_receipt_delimiters(text: str) -> str:
    normalized = []
    offsets = []
    for position, character in enumerate(text):
        if unicodedata.category(character) == "Cf":
            continue
        for folded in unicodedata.normalize("NFKC", character).translate(_CONFUSABLES):
            normalized.append(folded)
            offsets.append(position)
    result: list[str] = []
    previous = 0
    for match in _DELIMITER.finditer("".join(normalized)):
        start, end = offsets[match.start()], offsets[match.end() - 1] + 1
        result.extend(
            (text[previous:start], "[text: " + (match.group(1) or "") + "memory receipt]")
        )
        previous = end
    result.append(text[previous:])
    return "".join(result)


def append_unavailable(text: str) -> str:
    return f"{neutralize_receipt_delimiters(text)}\n{OPEN}\nmemory_receipt_unavailable\n{CLOSE}"


def append_receipt_block(text: str, receipt: list[dict[str, str]]) -> str:
    safe_text = neutralize_receipt_delimiters(text)
    payload = json.dumps(receipt, ensure_ascii=True, separators=(",", ":"))
    return f"{safe_text}\n{OPEN}\nmemory_written: {payload}\n{CLOSE}"
