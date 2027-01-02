"""The backlog MCP tools (#1648 slice 2c), registered only behind ``backlog.mcp.enabled``.

Every agent whose profile allows ``@cao-mcp-server`` sees them: the MCP server can't tell at
import whether its pane is the conductor. The server is the enforcement point. Each call sends
``caller_id`` and the server applies the role table, so a worker's ``backlog_start`` or a kind
outside its role gets 403 with nothing written. ``backlog_request`` also refuses a kind outside
every agent role before any HTTP call.

No tool approves, accepts, binds, observes, closes an attempt, cancels, changes weight or marks
anything done.
"""

import asyncio
import re
from typing import Annotated, Any, Callable, Dict, Optional
from uuid import uuid4

import requests
from pydantic import Field

from cli_agent_orchestrator.constants import API_BASE_URL
from cli_agent_orchestrator.mcp_server import utils as mcp_utils
from cli_agent_orchestrator.services.backlog.models import CONDUCTOR_KINDS, WORKER_KINDS
from cli_agent_orchestrator.utils.orchestration import (
    _current_terminal_id,
    _extract_error_detail,
    _mcp_timeout,
)

AGENT_KINDS = CONDUCTOR_KINDS | WORKER_KINDS
Workplace = Annotated[str, Field(description="The backlog workplace's slug.")]
ItemKey = Annotated[str, Field(description="The item's exact key.")]
RequestKey = Annotated[
    Optional[str],
    Field(description="An idempotency key to reuse on a retry. Omit it for a new request."),
]
PAGE = 100
_SLUG = re.compile(r"[a-z0-9-]{1,64}")
_ITEM_ID = re.compile(r"[0-9a-f-]{36}")


class _Refused(Exception):
    """A call refused before or between HTTP requests; ``value`` is the tool's answer."""

    def __init__(self, value: Dict[str, Any]):
        super().__init__(value.get("error"))
        self.value = value


def _caller() -> str:
    try:
        caller = _current_terminal_id()
    except ValueError:
        caller = None
    if not caller:
        raise _Refused({"ok": False, "error": "caller terminal required"})
    return caller


def _base(workplace: str) -> str:
    if not isinstance(workplace, str) or not _SLUG.fullmatch(workplace):
        raise _Refused({"ok": False, "error": "invalid workplace slug"})
    return f"/backlog/workplaces/{workplace}"


def _error(response: Any) -> Dict[str, Any]:
    return {
        "ok": False,
        "error": _extract_error_detail(response, f"status {response.status_code}"),
        "status_code": response.status_code,
    }


def _invalid(response: Any) -> _Refused:
    return _Refused(
        {"ok": False, "error": "invalid backlog response", "status_code": response.status_code}
    )


def _json(response: Any) -> Dict[str, Any]:
    """The response's JSON object. Anything else is refused in the task error shape."""
    try:
        body = response.json()
    except ValueError:
        raise _invalid(response) from None
    if not isinstance(body, dict):
        raise _invalid(response)
    return body


def _get(path: str, params: Dict[str, Any]) -> Any:
    # The local bearer goes only to API_BASE_URL (test_bearer_scope_boundary.py).
    return requests.get(
        f"{API_BASE_URL}{path}",
        params=params,
        headers=mcp_utils._auth_headers() or None,
        timeout=_mcp_timeout(),
    )


def _post(path: str, caller: str, body: Dict[str, Any], request_key: Optional[str]) -> Any:
    headers = dict(mcp_utils._auth_headers())
    # A retry may reuse its key. Without one, each call is a new request.
    headers["Idempotency-Key"] = request_key or uuid4().hex
    return requests.post(
        f"{API_BASE_URL}{path}",
        params={"caller_id": caller},
        json=body,
        headers=headers,
        timeout=_mcp_timeout(),
    )


def _require_agents() -> None:
    """Refuse when the server doesn't honour ``caller_id``.

    With attempts on but ``backlog.mcp.enabled`` off on the server (the MCP server read newer
    settings than the backlog server's last start), the server refuses ``caller_id`` with 403.
    This check gives the clearer error first, and covers a server with attempts off, which
    ignores ``caller_id``.
    """
    response = _get("/backlog/status", {})
    body = _json(response) if 200 <= response.status_code < 300 else None
    if not isinstance(body, dict) or body.get("agents") != "effective":
        raise _Refused(
            {
                "ok": False,
                "error": "backlog agent requests are off on the server; restart it after "
                "changing backlog.mcp.enabled",
            }
        )


def _item_id(base: str, caller: str, key: str) -> str:
    response = _get(f"{base}/items", {"key": key, "caller_id": caller})
    if not 200 <= response.status_code < 300:
        raise _Refused(_error(response))
    items = _json(response).get("items")
    if not isinstance(items, list):
        raise _invalid(response)
    item_id = items[0].get("item_id") if items and isinstance(items[0], dict) else None
    if not isinstance(item_id, str) or not _ITEM_ID.fullmatch(item_id):
        raise _Refused({"ok": False, "error": "backlog item not found", "status_code": 404})
    return item_id


