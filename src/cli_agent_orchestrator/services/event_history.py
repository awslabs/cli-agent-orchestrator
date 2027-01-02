"""History for ``GET /events/history`` that survives a ``cao-server`` restart (issue #1770).

The answer is the journal's rows from before this process started, then the in-memory list, cut
to the newest ``limit``. The list holds only events this process appended, so every one of them is
at or after ``event_log_service.STARTED_AT``; the journal is read only for rows strictly before it.
A row this process writes is therefore never read from the journal, and no event is shown twice
even though the two sources mint different ids and write at different moments.

Only the kinds the list shows today come back: session and terminal start and end, and one event
per message that was pasted. Metadata only, never message text. Design: issue #1770.
"""

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from cli_agent_orchestrator.clients import database as _db
from cli_agent_orchestrator.services import event_log_service, event_store
from cli_agent_orchestrator.services.event_log_service import RING_CAPACITY, TTL, get_event_log
from cli_agent_orchestrator.services.event_primitives import normalize_kind
from cli_agent_orchestrator.services.settings_service import get_event_settings

logger = logging.getLogger(__name__)

UNREADABLE = "journal_unreadable"

# Versions before the launch record was saved first wrote ``terminal.created`` a moment before the
# record, and every version stamps a terminal's end within moments of the record's ``ended_at``. A
# launch within this window of an event can belong to it.
LAUNCH_WINDOW = timedelta(seconds=60)

_PAGE = RING_CAPACITY

# Which journal kinds can produce each kind the list shows.
_JOURNAL_KINDS_FOR = {
    "launch": ("session.created", "terminal.created"),
    "completion": ("session.ended", "terminal.ended"),
    "handoff": ("message.delivered", "message.read"),
    "a2a_delegation": ("message.delivered", "message.read"),
}


def history(
    limit: int = RING_CAPACITY,
    since: Optional[str] = None,
    kinds: Optional[List[str]] = None,
) -> Tuple[List[Dict], Optional[str]]:
    """Return ``(events, incomplete)``: events newest-last, and why the journal part is missing.

    ``incomplete`` is ``None`` unless the journal was meant to be read and could not be; then the
    events are the list's alone. With the journal off, or nothing in it from before the start, the
    events are exactly what the list returns.
    """
    listed = get_event_log().history(limit=limit, since=since, kinds=kinds)
    need = limit - len(listed)
    if need <= 0 or not get_event_settings()["enabled"]:
        return listed, None
    wanted = _journal_kinds(kinds)
    if not wanted:
        return listed, None
    try:
        older = _journal_part(need, since, kinds, wanted)
    except Exception:  # noqa: BLE001 - any failure here must not look like an empty history
        logger.warning("Event history: the journal could not be read", exc_info=True)
        return listed, UNREADABLE
    return older + listed, None


def _journal_kinds(kinds: Optional[List[str]]) -> List[str]:
    names = (
        _JOURNAL_KINDS_FOR
        if kinds is None
        else {k: _JOURNAL_KINDS_FOR[k] for k in kinds if k in _JOURNAL_KINDS_FOR}
    )
    found: List[str] = []
    for journal_kinds in names.values():
        for kind in journal_kinds:
            if kind not in found:
                found.append(kind)
    return found


def _journal_part(
    need: int, since: Optional[str], kinds: Optional[List[str]], wanted: List[str]
) -> List[Dict]:
    """The newest ``need`` shown events the journal holds from before this process started."""
    lower = datetime.now(timezone.utc) - TTL
    since_dt = event_log_service.parse_since(since)
    if since_dt is not None and since_dt > lower:
        lower = since_dt
    after_ts = lower.astimezone(timezone.utc).isoformat()
    before_ts = event_log_service.STARTED_AT.astimezone(timezone.utc).isoformat()
    if after_ts >= before_ts:
        return []

    out: List[Dict] = []
    cursor: Optional[int] = None
    while len(out) < need:
        rows = event_store.read_newest(
            kinds=wanted, after_ts=after_ts, before_ts=before_ts, limit=_PAGE, before_seq=cursor
        )
        if not rows:
            break
        cursor = rows[-1]["seq"]
        for event in _shown(rows):
            if kinds is None or event["kind"] in kinds:
                out.append(event)
                if len(out) == need:
                    break
        if len(rows) < _PAGE:
            break
    out.reverse()
    return out


