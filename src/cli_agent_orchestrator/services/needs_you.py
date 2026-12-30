"""One read-only list of what is waiting for a person (issue #1669, first step).

Three kinds of item, and two more on request, all metadata only:

* ``worker_question``: a terminal whose last recorded status is ``waiting_user_answer``. Nothing
  here re-detects, reads a pane, shells out or writes. tmux reads the status monitor's cache
  (``terminal_service.live_status_of_row``), never the status rows. Herdr and Herdr app, which
  feed no cache, read the newest ``launch_status_events`` row of the current launch
  (``database.get_latest_status``) under the same rules (``terminal_service.status_of_row``).
  docs/api.md lists when each source is stale. ``waiting_since`` is approximate
  (``database.get_waiting_since``); a terminal with no recorded time is listed with ``null``.
* ``plan_approval``: a refused script plan that has no approval yet (``plan_requests.list_open``).
  ``id`` is the ``plan_id``, ``waiting_since`` is the first refusal. Only while approval is
  required: when it is not, nothing is waiting for a person, so no plan item is listed. The stored
  requests stay and show again if approval is turned back on.
* ``unconfirmed_messages``: a terminal whose inbox messages may not have arrived: several typed
  together without a sign of work or with an error, or some that could be neither typed nor queued
  again, or one whose delivery failed and that could not be marked as failed, or a text that was
  typed but not submitted because a dialog opened after the paste
  (``inbox_service.unconfirmed_since``, kept in memory). ``waiting_since`` is the attempt.
* ``backlog_item`` and ``backlog_workplace``: what the backlog's own needs-you list has, for every
  workplace. Only with wakes active and ``backlog.wake.needs_you_feed`` true (off by default); else
  the backlog isn't read. The stored record (``needs_you_record``) doesn't have them.

NOTHING HERE CARRIES CONTENT. No prompt, answer, input or plan: a kind, an id, a time, and for a plan
the workflow's name and the last refusal. The key sets are pinned by tests, so a field cannot be added
by accident.

Oldest first, ties broken by kind and id so the order is the same every time; items with no recorded
time come last. There is no limit and no paging: a cap would hide an item. Requests that nobody
approves stay listed until a way to dismiss them exists (#1768).

A fault in a source raises :class:`NeedsYouUnavailable`. A half list would look like "nothing
else needs you", which is the one thing this list must never say by accident.
"""

import sqlite3
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from sqlalchemy.exc import SQLAlchemyError

from cli_agent_orchestrator.backends import registry
from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.services import plan_requests, settings_service, terminal_service
from cli_agent_orchestrator.services.inbox_service import inbox_service

KIND_WORKER_QUESTION = "worker_question"
KIND_PLAN_APPROVAL = "plan_approval"
KIND_UNCONFIRMED_MESSAGES = "unconfirmed_messages"

BacklogSource = Callable[[], List[Dict[str, Any]]]

_WAITING = TerminalStatus.WAITING_USER_ANSWER.value
_EARLIEST = datetime.min.replace(tzinfo=timezone.utc)


class NeedsYouUnavailable(Exception):
    """A source of the list could not be read, so no honest list can be given."""


def _parsed(status: Optional[str]) -> Optional[TerminalStatus]:
    """A recorded status as the enum; a value this version does not know reads as no status."""
    try:
        return TerminalStatus(status) if status is not None else None
    except ValueError:
        return None


def rows_with_status() -> List[Dict[str, Any]]:
    """Every terminal row with its reported status, without reading a pane.

    Shared with the idle-timeout sweep (``cleanup_service``, #89).
    """
    rows = database.list_all_terminals()
    if not registry.get_backend().supports_event_inbox():
        return terminal_service.with_live_status(rows)
    # Herdr and Herdr app: nothing feeds the monitor's cache, so read the status rows instead. A row
    # with a durable init failure is error whatever its rows say, so its rows are not read.
    ids = [
        row["id"]
        for row in rows
        if isinstance(row.get("id"), str) and not isinstance(row.get("deferred_init_failure"), dict)
    ]
    latest = database.get_latest_status(ids)
    with_status: List[Dict[str, Any]] = []
    for row in rows:
        recorded = _parsed(latest.get(row["id"]))
        with_status.append(
            {**row, "status": terminal_service.status_of_row(row, _reading(recorded))}
        )
    return with_status


def _reading(status: Optional[TerminalStatus]) -> Callable[[], Optional[TerminalStatus]]:
    return lambda: status


def _terminal_items() -> List[Dict[str, Any]]:
    rows = rows_with_status()
    waiting = [row["id"] for row in rows if row.get("status") == _WAITING]
    since = database.get_waiting_since(waiting, _WAITING)
    items: List[Dict[str, Any]] = []
    for terminal_id in waiting:
        started = since.get(terminal_id)
        items.append(
            {
                "kind": KIND_WORKER_QUESTION,
                "id": terminal_id,
                "waiting_since": started.isoformat() if started is not None else None,
            }
        )
    return items


def _plan_items() -> List[Dict[str, Any]]:
    # Nothing waits for a person when approval is not required: the plan simply runs. The rows stay
    # in ``workflow_plan_request`` and are listed again if approval is turned back on. A settings
    # file that cannot be read fails CLOSED (required), exactly as the gate does.
    if not settings_service.is_workflow_approval_required():
        return []
    return [
        {
            "kind": KIND_PLAN_APPROVAL,
            "id": request.plan_id,
            "waiting_since": request.first_requested_at,
            "workflow_name": request.workflow_name,
            "last_requested_at": request.last_requested_at,
        }
        for request in plan_requests.list_open()
    ]


def _unconfirmed_items() -> List[Dict[str, Any]]:
    since = inbox_service.unconfirmed_since()
    existing = database.list_terminal_ids() if since else set()
    return [
        {"kind": KIND_UNCONFIRMED_MESSAGES, "id": terminal_id, "waiting_since": when.isoformat()}
        for terminal_id, when in since.items()
        if terminal_id in existing
    ]


def _backlog_items(source: Optional[BacklogSource]) -> List[Dict[str, Any]]:
    if source is None:
        return []
    try:
        return source()
    except Exception as exc:
        # The rows are worked out from stored JSON, so a fault here need not be a database error.
        raise NeedsYouUnavailable(type(exc).__name__) from exc


def _sort_key(item: Dict[str, Any]) -> tuple:
    started: Optional[str] = item["waiting_since"]
    # Parsed, not compared as text: all sources write ISO-8601 UTC, but not with the same
    # sub-second width, and text order would then disagree with time order.
    moment = datetime.fromisoformat(started) if started else None
    if moment is not None and moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return (moment is None, moment or _EARLIEST, item["kind"], item["id"])


def collect(backlog: Optional[BacklogSource] = None) -> List[Dict[str, Any]]:
    """Every item waiting for a person, oldest first. Blocking: call it off the event loop.

    ``backlog`` reads the rows of the calling app's backlog; None while its feed is off,
    or for a caller that the backlog's own read routes refuse.
    """
    try:
        items = _terminal_items() + _plan_items() + _unconfirmed_items() + _backlog_items(backlog)
    except (sqlite3.Error, SQLAlchemyError) as exc:
        raise NeedsYouUnavailable(type(exc).__name__) from exc
    return sorted(items, key=_sort_key)
