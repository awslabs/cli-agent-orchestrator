"""Durable, content-free record of items that need a person (issue #1768).

Stores lifecycle facts only: ids, kinds, UTC ISO timestamps, outcomes and how an item was closed.
Never stores prompt text, answer text or workflow names (workflow names stay in
``workflow_plan_request``).

A plan row's stored ``closed_at`` can lag an approval until the next refusal or server start,
because approval does not write to this table directly. Any reader of open plan items must
therefore join against ``workflow_plan_approval`` (as :func:`open_plan_records` does) and never
rely on ``closed_at IS NULL`` alone.

Two kinds are stored: ``plan_approval`` (outcome ``approved``) and ``worker_question``.
Dismissal and identity provenance come in later slices.

Worker questions (step 3). ``database.record_launch_status_event``, the one place every backend
records a status change, opens a row when a terminal starts waiting and closes it at the first
recorded status that shows the wait is over (:func:`record_question_status`). ``unknown`` shows
nothing, so it leaves the row open. An ``error`` or a deleted terminal closes it as ``ended``, which
is not an answer. ``closed_via`` is ``answer`` when CAO itself sent input during the wait
(:func:`note_send`; a send that failed after it may have typed counts) and ``terminal`` when it did
not. CAO doesn't read what someone types in the
pane or in the web UI's live terminal, so ``terminal`` means "no CAO send was seen", and
``closed_at`` is when the status changed. The note of a send is kept in memory, so an answer sent
just before a server restart can read ``terminal``. So can input that a provider sends by itself
while it starts, such as accepting a trust or consent dialog: it goes to the backend directly, not
through :func:`note_send`.

A row is one unbroken wait, not one question. Status changes are recorded only when the status
changes, so a second question asked with no other status in between stays in the first one's row.

Journal events (step 2). Each writer takes ``journal``. When it is true, every row the call opens
or closes also gets a ``needs_you.opened`` or ``needs_you.closed`` event in ``cao_events``, written
on the same connection and so in the same transaction: the two commit or roll back together. The
table stays the state and the journal a copy, so nothing here reads ``cao_events``. When
``journal`` is false the original single statements run unchanged and ``cao_events`` is never
touched. The caller owns the decision (one read of ``events.enabled`` per transaction) and must
have created ``cao_events`` on the connection first (:func:`event_store.migrate`). Writes with the
journal on avoid ``RETURNING``, which ``src/`` does not use, and instead close or open one row at a
time behind the same guards, so an event is written only for a row this call changed.
"""

import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, FrozenSet, Iterator, List, Optional, Tuple, Type

from cli_agent_orchestrator.backends.base import InputNotSentError, TerminalNotFoundError
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.services import event_store

KIND_PLAN_APPROVAL = "plan_approval"
KIND_WORKER_QUESTION = "worker_question"
VALID_KINDS: FrozenSet[str] = frozenset({KIND_PLAN_APPROVAL, KIND_WORKER_QUESTION})

OUTCOME_APPROVED = "approved"
OUTCOME_ANSWERED = "answered"
OUTCOME_ENDED = "ended"
VALID_OUTCOMES: FrozenSet[str] = frozenset({OUTCOME_APPROVED, OUTCOME_ANSWERED, OUTCOME_ENDED})

CLOSED_VIA_APPROVE = "approve"
CLOSED_VIA_ANSWER = "answer"
CLOSED_VIA_TERMINAL = "terminal"
CLOSED_VIA_ERROR = "error"
CLOSED_VIA_DELETE = "delete"

JOURNAL_OPENED = "needs_you.opened"
JOURNAL_CLOSED = "needs_you.closed"
JOURNAL_SUBJECT_TYPE = "needs_you"
SOURCE_REFUSAL = "refusal"
SOURCE_BACKFILL = "backfill"
SOURCE_STATUS = "status"

# Keys that move a prompt's cursor, clear its line, or interrupt or end the agent.
_KEYS_THAT_ANSWER_NOTHING: FrozenSet[str] = frozenset(
    {"Up", "Down", "Left", "Right", "Tab", "BTab", "C-u", "C-c", "C-d"}
)