def _guarded(call: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
    try:
        return call()
    except _Refused as refused:
        return refused.value
    except requests.RequestException:
        return {"ok": False, "error": "backlog unavailable"}


async def backlog_list(
    workplace: Workplace,
    state: Annotated[
        str,
        Field(
            description='One item state: "ready", "queued", "waiting", "working", "unknown", '
            '"done" or "cancelled".'
        ),
    ] = "ready",
    after: Annotated[
        Optional[str], Field(description="The previous page's next_cursor, for the next page.")
    ] = None,
) -> Dict[str, Any]:
    """List a backlog workplace's items in one state, a page of 100 at a time.

    Returns ``{"ok": true, "items": [...], "next_cursor": ...}``. Pass ``next_cursor`` as
    ``after`` for the next page; it is null on the last page.
    """

    def call() -> Dict[str, Any]:
        base = _base(workplace)
        caller = _caller()
        params: Dict[str, Any] = {"state": state, "limit": PAGE, "caller_id": caller}
        if after is not None:
            params["after"] = after
        response = _get(f"{base}/items", params)
        if not 200 <= response.status_code < 300:
            return _error(response)
        body = _json(response)
        if not isinstance(body.get("items"), list):
            raise _invalid(response)
        return {"ok": True, "items": body["items"], "next_cursor": body.get("next_cursor")}

    return await asyncio.to_thread(_guarded, call)


async def backlog_get(workplace: Workplace, key: ItemKey) -> Dict[str, Any]:
    """Show one backlog item by its exact key, including its live attempt."""

    def call() -> Dict[str, Any]:
        base = _base(workplace)
        caller = _caller()
        item_id = _item_id(base, caller, key)
        response = _get(f"{base}/items/{item_id}", {"caller_id": caller})
        if not 200 <= response.status_code < 300:
            return _error(response)
        return {"ok": True, "item": _json(response)}

    return await asyncio.to_thread(_guarded, call)


async def backlog_request(
    workplace: Workplace,
    kind: Annotated[
        str,
        Field(
            description="add, propose, set_check, depend, undepend, hold, release, park, "
            "unpark or prioritise."
        ),
    ],
    key: ItemKey,
    title: Annotated[Optional[str], Field(description="add and propose: the title.")] = None,
    group: Annotated[
        Optional[str],
        Field(
            description="add and propose: the group. The conductor's add into an approved "
            "group is approved with it."
        ),
    ] = None,
    priority: Annotated[
        Optional[int], Field(description="add, propose and prioritise: -100 to 100.")
    ] = None,
    weight: Annotated[
        Optional[str], Field(description='add and propose: "light" (default) or "heavy".')
    ] = None,
    check: Annotated[
        Optional[Dict[str, Any]],
        Field(
            description="add, propose and set_check: the check, such as "
            '{"kind": "artifact_present@1", "path": "out/report.md"}.'
        ),
    ] = None,
    dependency_key: Annotated[
        Optional[str], Field(description="depend and undepend: the prerequisite item's key.")
    ] = None,
    reason: Annotated[Optional[str], Field(description="park: why.")] = None,
    who: Annotated[
        Optional[str], Field(description='hold: who it waits for, such as "user".')
    ] = None,
    on: Annotated[
        Optional[str],
        Field(
            description='hold on "none", "item:<key>", "pr:owner/repo:N:merged|review|comment", '
            'or "issue:owner/repo:N:closed|comment". A user hold cannot wait for a review or comment.'
        ),
    ] = None,
    ask: Annotated[Optional[str], Field(description="hold: what is asked.")] = None,
    return_days: Annotated[
        Optional[int],
        Field(description='hold on "none", a PR or an issue for 1 to 365 days (default 7).'),
    ] = None,
    hold_id: Annotated[
        Optional[str], Field(description="release: the hold's id, from backlog_get.")
    ] = None,
    request_key: RequestKey = None,
) -> Dict[str, Any]:
    """File a backlog request as this agent: add, propose, set_check, depend, undepend, hold,
    release, park, unpark or prioritise. The server checks the role: a worker may only
    propose, hold its own item and release its own holds. With wakes active, the person ends
    a wait on them by running ``cao backlog answer --workplace SLUG``."""

    def call() -> Dict[str, Any]:
        base = _base(workplace)
        if kind not in AGENT_KINDS:
            return {"ok": False, "error": f"kind {kind!r} is not an agent request kind"}
        caller = _caller()
        _require_agents()
        fields = {
            "title": title,
            "group": group,
            "priority": priority,
            "weight": weight,
            "check": check,
            "dependency_key": dependency_key,
            "reason": reason,
            "who": who,
            "on": on,
            "ask": ask,
            "return_days": return_days,
            "hold_id": hold_id,
        }
        body = {"kind": kind, "key": key} | {
            name: value for name, value in fields.items() if value is not None
        }
        response = _post(f"{base}/requests", caller, body, request_key)
        if not 200 <= response.status_code < 300:
            return _error(response)
        return {"ok": True, "request": _json(response)}

    return await asyncio.to_thread(_guarded, call)


async def backlog_start(
    workplace: Workplace,
    key: ItemKey,
    expected_output: Annotated[
        str, Field(description="The brief for the task: what the worker must deliver.")
    ],
    request_key: RequestKey = None,
) -> Dict[str, Any]:
    """Start a ready backlog item as the bound conductor. It creates a task; then assign a
    worker with assign(task_id=...)."""

    def call() -> Dict[str, Any]:
        base = _base(workplace)
        caller = _caller()
        item_id = _item_id(base, caller, key)
        response = _post(
            f"{base}/items/{item_id}/start",
            caller,
            {"expected_output": expected_output},
            request_key,
        )
        if 200 <= response.status_code < 300:
            body = _json(response)
            return {
                "ok": True,
                "task_id": body.get("task_id"),
                "next": body.get("next"),
                "attempt": body,
            }
        result = _error(response)
        try:
            body = response.json()
        except ValueError:
            return result
        if not isinstance(body, dict) or not isinstance(body.get("reason"), str):
            return result
        result["reason"] = body["reason"]
        live = body.get("attempt")
        if body["reason"] == "attempt_live" and isinstance(live, dict):
            result |= {
                "attempt_id": live.get("attempt_id"),
                "task_id": live.get("task_id"),
                "advice": "this may be your earlier start; check backlog_get",
            }
        return result

    return await asyncio.to_thread(_guarded, call)
