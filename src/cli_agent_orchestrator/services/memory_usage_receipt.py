"""Content-free receipts of the notes agents use (``memory.usage_receipt.enabled``).

This module writes and prunes two tables and nothing else. It never sees note text,
never touches a note and is never read by recall, injection, ranking or expiry.
Every write has its own connection and a short lock wait. :func:`record` never
raises: a receipt that cannot be written is counted, and the next one that can be
written also writes a ``gap`` row with that count.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterator, Optional, Sequence, Union

from cli_agent_orchestrator import constants
from cli_agent_orchestrator.clients.schema_migrations import has_column
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

logger = logging.getLogger(__name__)

BUSY_TIMEOUT_MS = 250
# Forgetting and the sweep are not reads, so they may ask for the lock again: about 5 s in all,
# or twice that for the sweep, whose commit has a wait of its own.
LOCK_ATTEMPTS = 20
NOTES_PER_EVENT = 50
EVENTS_PER_TERMINAL = 2_000
# Each total holds for the note rows and, because an empty recall has none, for the events too.
MAX_NOTE_ROWS = 300_000
# Apart from the local rows: a remote node can claim any number of terminal ids.
MAX_REMOTE_NOTE_ROWS = 50_000
RETENTION_DAYS = 90
MAX_IDENTITY_CHARS = 128

# (key, scope, scope_id, source_kind): the memory service's full identity of a note.
NoteIdentity = tuple[str, str, Optional[str], str]

_TERMINAL_ID_RE = re.compile(r"[a-f0-9]{8}")
# Never saved, so once this process ends nobody can test a guessed query against a mark.
_QUERY_SALT = secrets.token_bytes(32)
_lost = 0
_lost_lock = threading.Lock()


def stored_scope_id(scope: str, scope_id: Optional[str]) -> Optional[str]:
    """The scope id as a receipt stores it.

    A session note's scope id is the session name and an agent note's is the profile
    name. Receipts hold neither, so those two become a digest that still tells two
    notes apart. A project id is stored as it is. Global and federated notes have no
    scope id, whatever a caller passes.
    """
    if scope_id is None or scope in ("global", "federated"):
        return None
    if scope in ("session", "agent"):
        return hashlib.sha256(f"{scope}:{scope_id}".encode("utf-8")).hexdigest()[:16]
    return scope_id[:MAX_IDENTITY_CHARS]


def _query_mark(terminal_id: Optional[str], query: Optional[str]) -> Optional[str]:
    """A mark that repeats when one terminal asks the same again in this process.

    ``None`` without a query, or without a terminal: then nothing says that two recalls
    came from the same caller.
    """
    words = " ".join((query or "").split()).casefold()
    if not words or terminal_id is None:
        return None
    asked = f"{terminal_id}:{words}".encode("utf-8", "replace")
    return hmac.new(_QUERY_SALT, asked, hashlib.sha256).hexdigest()[:16]


def _stamp(moment: datetime) -> str:
    """UTC in the text form SQLAlchemy's ``DateTime`` stores, so the two compare."""
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")


@contextmanager
def _transaction(
    database_file: Union[str, Path], *, write: bool = True, own_commit_wait: bool = False
) -> Iterator[sqlite3.Connection]:
    """One transaction that waits at most ``BUSY_TIMEOUT_MS`` for locks in all.

    ``mode=rw`` never creates a database. With ``write=False`` it doesn't ask for the
    write lock, so another writer doesn't hold it up. With ``own_commit_wait=True`` the
    commit may wait ``BUSY_TIMEOUT_MS`` again, for work that can use up the first wait.
    """
    deadline = time.monotonic() + BUSY_TIMEOUT_MS / 1000
    from cli_agent_orchestrator.clients.schema_migrations import require_writable

    connection = sqlite3.connect(
        f"{Path(database_file).resolve().as_uri()}?mode=rw",
        uri=True,
        timeout=BUSY_TIMEOUT_MS / 1000,
        isolation_level=None,
    )
    try:
        require_writable(connection, Path(database_file))
    except BaseException:
        connection.close()
        raise
    with closing_transaction(connection):
        connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield connection
        # The commit can wait too, for a reader. It gets only what is left.
        if not own_commit_wait:
            left_ms = max(0, int((deadline - time.monotonic()) * 1000))
            connection.execute(f"PRAGMA busy_timeout = {left_ms}")