# What a backend raises when it proves that nothing was typed. Any other failure of a send may have
# typed some or all of the text, and the agent can act on it, so the send still counts.
NOTHING_TYPED: Tuple[Type[BaseException], ...] = (InputNotSentError, TerminalNotFoundError)

# When CAO last sent input to each terminal, for ``closed_via``. In memory only. A few are kept,
# because a status row can be written after CAO has already sent the next message.
SENDS_KEPT = 8
_sends: Dict[str, List[datetime]] = {}
_sends_lock = threading.Lock()


@dataclass(frozen=True)
class NeedsYouRecord:
    """One ``needs_you_record`` row. Frozen: a stored lifecycle record, not mutable state."""

    id: int
    kind: str
    subject_id: str
    launch_id: Optional[int]
    raised_at: str
    closed_at: Optional[str]
    outcome: Optional[str]
    closed_via: Optional[str]
    closed_by: Optional[str]


def validate_kind(kind: str) -> str:
    """Ensure ``kind`` is in the closed set before any write."""
    if kind not in VALID_KINDS:
        raise ValueError(f"Invalid needs_you_record kind: {kind!r}")
    return kind


def validate_outcome(outcome: str) -> str:
    """Ensure ``outcome`` is in the closed set before any write."""
    if outcome not in VALID_OUTCOMES:
        raise ValueError(f"Invalid needs_you_record outcome: {outcome!r}")
    return outcome


def _journal_opened(
    conn: sqlite3.Connection,
    record_id: int,
    *,
    kind: str,
    item_id: str,
    raised_at: str,
    source: str,
) -> None:
    """Append ``needs_you.opened`` for row ``record_id`` in the caller's transaction."""
    event_store.append_transactional(
        JOURNAL_OPENED,
        conn=conn,
        payload={"kind": kind, "item_id": item_id, "raised_at": raised_at, "source": source},
        subject_type=JOURNAL_SUBJECT_TYPE,
        subject_id=str(record_id),
        correlation_id=item_id,
    )


def _journal_closed(
    conn: sqlite3.Connection,
    record_id: int,
    *,
    kind: str,
    item_id: str,
    closed_at: str,
    outcome: str,
    closed_via: str,
) -> None:
    """Append ``needs_you.closed`` for row ``record_id`` in the caller's transaction."""
    event_store.append_transactional(
        JOURNAL_CLOSED,
        conn=conn,
        payload={
            "kind": kind,
            "item_id": item_id,
            "closed_at": closed_at,
            "outcome": outcome,
            "closed_via": closed_via,
        },
        subject_type=JOURNAL_SUBJECT_TYPE,
        subject_id=str(record_id),
        correlation_id=item_id,
    )


def _raised_at(conn: sqlite3.Connection, record_id: int) -> str:
    row = conn.execute(
        "SELECT raised_at FROM needs_you_record WHERE id = ?", (record_id,)
    ).fetchone()
    return str(row[0])


def record_plan_refusal(
    conn: sqlite3.Connection,
    plan_id: str,
    *,
    first_requested_at: str,
    refused_at: str,
    journal: bool = False,
) -> bool:
    """Open a ``plan_approval`` row unless one is already open or the plan is already approved.

    Runs inside the caller's SQLite transaction. Uses ``first_requested_at`` as ``raised_at`` only
    when no row exists for the plan yet; when a closed row already exists, uses ``refused_at`` so
    a re-opened item does not inherit time spent closed. Guarding on ``workflow_plan_approval``
    closes the race where an approval commits between the gate's check and this refusal write; the
    partial unique index plus ``ON CONFLICT DO NOTHING`` ensures concurrent servers never open two
    rows for the same plan. Returns ``True`` if a new open row was inserted. With ``journal``, an
    inserted row also gets a ``needs_you.opened`` event with ``source`` ``refusal``.
    """
    kind = validate_kind(KIND_PLAN_APPROVAL)
    cursor = conn.execute(
        "INSERT INTO needs_you_record (kind, subject_id, launch_id, raised_at) "
        "SELECT ?, ?, NULL, "
        "CASE WHEN EXISTS ("
        "SELECT 1 FROM needs_you_record AS n "
        "WHERE n.kind = ? AND n.subject_id = ?"
        ") THEN ? ELSE ? END "
        "WHERE NOT EXISTS ("
        "SELECT 1 FROM workflow_plan_approval WHERE plan_id = ?"
        ") "
        "ON CONFLICT (kind, subject_id) WHERE closed_at IS NULL DO NOTHING",
        (kind, plan_id, kind, plan_id, refused_at, first_requested_at, plan_id),
    )
    opened = cursor.rowcount > 0
    if opened and journal and cursor.lastrowid is not None:
        record_id = cursor.lastrowid
        _journal_opened(
            conn,
            record_id,
            kind=kind,
            item_id=plan_id,
            raised_at=_raised_at(conn, record_id),
            source=SOURCE_REFUSAL,
        )
    return opened


