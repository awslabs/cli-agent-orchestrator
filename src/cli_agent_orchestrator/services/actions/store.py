"""The proposals of ``cao act``: one row each, in the table ``act_actions``.

A proposal waits (``asked``) until it has ``ended``, with an outcome. Its title and text are kept
exactly while it waits, and emptied in the same write that ends it. Each change and its ``act`` event
are one transaction. The event has ids and states only.
"""

import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, fields
from typing import Literal, Optional

from pydantic import Field

from cli_agent_orchestrator import constants
from cli_agent_orchestrator.models.event_store import (
    EXTENSION_KINDS,
    EventPayload,
    register_namespace,
)
from cli_agent_orchestrator.services import event_store
from cli_agent_orchestrator.services.settings_service import get_event_settings
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

WAIT_SECONDS = 3 * 24 * 60 * 60
_BUSY_SECONDS = 5.0


class ActEvent(EventPayload):
    action_id: str = Field(max_length=32)
    kind: str = Field(max_length=48)
    state: Literal["asked", "ended"]
    outcome: Optional[Literal["rejected", "expired"]] = None
    launch_id: Optional[int] = None


if "act" not in EXTENSION_KINDS:
    register_namespace("act", ActEvent)


@dataclass(frozen=True)
class Action:
    """One row. The fields are the columns. Times are whole seconds since 1970, in UTC."""

    id: str
    workplace: str
    kind: str
    repo: str
    repo_id: str
    base_ref: str
    base_oid: str
    destination_ref: str
    head_oid: str
    title: str | None
    body: str | None
    launch_id: int | None
    created_at: int
    state: str = "asked"
    outcome: str | None = None
    reason: str | None = None
    ended_at: int | None = None

    @property
    def expires_at(self) -> int:
        return self.created_at + WAIT_SECONDS


_COLUMNS = ", ".join(field.name for field in fields(Action))
# What makes two proposals the same. The base commit moves by itself, so it isn't part of it.
_SAME = ("workplace", "kind", "repo_id", "base_ref", "destination_ref", "head_oid", "title", "body")


class StoreError(Exception):
    """The proposals can't be read or saved. The text says why."""


class Unclear(StoreError):
    """Nobody can tell now whether a proposal was saved."""


def migrate(connection: sqlite3.Connection) -> None:
    """Add the table. There is no CHECK on the state, because SQLite can't change one later."""
    connection.execute("""CREATE TABLE IF NOT EXISTS act_actions (
            id TEXT PRIMARY KEY, workplace TEXT NOT NULL, kind TEXT NOT NULL,
            repo TEXT NOT NULL, repo_id TEXT NOT NULL,
            base_ref TEXT NOT NULL, base_oid TEXT NOT NULL,
            destination_ref TEXT NOT NULL, head_oid TEXT NOT NULL,
            title TEXT, body TEXT, launch_id INTEGER, created_at INTEGER NOT NULL,
            state TEXT NOT NULL, outcome TEXT, reason TEXT, ended_at INTEGER
        )""")


def prepare(make: bool = False) -> bool:
    """Whether there is a table to work with. ``make`` adds it, and CAO's database if needed."""
    from cli_agent_orchestrator.clients.database import init_db

    known = "SELECT 1 FROM sqlite_master WHERE name = 'act_actions'"
    ready = constants.DATABASE_FILE.exists()
    if ready:
        with _open() as connection:
            ready = connection.execute(known).fetchone() is not None
    if make and not ready:
        init_db()
        with _open() as connection:
            migrate(connection)
    # It holds the texts, so other users must not read it.
    if (make or ready) and constants.DATABASE_FILE.stat().st_mode & 0o077:
        raise StoreError("other users can read CAO's database file; make it private: chmod 600")
    return make or ready


@contextmanager
def _open(write: bool = False) -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(str(constants.DATABASE_FILE), timeout=_BUSY_SECONDS)
    with closing_transaction(connection):
        connection.row_factory = sqlite3.Row
        if write:
            connection.execute("PRAGMA secure_delete = ON")  # No promise: copies can be elsewhere.
            connection.execute("BEGIN IMMEDIATE")
        yield connection


