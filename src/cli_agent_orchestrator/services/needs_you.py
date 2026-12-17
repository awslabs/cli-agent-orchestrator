"""One read-only list of what is waiting for a person (issue #1669, first step).

Two kinds of item, both metadata only:

* ``worker_question``: a terminal whose status, as the status monitor LAST APPLIED it, is
  ``waiting_user_answer``. That is the cached reading (``terminal_service.live_status_of_row``): no
  re-detection, no pane capture, no write. It is therefore not always what ``get_terminal`` would
  say. A terminal whose cached status is stale (a ``processing`` that was never re-detected, a
  restart that has not read the pane yet) is missing until the monitor reads it again, and nothing
  here forces that. ``waiting_since`` is ROUGHLY when the wait began: the first row of the latest
  unbroken run of ``waiting_user_answer`` rows since the terminal's current launch in
  ``launch_status_events`` (``database.get_waiting_since``, which lists the cases where it is early
  or late). A terminal with no recorded time is still listed, with ``null``.
* ``plan_approval``: a refused script plan that has no approval yet (``plan_requests.list_open``).
  ``id`` is the ``plan_id``, ``waiting_since`` is the first refusal. Only while approval is
  required: when it is not, nothing is waiting for a person, so no plan item is listed. The stored
  requests stay and show again if approval is turned back on.

NOTHING HERE CARRIES CONTENT. No prompt, answer, input or plan: a kind, an id, a time, and for a plan
the workflow's name and the last refusal. The key sets are pinned by tests, so a field cannot be added
by accident.

Oldest first, ties broken by kind and id so the order is the same every time; items with no recorded
time come last. There is no limit and no paging: a cap would hide an item, and this list is short by
nature. There is also no way to dismiss an item yet.

A fault in either source raises :class:`NeedsYouUnavailable`. A half list would look like "nothing
else needs you", which is the one thing this list must never say by accident.
"""

import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy.exc import SQLAlchemyError

from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.services import plan_requests, settings_service, terminal_service

KIND_WORKER_QUESTION = "worker_question"
KIND_PLAN_APPROVAL = "plan_approval"

_WAITING = TerminalStatus.WAITING_USER_ANSWER.value
_EARLIEST = datetime.min.replace(tzinfo=timezone.utc)


class NeedsYouUnavailable(Exception):
    """A source of the list could not be read, so no honest list can be given."""


def _terminal_items() -> List[Dict[str, Any]]:
    rows = terminal_service.with_live_status(database.list_all_terminals())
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


def _sort_key(item: Dict[str, Any]) -> tuple:
    started: Optional[str] = item["waiting_since"]
    # Parsed, not compared as text: both sources write ISO-8601 UTC, but not with the same
    # sub-second width, and text order would then disagree with time order.
    moment = datetime.fromisoformat(started) if started else None
    if moment is not None and moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return (moment is None, moment or _EARLIEST, item["kind"], item["id"])


def collect() -> List[Dict[str, Any]]:
    """Every item waiting for a person, oldest first. Blocking: call it off the event loop."""
    try:
        items = _terminal_items() + _plan_items()
    except (sqlite3.Error, SQLAlchemyError) as exc:
        raise NeedsYouUnavailable(type(exc).__name__) from exc
    return sorted(items, key=_sort_key)