def reconcile_plan_approvals(conn: sqlite3.Connection, *, journal: bool = False) -> int:
    """Close open ``plan_approval`` rows whose plan already has a ``workflow_plan_approval`` row.

    One idempotent statement: already-closed rows are untouched. ``closed_by`` stays NULL because
    ``workflow_plan_approval.approved_by`` is the server's OS account, not an identity claim.
    Returns the number of rows closed. With ``journal``, each closed row also gets a
    ``needs_you.closed`` event.
    """
    kind = validate_kind(KIND_PLAN_APPROVAL)
    outcome = validate_outcome(OUTCOME_APPROVED)
    if journal:
        return _reconcile_plan_approvals_journaled(conn, kind=kind, outcome=outcome)
    cursor = conn.execute(
        "UPDATE needs_you_record "
        "SET closed_at = ("
        "SELECT a.approved_at FROM workflow_plan_approval AS a "
        "WHERE a.plan_id = needs_you_record.subject_id"
        "), "
        "outcome = ?, "
        "closed_via = ?, "
        "closed_by = NULL "
        "WHERE kind = ? "
        "AND closed_at IS NULL "
        "AND EXISTS ("
        "SELECT 1 FROM workflow_plan_approval AS a "
        "WHERE a.plan_id = needs_you_record.subject_id"
        ")",
        (outcome, CLOSED_VIA_APPROVE, kind),
    )
    return cursor.rowcount


def _reconcile_plan_approvals_journaled(
    conn: sqlite3.Connection, *, kind: str, outcome: str
) -> int:
    """Close the same rows as the single statement, one at a time, with one event per row closed.

    Each ``UPDATE`` keeps the ``closed_at IS NULL`` guard, so a row another writer closed between
    the read and the write changes nothing here and gets no event from this call.
    """
    candidates = conn.execute(
        "SELECT n.id, n.subject_id, a.approved_at "
        "FROM needs_you_record AS n "
        "JOIN workflow_plan_approval AS a ON a.plan_id = n.subject_id "
        "WHERE n.kind = ? AND n.closed_at IS NULL "
        "ORDER BY n.id ASC",
        (kind,),
    ).fetchall()
    closed = 0
    for record_id, item_id, approved_at in candidates:
        cursor = conn.execute(
            "UPDATE needs_you_record "
            "SET closed_at = ?, outcome = ?, closed_via = ?, closed_by = NULL "
            "WHERE id = ? AND closed_at IS NULL",
            (approved_at, outcome, CLOSED_VIA_APPROVE, record_id),
        )
        if cursor.rowcount:
            closed += 1
            _journal_closed(
                conn,
                record_id,
                kind=kind,
                item_id=item_id,
                closed_at=approved_at,
                outcome=outcome,
                closed_via=CLOSED_VIA_APPROVE,
            )
    return closed