def _shown(rows: List[Dict]) -> List[Dict]:
    """Map journal rows (newest first) to shown events, leaving out those that cannot be told."""
    inbox_ids = [
        int(row["payload"]["inbox_id"]) for row in rows if row["kind"].startswith("message.")
    ]
    queued = event_store.read_queued(inbox_ids)
    receivers = {
        str(queued[i]["receiver_id"]) for i in inbox_ids if i in queued and queued[i]["receiver_id"]
    }
    terminals = {row["subject_id"] for row in rows if row["kind"].startswith("terminal.")}
    records = (
        _db.get_launch_records_for_terminals(terminals | receivers) if terminals | receivers else {}
    )

    shown: List[Dict] = []
    for row in rows:
        event = _one(row, queued, records)
        if event is not None:
            shown.append(event)
    return shown


def _one(row: Dict, queued: Dict[int, Dict], records: Dict[str, List[Dict]]) -> Optional[Dict]:
    kind = row["kind"]
    at = datetime.fromisoformat(row["ts"])
    payload = row["payload"]
    terminal_id: Optional[str] = None
    session_name: Optional[str] = None
    if kind in ("session.created", "session.ended"):
        session_name = row["subject_id"]
        ended = kind == "session.ended"
        event_type = "post_kill_session" if ended else "post_create_session"
        detail: Dict[str, Any] = {"event_type": event_type, "session_name": session_name}
        shown_kind = "completion" if ended else "launch"
    elif kind in ("terminal.created", "terminal.ended"):
        terminal_id = row["subject_id"]
        record = _launch_of(records.get(terminal_id, []), at)
        session_name = record["session_name"] if record else None
        if kind == "terminal.created":
            shown_kind = "launch"
            detail = {
                "event_type": "post_create_terminal",
                "provider": payload.get("provider"),
                "agent_name": payload.get("agent_profile"),
            }
        else:
            shown_kind = "completion"
            detail = {
                "event_type": "post_kill_terminal",
                "agent_name": record["target_name"] if record else None,
            }
    else:  # message.delivered, message.read
        sent = queued.get(int(payload["inbox_id"]))
        if sent is None:  # its queued row was pruned: the kind and the receiver are unknown
            return None
        terminal_id = str(sent["receiver_id"])
        record = _launch_of(records.get(terminal_id, []), at)
        session_name = record["session_name"] if record else None
        orchestration_type = sent.get("orchestration_type")
        detail = {
            "event_type": "post_send_message",
            "sender": sent["sender_id"],
            "receiver": terminal_id,
            "orchestration_type": orchestration_type,
        }
        shown_kind = normalize_kind(
            "post_send_message", {"orchestration_type": orchestration_type or ""}
        )
    detail["source"] = "journal"
    return {
        "id": row["id"],
        "kind": shown_kind,
        "terminal_id": terminal_id,
        "session_name": session_name,
        "timestamp": row["ts"],
        "detail": detail,
    }


def _launch_of(records: List[Dict], at: datetime) -> Optional[Dict]:
    """The launch record of a terminal id at time ``at``, or ``None`` when that is not certain.

    ``records`` are one terminal id's rows, oldest first. The newest record created by ``at``
    holds unless it had ended before ``at`` (beyond the window). Only a record from an older
    version (no ``launch_uid``) can be the event's own when it was created just after ``at``: those
    versions saved it after ``terminal.created``. Now a launch saves its record before its agent
    starts, so a record of a later launch, whatever its time, is never this event's. When both an
    older-version upcoming record and a current one exist, the id was reused within the window and
    nothing is guessed.
    """
    started = [r for r in records if r["created_at"] <= at]
    current = started[-1] if started else None
    if current is not None and current["ended_at"] is not None:
        if at > current["ended_at"] + LAUNCH_WINDOW:
            current = None
    upcoming = [
        r for r in records if not r["saved_first"] and at < r["created_at"] <= at + LAUNCH_WINDOW
    ]
    if current is not None:
        return None if upcoming else current
    return upcoming[0] if len(upcoming) == 1 else None