def count_lost(error: Exception) -> None:
    """Count one receipt that could not be written. Logs the error's type only."""
    global _lost
    with _lost_lock:
        _lost += 1
    logger.warning("Memory usage receipt not recorded: %s", type(error).__name__)


def _insert_event(
    connection: sqlite3.Connection,
    kind: str,
    *,
    terminal_id: Optional[str],
    origin: str,
    result_count: int,
    outcome: str,
    result_bytes: Optional[int] = None,
    mode: Optional[str] = None,
    detail: Optional[str] = None,
    query_mark: Optional[str] = None,
) -> Optional[int]:
    gap = kind == "gap" and outcome == "write_failed"
    unowned = gap and has_column(connection, "memory_usage_events", "owner_principal_id")
    columns, values = (", tenant_id, owner_principal_id", ", NULL, NULL") if unowned else ("", "")
    return connection.execute(
        "INSERT INTO memory_usage_events "
        "(kind, terminal_id, origin, mode, detail, query_mark, "
        f"result_count, result_bytes, outcome, created_at{columns}) "
        f"VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?{values})",
        (
            kind,
            terminal_id,
            origin,
            mode,
            detail,
            query_mark,
            result_count,
            result_bytes,
            outcome,
            _stamp(datetime.now(timezone.utc)),
        ),
    ).lastrowid


def _over_limit(
    connection: sqlite3.Connection, kind: str, terminal_id: Optional[str], origin: str
) -> bool:
    """Whether this terminal is at its limit for ``kind``. If so, count it in its one gap row.

    Each kind has its own limit, so many recalls never push out what was opened.

    Local and remote are counted apart: a remote terminal id is only a claim, so it must
    not use up the limit of the local terminal it names.
    """
    held = connection.execute(
        "SELECT COUNT(*) FROM memory_usage_events "
        "WHERE terminal_id IS ? AND origin = ? AND kind = ?",
        (terminal_id, origin, kind),
    ).fetchone()[0]
    if held < EVENTS_PER_TERMINAL:
        return False
    counted = connection.execute(
        "UPDATE memory_usage_events SET result_count = result_count + 1 "
        "WHERE terminal_id IS ? AND origin = ? AND kind = 'gap' AND outcome = 'over_limit'",
        (terminal_id, origin),
    ).rowcount
    if not counted:
        _insert_event(
            connection,
            "gap",
            terminal_id=terminal_id,
            origin=origin,
            result_count=1,
            outcome="over_limit",
        )
    return True


def record(
    kind: str,
    *,
    terminal_id: Optional[str],
    origin: str,
    notes: Sequence[NoteIdentity],
    result_bytes: Optional[int] = None,
    mode: Optional[str] = None,
    detail: Optional[str] = None,
    query: Optional[str] = None,
) -> None:
    """Write one receipt, and a ``gap`` row for any lost before it. Never raises.

    ``result_count`` is the true number of notes; at most ``NOTES_PER_EVENT`` are named.
    ``query`` is not stored, only its mark.
    """
    global _lost
    with _lost_lock:
        pending, _lost = _lost, 0
    try:
        if terminal_id is not None and not _TERMINAL_ID_RE.fullmatch(terminal_id):
            terminal_id = None
        with _transaction(constants.DATABASE_FILE) as connection:
            if pending:
                _insert_event(
                    connection,
                    "gap",
                    terminal_id=None,
                    origin="local",
                    result_count=pending,
                    outcome="write_failed",
                )
            if _over_limit(connection, kind, terminal_id, origin):
                return
            event_id = _insert_event(
                connection,
                kind,
                terminal_id=terminal_id,
                origin=origin,
                result_count=len(notes),
                result_bytes=result_bytes,
                outcome="ok",
                mode=mode,
                detail=detail,
                query_mark=_query_mark(terminal_id, query),
            )
            connection.executemany(
                "INSERT INTO memory_usage_notes "
                "(event_id, position, key, scope, scope_id, source_kind) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (
                        event_id,
                        position,
                        key[:MAX_IDENTITY_CHARS],
                        scope,
                        stored_scope_id(scope, scope_id),
                        source_kind,
                    )
                    for position, (key, scope, scope_id, source_kind) in enumerate(
                        notes[:NOTES_PER_EVENT], start=1
                    )
                ],
            )
    except Exception as exc:  # noqa: BLE001 — a receipt must not fail the read
        with _lost_lock:
            _lost += pending
        count_lost(exc)