def backfill_plan_records(
    conn: sqlite3.Connection, *, approvals_table: bool = True, journal: bool = False
) -> int:
    """Seed one open row per ``workflow_plan_request`` that has no ``needs_you_record`` row at all.

    Checking for any row (open or closed) guarantees reruns never duplicate closed rows and never
    reopen a closed or dismissed plan. Approvals without a request row are skipped because they
    have no raise time. A request whose approval is no later than its first request is skipped
    too: it was refused only because it raced an approval, which ``record_plan_refusal`` records
    as no row, and seeding it would let reconcile close it before it was raised. Pass
    ``approvals_table=False`` when ``workflow_plan_approval`` does not exist. Returns the number
    of rows inserted. With ``journal``, rows are inserted one at a time behind the same guards and
    each inserted row gets a ``needs_you.opened`` event with ``source`` ``backfill``.
    """
    kind = validate_kind(KIND_PLAN_APPROVAL)
    approval_guard = (
        "AND NOT EXISTS ("
        "SELECT 1 FROM workflow_plan_approval AS a "
        "WHERE a.plan_id = r.plan_id AND a.approved_at <= r.first_requested_at"
        ") "
        if approvals_table
        else ""
    )
    if journal:
        return _backfill_plan_records_journaled(conn, kind=kind, approval_guard=approval_guard)
    cursor = conn.execute(
        "INSERT INTO needs_you_record (kind, subject_id, launch_id, raised_at) "
        "SELECT ?, r.plan_id, NULL, r.first_requested_at "
        "FROM workflow_plan_request AS r "
        "WHERE NOT EXISTS ("
        "SELECT 1 FROM needs_you_record AS n "
        "WHERE n.kind = ? AND n.subject_id = r.plan_id"
        ") " + approval_guard + "ON CONFLICT (kind, subject_id) WHERE closed_at IS NULL DO NOTHING",
        (kind, kind),
    )
    return cursor.rowcount


def _backfill_plan_records_journaled(
    conn: sqlite3.Connection, *, kind: str, approval_guard: str
) -> int:
    """Insert the same rows as the single statement, one plan at a time, with one event each."""
    candidates = conn.execute(
        "SELECT r.plan_id, r.first_requested_at FROM workflow_plan_request AS r "
        "WHERE NOT EXISTS ("
        "SELECT 1 FROM needs_you_record AS n "
        "WHERE n.kind = ? AND n.subject_id = r.plan_id"
        ") " + approval_guard + "ORDER BY r.first_requested_at ASC, r.plan_id ASC",
        (kind,),
    ).fetchall()
    inserted = 0
    for plan_id, first_requested_at in candidates:
        cursor = conn.execute(
            "INSERT INTO needs_you_record (kind, subject_id, launch_id, raised_at) "
            "SELECT ?, r.plan_id, NULL, r.first_requested_at "
            "FROM workflow_plan_request AS r "
            "WHERE r.plan_id = ? AND NOT EXISTS ("
            "SELECT 1 FROM needs_you_record AS n "
            "WHERE n.kind = ? AND n.subject_id = r.plan_id"
            ") "
            + approval_guard
            + "ON CONFLICT (kind, subject_id) WHERE closed_at IS NULL DO NOTHING",
            (kind, plan_id, kind),
        )
        if cursor.rowcount and cursor.lastrowid is not None:
            inserted += 1
            record_id = cursor.lastrowid
            _journal_opened(
                conn,
                record_id,
                kind=kind,
                item_id=plan_id,
                raised_at=first_requested_at,
                source=SOURCE_BACKFILL,
            )
    return inserted


def open_plan_records(conn: sqlite3.Connection) -> List[NeedsYouRecord]:
    """Return open ``plan_approval`` rows that still have no approval, oldest first.

    This is the reference reader for open plan items: truth is computed by joining against
    ``workflow_plan_approval`` so a late reconcile never reports an approved plan as open.
    Nothing calls this function yet outside tests.
    """
    rows = conn.execute(
        "SELECT r.id, r.kind, r.subject_id, r.launch_id, r.raised_at, "
        "r.closed_at, r.outcome, r.closed_via, r.closed_by "
        "FROM needs_you_record AS r "
        "WHERE r.kind = ? "
        "AND r.closed_at IS NULL "
        "AND NOT EXISTS ("
        "SELECT 1 FROM workflow_plan_approval AS a WHERE a.plan_id = r.subject_id"
        ") "
        "ORDER BY r.raised_at ASC, r.subject_id ASC",
        (KIND_PLAN_APPROVAL,),
    ).fetchall()
    return [NeedsYouRecord(*row) for row in rows]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _key_name(key: str) -> str:
    """``key`` with a Ctrl letter in lower case, as tmux reads it (``/key`` accepts ``C-C``)."""
    if len(key) == 3 and key.startswith("C-") and key[2].isalpha():
        return "C-" + key[2].lower()
    return key