def _record(connection: sqlite3.Connection, action: Action) -> None:
    if not get_event_settings()["enabled"]:
        return
    payload = {"action_id": action.id, "kind": action.kind, "state": action.state}
    optional = {"outcome": action.outcome, "launch_id": action.launch_id}
    event_store.append_transactional(
        f"act.{action.state}",
        conn=connection,
        payload={**payload, **{key: value for key, value in optional.items() if value is not None}},
        subject_type="act",
        subject_id=action.id,
    )


def _find(
    connection: sqlite3.Connection, where: str, *values: object, texts: bool = False
) -> list[Action]:
    """The rows, oldest first. The title and the text are read only if they are asked for."""
    columns = _COLUMNS if texts else _COLUMNS.replace("title, body", "NULL AS title, NULL AS body")
    query = f"SELECT {columns} FROM act_actions WHERE {where} ORDER BY created_at, id"
    return [Action(**dict(row)) for row in connection.execute(query, values)]


def _end(
    connection: sqlite3.Connection, action_id: str, outcome: str, now: int, reason: str | None
) -> Action | None:
    """End a proposal that waits. None if it doesn't."""
    changed = connection.execute(
        "UPDATE act_actions SET state = 'ended', outcome = ?, reason = ?, ended_at = ?, "
        "title = NULL, body = NULL WHERE id = ? AND state = 'asked'",
        (outcome, reason, now, action_id),
    )
    if changed.rowcount != 1:
        return None
    [ended] = _find(connection, "id = ?", action_id)
    _record(connection, ended)
    return ended


def _expire(connection: sqlite3.Connection, now: int) -> None:
    for old in _find(connection, "state = 'asked' AND created_at <= ?", now - WAIT_SECONDS):
        _end(connection, old.id, "expired", now, None)


def _same(connection: sqlite3.Connection, action: Action) -> Action | None:
    same = " AND ".join(f"{name} IS ?" for name in _SAME)
    values = [getattr(action, name) for name in _SAME]
    found = _find(connection, f"state = 'asked' AND {same}", *values, texts=True)
    return found[0] if found else None


def find_same(action: Action) -> Action | None:
    """The proposal with the same content that waits already."""
    with _open() as connection:
        return _same(connection, action)


def save(action: Action) -> Action:
    """Save a proposal. If the same one waits already, nothing is saved and that one is returned."""
    values = asdict(action)
    with _open(write=True) as connection:
        _expire(connection, action.created_at)
        if found := _same(connection, action):
            return found
        marks = ", ".join(f":{name}" for name in values)
        connection.execute(f"INSERT INTO act_actions ({_COLUMNS}) VALUES ({marks})", values)
        _record(connection, action)
    return action


def reject(action_id: str, reason: str | None) -> Action | None:
    """End a proposal. None if it doesn't wait (any more)."""
    now = int(time.time())
    with _open(write=True) as connection:
        _expire(connection, now)
        return _end(connection, action_id, "rejected", now, reason)


def expire() -> None:
    """End the proposals that waited too long. Nothing is written if there are none."""
    now = int(time.time())
    if any(action.expires_at <= now for action in waiting()):
        with _open(write=True) as connection:
            _expire(connection, now)


def waiting() -> list[Action]:
    """The proposals that wait, without their title and text."""
    with _open() as connection:
        return _find(connection, "state = 'asked'")


def get(action_id: str) -> Action | None:
    """One proposal in full, also one that has ended."""
    with _open() as connection:
        return next(iter(_find(connection, "id = ?", action_id, texts=True)), None)


def is_used(action_id: str) -> bool:
    """Whether a proposal of any workplace has this id, also one that has ended."""
    return get(action_id) is not None


def is_waiting(workplace: str, action_id: str) -> bool:
    with _open() as connection:
        where = "workplace = ? AND id = ? AND state = 'asked'"
        return bool(_find(connection, where, workplace, action_id))


def was_saved(action: Action) -> bool:
    """Whether ``action`` is there after an error. Another proposal can have its id by chance."""
    try:
        found = find_same(action)
    except sqlite3.Error:
        raise Unclear(
            f"it is not clear whether {action.id} was saved; see cao act status"
        ) from None
    return found is not None and found.id == action.id