def _maintain(
    database_file: Union[str, Path],
    work: Callable[[sqlite3.Connection], int],
    *,
    write: bool = True,
    own_commit_wait: bool = False,
    attempts: Optional[int] = None,
) -> int:
    """Run ``work`` in one transaction, asking again while the database is busy.

    Returns 0 when there is no database or it has no receipt tables yet.
    """
    if not Path(database_file).is_file():
        return 0
    last = attempts or LOCK_ATTEMPTS
    for attempt in range(1, last + 1):
        try:
            with _transaction(
                database_file, write=write, own_commit_wait=own_commit_wait
            ) as connection:
                if not connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE name = 'memory_usage_notes'"
                ).fetchone():
                    return 0
                return work(connection)
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode & 0xFF != sqlite3.SQLITE_BUSY or attempt == last:
                raise
    return 0


def blank_notes(
    notes: Sequence[NoteIdentity],
    *,
    database_file: Optional[Union[str, Path]] = None,
    attempts: Optional[int] = None,
) -> int:
    """Remove forgotten notes' names from every receipt; the counts stay. May raise.

    Looks first, so notes without receipts never wait for the write lock.
    """
    where = "WHERE key = ? AND scope = ? AND scope_id IS ? AND source_kind = ?"
    stored = [
        (key[:MAX_IDENTITY_CHARS], scope, stored_scope_id(scope, scope_id), source_kind)
        for key, scope, scope_id, source_kind in notes
    ]
    target = database_file or constants.DATABASE_FILE

    def look(connection: sqlite3.Connection) -> int:
        first = f"SELECT 1 FROM memory_usage_notes {where} LIMIT 1"
        return int(any(connection.execute(first, note).fetchone() for note in stored))

    def blank(connection: sqlite3.Connection) -> int:
        return connection.executemany(
            f"UPDATE memory_usage_notes SET key = '', scope_id = NULL {where}", stored
        ).rowcount

    if not _maintain(target, look, write=False, attempts=attempts):
        return 0
    return _maintain(target, blank, attempts=attempts)


def sweep() -> int:
    """Delete events past ``RETENTION_DAYS`` and the oldest over the totals. May raise.

    Local and remote rows have a total each, so remote ones never push out local ones.
    Returns the number of events deleted. Runs whether or not the switch is on.
    """

    def work(connection: sqlite3.Connection) -> int:
        cutoff = _stamp(datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS))
        deleted = 0
        for origin, most in (("local", MAX_NOTE_ROWS), ("remote", MAX_REMOTE_NOTE_ROWS)):
            over = connection.execute(
                "SELECT n.event_id FROM memory_usage_notes n "
                "JOIN memory_usage_events e ON e.id = n.event_id WHERE e.origin = ? "
                "ORDER BY n.event_id DESC, n.position DESC LIMIT 1 OFFSET ?",
                (origin, most),
            ).fetchone()
            too_many = connection.execute(
                "SELECT id FROM memory_usage_events WHERE origin = ? "
                "ORDER BY id DESC LIMIT 1 OFFSET ?",
                (origin, most),
            ).fetchone()
            expired = (origin, cutoff, max(row[0] for row in (over, too_many, (0,)) if row))
            which = "WHERE origin = ? AND (created_at < ? OR id <= ?)"
            connection.execute(
                "DELETE FROM memory_usage_notes WHERE event_id IN "
                f"(SELECT id FROM memory_usage_events {which})",
                expired,
            )
            deleted += connection.execute(
                f"DELETE FROM memory_usage_events {which}", expired
            ).rowcount
        return deleted

    return _maintain(constants.DATABASE_FILE, work, own_commit_wait=True)