def note_send(terminal_id: str, key: Optional[str] = None) -> Optional[datetime]:
    """Note that CAO is about to send input to ``terminal_id``.

    Pass the result to :func:`drop_send` if the send failed with nothing typed
    (:data:`NOTHING_TYPED`). A send that failed after it may have typed keeps its note.

    Call it after the last check that can refuse or hold the send, because a refused send types
    nothing and must leave no note. Call it before anything that can record a status change: the
    agent can react before the send returns, and for a provider with
    ``assume_processing_on_dispatch`` CAO itself records ``processing`` before it sends. ``key`` is
    the tmux key name of a special key; one that answers nothing (it moves the cursor, or
    interrupts) is not noted and gives ``None``.
    """
    if key is not None and _key_name(key) in _KEYS_THAT_ANSWER_NOTHING:
        return None
    sent = _now()
    with _sends_lock:
        _sends[terminal_id] = [*_sends.get(terminal_id, []), sent][-SENDS_KEPT:]
    return sent


def drop_send(terminal_id: str, sent: Optional[datetime]) -> None:
    """Take back the note of a send that typed nothing, and only that one."""
    with _sends_lock:
        notes = _sends.get(terminal_id, [])
        # By identity: an overlapping send can carry an equal time.
        kept = [note for note in notes if note is not sent]
        if kept:
            _sends[terminal_id] = kept
        else:
            _sends.pop(terminal_id, None)


@contextmanager
def sending(terminal_id: str, key: Optional[str] = None) -> Iterator[None]:
    """:func:`note_send` around a send, with the note dropped if the send proves nothing was typed.

    Any other failure may have typed some or all of the key or text, so the note stays.
    """
    sent = note_send(terminal_id, key)
    try:
        yield
    except NOTHING_TYPED:
        drop_send(terminal_id, sent)
        raise


def _sent_during(terminal_id: str, raised_at: str, ended_at: str) -> bool:
    with _sends_lock:
        notes = list(_sends.get(terminal_id, []))
    first, last = datetime.fromisoformat(raised_at), datetime.fromisoformat(ended_at)
    return any(first <= sent <= last for sent in notes)


def forget_sends(terminal_ids: List[str]) -> None:
    """Drop the send notes of deleted terminals."""
    with _sends_lock:
        for terminal_id in terminal_ids:
            _sends.pop(terminal_id, None)


def open_questions(conn: sqlite3.Connection, terminal_ids: List[str]) -> List[Tuple[int, str, str]]:
    """``(id, terminal id, raised_at)`` of the open ``worker_question`` row of each terminal."""
    rows: List[Tuple[int, str, str]] = []
    for terminal_id in dict.fromkeys(terminal_ids):
        rows += conn.execute(
            "SELECT id, subject_id, raised_at FROM needs_you_record "
            "WHERE kind = ? AND subject_id = ? AND closed_at IS NULL",
            (KIND_WORKER_QUESTION, terminal_id),
        ).fetchall()
    return rows


def orphaned_questions(conn: sqlite3.Connection) -> List[Tuple[int, str, str]]:
    """Open ``worker_question`` rows whose terminal is gone, shaped like :func:`open_questions`."""
    return conn.execute(
        "SELECT id, subject_id, raised_at FROM needs_you_record "
        "WHERE kind = ? AND closed_at IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM terminals AS t WHERE t.id = needs_you_record.subject_id) "
        "ORDER BY id ASC",
        (KIND_WORKER_QUESTION,),
    ).fetchall()


def _open_question(
    conn: sqlite3.Connection, terminal_id: str, *, raised_at: str, journal: bool
) -> bool:
    """Open a row for a terminal that exists and has none open.

    The terminal must exist because tmux status changes are written from a queue: one can land
    after the terminal was deleted, and nothing would ever close its row.

    ``launch_id`` is the terminal's current launch, by the rule of
    ``database.get_newest_open_launch_ids``: the launch the terminal row names by ``launch_uid``
    (none if that has ended), or for a row without one the newest open launch of the id.
    """
    kind = validate_kind(KIND_WORKER_QUESTION)
    cursor = conn.execute(
        "INSERT INTO needs_you_record (kind, subject_id, launch_id, raised_at) "
        "SELECT ?, t.id, ("
        "CASE WHEN t.launch_uid IS NOT NULL "
        "THEN (SELECT l.id FROM launch_records AS l "
        "WHERE l.launch_uid = t.launch_uid AND l.ended_at IS NULL) "
        "ELSE (SELECT MAX(l.id) FROM launch_records AS l "
        "WHERE l.terminal_id = t.id AND l.ended_at IS NULL) END"
        "), ? FROM terminals AS t WHERE t.id = ? "
        "ON CONFLICT (kind, subject_id) WHERE closed_at IS NULL DO NOTHING",
        (kind, raised_at, terminal_id),
    )
    opened = cursor.rowcount > 0
    if opened and journal and cursor.lastrowid is not None:
        _journal_opened(
            conn,
            cursor.lastrowid,
            kind=kind,
            item_id=terminal_id,
            raised_at=raised_at,
            source=SOURCE_STATUS,
        )
    return opened


def close_questions(
    conn: sqlite3.Connection,
    questions: List[Tuple[int, str, str]],
    *,
    closed_at: str,
    outcome: str,
    closed_via: str,
    journal: bool,
) -> int:
    """Close these open rows, each with its event when ``journal`` is on. Returns how many."""
    kind = validate_kind(KIND_WORKER_QUESTION)
    validate_outcome(outcome)
    closed = 0
    for record_id, terminal_id, _raised_at_text in questions:
        cursor = conn.execute(
            "UPDATE needs_you_record "
            "SET closed_at = ?, outcome = ?, closed_via = ?, closed_by = NULL "
            "WHERE id = ? AND closed_at IS NULL",
            (closed_at, outcome, closed_via, record_id),
        )
        if cursor.rowcount:
            closed += 1
            if journal:
                _journal_closed(
                    conn,
                    record_id,
                    kind=kind,
                    item_id=terminal_id,
                    closed_at=closed_at,
                    outcome=outcome,
                    closed_via=closed_via,
                )
    return closed


def question_changes(conn: sqlite3.Connection, terminal_id: str, status: str) -> bool:
    """Whether recording ``status`` would open or close a row. Reads only."""
    if status == TerminalStatus.UNKNOWN.value:
        return False
    waiting = status == TerminalStatus.WAITING_USER_ANSWER.value
    return waiting != bool(open_questions(conn, [terminal_id]))


def record_question_status(
    conn: sqlite3.Connection,
    terminal_id: str,
    status: str,
    *,
    observed_at: str,
    journal: bool = False,
) -> None:
    """Open or close the terminal's ``worker_question`` row for one recorded status change.

    Runs inside the caller's SQLite transaction, like the plan writers. See the module docstring
    for which status does what.
    """
    if status == TerminalStatus.UNKNOWN.value:
        return
    if status == TerminalStatus.WAITING_USER_ANSWER.value:
        _open_question(conn, terminal_id, raised_at=observed_at, journal=journal)
        return
    questions = open_questions(conn, [terminal_id])
    if status == TerminalStatus.ERROR.value:
        outcome, closed_via = OUTCOME_ENDED, CLOSED_VIA_ERROR
    elif any(_sent_during(terminal_id, raised_at, observed_at) for _, _, raised_at in questions):
        outcome, closed_via = OUTCOME_ANSWERED, CLOSED_VIA_ANSWER
    else:
        outcome, closed_via = OUTCOME_ANSWERED, CLOSED_VIA_TERMINAL
    close_questions(
        conn,
        questions,
        closed_at=observed_at,
        outcome=outcome,
        closed_via=closed_via,
        journal=journal,
    )
