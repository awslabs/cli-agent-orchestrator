"""The cao-mcp-server tools must not run their HTTP calls on the event loop (#1883, #1898).

Every tool in ``mcp_server/server.py`` is a coroutine served by one FastMCP event loop. A
blocking ``requests`` call made straight from a coroutine stops that loop, so while one tool
waits on cao-server no other tool call from the same agent is served, for up to the request
timeout. PR #1882 fixed this for the MCP Apps tools with ``asyncio.to_thread``; these tests
hold the main server's tools to the same rule, with the same two checks:

* ``test_tool_http_calls_run_off_the_event_loop`` records the thread each ``requests`` call
  runs on and asserts it is not the loop thread. It fails if a tool goes back to calling
  ``requests`` (directly or through a helper) on the loop.
* ``test_two_tools_run_concurrently`` runs two tools under ``gather`` on a shared
  ``threading.Barrier(2)``, which only opens when both calls are in flight at once.

``test_no_async_tool_calls_requests_on_the_loop`` is a source-level backstop for the direct
case: it fails on any ``async def`` in ``server.py`` that calls ``requests.<verb>`` outside a
thread hop (``asyncio.to_thread`` or ``_long_to_thread``), including for a tool this file has no
case for yet.

``test_every_registered_async_tool_has_an_off_loop_case`` audits the table itself: a
registered ``async def`` tool in ``server.py`` with no ``CASES`` row and no named exception
fails, so a tool added tomorrow cannot skip the probe the way ``read_inbox`` did. The plain
``def`` tools are probed through FastMCP dispatch instead of exempted, so the threadpool hop
FastMCP gives them today is tested rather than assumed.

The task tools exist only when ``tasks.enabled`` is true at import. The case table reaches
them through the ``task_server`` fixture, a second copy of ``server.py`` run in this process
(so coverage sees their lines), and ``test_task_tools_http_calls_run_off_the_event_loop``
checks the same thing in a subprocess against the real import, the way
``test_task_report_status_callback.py`` does. The working-directory variants of
``handoff``/``assign``/``assign_task`` exist only with ``CAO_ENABLE_WORKING_DIRECTORY`` on
at import, so their rows run against the ``wd_server``/``wd_task_server`` copies the same way.
"""

from __future__ import annotations

import ast
import asyncio
import contextvars
import importlib.util
import json
import logging
import os
import re
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Tuple
from unittest.mock import AsyncMock, MagicMock

import pytest
import requests
from fastmcp import Client

from cli_agent_orchestrator.mcp_server import backlog_tools, server

TERMINAL = "a1b2c3d4"
CALLER = "bbbbbbbb"
WORKER = "cccccccc"  # a terminal TERMINAL created: its row names TERMINAL as caller_id
TASK = "7f3c1a52-8b9d-4e6f-a1c2-3d4e5f607182"  # a canonical UUIDv4, as validate_task_id requires
# The verbs the tools use, and so the ones ``calls`` patches: its fake takes the URL as the first
# argument, which ``requests.request(method, url)`` does not.
_VERBS = ("get", "post", "put", "patch", "delete")
# Every module-level request function ``requests.api`` defines. The backstop at the end of this
# file matches these, so a coroutine cannot call ``requests.head``, ``requests.options`` or the
# generic ``requests.request`` on the loop unseen. The bearer guards share one verb set
# (``test_bearer_call_site_census.VERBS``), and it lacks ``options``, so it is not reused here.
_EVERY_REQUESTS_FUNCTION = ("get", "post", "put", "patch", "delete", "head", "options", "request")


class _Resp:
    """The slice of ``requests.Response`` the tools read."""

    def __init__(self, status_code: int, body: Any, lines: Optional[List[str]] = None) -> None:
        self.status_code = status_code
        self.ok = status_code < 400
        self.headers: Dict[str, str] = {}
        self.text = json.dumps(body)
        self._body = body
        self._lines = lines or []
        #: The thread each streamed line was read on. ``_Calls`` points this at its own list.
        self.read_threads: List[int] = []

    def json(self) -> Any:
        return self._body

    def raise_for_status(self) -> None:
        if not self.ok:
            raise requests.HTTPError(f"{self.status_code}", response=self)  # type: ignore[arg-type]

    def iter_lines(self, decode_unicode: bool = False) -> Any:
        # A generator, so the thread is noted when a line is read, not when the stream is
        # opened: a read loop moved back onto the event loop is what this must show.
        for line in self._lines:
            self.read_threads.append(threading.get_ident())
            yield line

    def close(self) -> None:
        return None


def _terminal_row(terminal_id: str = TERMINAL) -> Dict[str, Any]:
    return {
        "id": terminal_id,
        "session_name": "cao-session",
        "provider": "kiro_cli",
        "agent_profile": "dev",
        "allowed_tools": ["*"],
        "ephemeral": False,
        "status": "idle",
        "caller_id": TERMINAL if terminal_id == WORKER else CALLER,
    }


_ITEM_ID = "00000000-0000-0000-0000-000000000001"  # 36 hex-and-dash characters, as backlog needs
_INBOX_ROW = {
    "id": 1,
    "sender_id": CALLER,
    "created_at": "2026-01-01T00:00:00",
    "is_system_notice": False,
    "message": "m",
}
_RUN = {"run_id": "x", "state": "completed", "steps": [], "kind": "script"}
_SPEC = {"name": "wf", "path": "/p/wf.py", "content_hash": "h"}


def _answer(verb: str, url: str) -> _Resp:
    """The answer cao-server would give, shaped so each tool reaches its HTTP call."""
    path = url.split("://", 1)[-1].split("/", 1)[-1]
    path = "/" + path.split("?", 1)[0]
    if path.endswith("/runs/gone/events"):
        return _Resp(404, {"detail": "Not Found"})
    if path.endswith("/events"):
        data = json.dumps({"seq": 1, "event_type": "run.completed", "state": "completed"})
        return _Resp(200, {}, ["event: run.completed", f"data: {data}", "id: 1", ""])
    if path == "/backlog/status":
        return _Resp(200, {"agents": "effective"})
    if re.fullmatch(r"/backlog/workplaces/[^/]+/items", path):
        return _Resp(200, {"items": [{"item_id": _ITEM_ID, "key": "k"}], "next_cursor": None})
    if re.fullmatch(r"/backlog/workplaces/[^/]+/items/[^/]+", path):
        return _Resp(200, {"item_id": _ITEM_ID, "key": "k"})
    if path.endswith("/start") and "/backlog/" in path:
        return _Resp(200, {"task_id": "t1", "next": "assign", "attempt_id": "a1"})
    if re.fullmatch(r"/backlog/workplaces/[^/]+/requests", path):
        return _Resp(200, {"request_id": "r1"})
    if path.endswith("/working-directory"):
        return _Resp(200, {"working_directory": "/tmp"})
    if path.endswith("/siblings"):
        return _Resp(200, [])
    if path.endswith("/metadata"):
        return _Resp(200, {"metadata": {}})
    if path.endswith("/inbox/messages/read"):
        return _Resp(200, {"marked": [1], "working": True})
    if path.endswith("/inbox/messages") and verb == "get":
        return _Resp(200, [_INBOX_ROW])
    if path.endswith("/inbox/messages"):
        return _Resp(200, {"success": True, "delivery": "delivered"})
    if path == "/terminals/run-step":
        return _Resp(200, {"terminal_id": WORKER, "last_message": "done", "torn_down": True})
    if re.search(r"/terminals/[^/]+$", path):
        return _Resp(200, _terminal_row(path.rsplit("/", 1)[-1]))
    if path == "/ephemeral-agents" and verb == "post":
        return _Resp(201, {"success": True, "name": "eph-1"})
    if path.startswith("/handoff-results/"):
        return _Resp(
            200,
            {
                "state": "completed",
                "terminal_id": WORKER,
                "last_message": "done",
                "error_message": None,
            },
        )
    if verb == "post" and path.startswith("/sessions/") and path.endswith("/terminals"):
        return _Resp(200, _terminal_row(WORKER))
    if path == "/outcomes":
        if verb == "post":
            return _Resp(200, {"outcome": {"id": 7}, "launch_linked": False})
        return _Resp(200, {"outcomes": []})
    if path == "/lessons":
        return _Resp(
            200, {"key": "k", "scope": "agent", "scope_id": "dev", "target_agent_profile": "dev"}
        )
    if path.startswith("/skills/"):
        return _Resp(200, {"content": "body"})
    if path == "/agui/v1/emit_ui":
        return _Resp(200, {"ok": True})
    if path.endswith("/steps/s1/output"):
        return _Resp(200, {"validated": True, "errors": []})
    if path.endswith("/plan"):
        return _Resp(200, {"run_id": "x", "plan_id": "p", "approved": False})
    if path == "/workflows/runs:submit":
        return _Resp(202, {**_RUN, "links": {"status": "/workflows/runs/x"}})
    if path == "/workflows/runs" and verb == "get":
        return _Resp(200, [])
    if path.startswith("/workflows/runs"):
        return _Resp(200, _RUN)
    if path == "/workflows/validate":
        return _Resp(200, {"status": "pass", "findings": []})
    if path.startswith("/workflows"):
        return _Resp(200, _SPEC)
    return _Resp(200, {})


class _Calls:
    """Every ``requests`` call, with the thread it ran on."""

    def __init__(self, answer: Callable[[str, str], _Resp] = _answer) -> None:
        self.calls: List[Tuple[str, str, int]] = []
        self.thread_names: List[str] = []
        self.read_threads: List[int] = []
        self.params: List[Any] = []
        self._answer = answer

    def hook(self, verb: str) -> Callable[..., _Resp]:
        def _call(url: str, *args: Any, **kwargs: Any) -> _Resp:
            self.calls.append((verb, url, threading.get_ident()))
            self.thread_names.append(threading.current_thread().name)
            self.params.append(kwargs.get("params"))
            response = self._answer(verb, url)
            response.read_threads = self.read_threads
            return response

        return _call

    def seen(self, verb: str, fragment: str) -> bool:
        return any(v == verb and fragment in url for v, url, _ in self.calls)


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> _Calls:
    """Route every ``requests`` verb to a recorder; no test reaches a real server.

    ``server.requests`` is the one shared ``requests`` module, so this also covers the
    calls made from ``mcp_server.utils``, ``utils.orchestration`` and ``utils.caller_tools``.
    """
    for name in list(os.environ):
        if name.startswith("CAO_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("CAO_TERMINAL_ID", TERMINAL)
    recorder = _Calls()
    for verb in _VERBS:
        monkeypatch.setattr(server.requests, verb, recorder.hook(verb))
    return recorder


@pytest.fixture
def memory_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    """Memory on, with the store itself faked: these tests are about the HTTP calls."""
    from cli_agent_orchestrator.services import memory_entities, memory_gateway
    from cli_agent_orchestrator.services import memory_service as memory_service_module
    from cli_agent_orchestrator.services import settings_service

    monkeypatch.setattr(settings_service, "is_memory_enabled", lambda: True)
    monkeypatch.setattr(settings_service, "is_memory_store_scope_feedback_enabled", lambda: False)
    monkeypatch.setattr(memory_gateway, "remote_memory_url", lambda: None)
    monkeypatch.setattr(memory_entities, "configuration", lambda: (True, None))
    monkeypatch.setattr(
        memory_gateway, "map_memory_entities", AsyncMock(return_value={"success": True})
    )
    stored = SimpleNamespace(
        key="k",
        scope="project",
        scope_id="s",
        file_path="/tmp/k.md",
        action="created",
        created_at=1,
        updated_at=1,
        superseded=[],
        similar=[],
    )
    deleted = MagicMock()
    deleted.__bool__.return_value = True
    deleted.action = "deleted"
    deleted.path = "/tmp/k.md"
    fake = MagicMock()
    fake.return_value.store = AsyncMock(return_value=stored)
    fake.return_value.recall = AsyncMock(return_value=[])
    fake.return_value.related = AsyncMock(return_value={"success": True})
    fake.return_value.restore = AsyncMock(return_value={"success": True})
    fake.return_value.forget = AsyncMock(return_value=deleted)
    fake.return_value.get_memory = AsyncMock(return_value={"key": "k", "content": "c"})
    monkeypatch.setattr(memory_service_module, "MemoryService", fake)


def _server_copy(
    monkeypatch: pytest.MonkeyPatch, suffix: str, *, tasks: bool, working_directory: bool
) -> Any:
    """``server.py`` executed once more, under another name, with import-time switches set.

    The task tools exist only when ``tasks.enabled`` is true at import, and the
    working-directory variants only with ``CAO_ENABLE_WORKING_DIRECTORY`` on; ``server``
    was imported with both off. Running the same source again with a switch on gives that
    variant's code to this process, so the case table below can call it like any other
    tool and coverage sees the lines. The copy has its own ``mcp``; nothing it registers
    touches the ``server`` the other cases use, and it shares ``requests`` with it.
    """
    from cli_agent_orchestrator.services import settings_service

    monkeypatch.setattr(settings_service, "is_tasks_enabled", lambda: tasks)
    if working_directory:
        monkeypatch.setenv("CAO_ENABLE_WORKING_DIRECTORY", "true")
    else:
        monkeypatch.delenv("CAO_ENABLE_WORKING_DIRECTORY", raising=False)
    name = f"cli_agent_orchestrator.mcp_server._server_{suffix}"
    spec = importlib.util.spec_from_file_location(name, server.__file__)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    assert module.TASKS_ENABLED is tasks
    assert module.ENABLE_WORKING_DIRECTORY is working_directory
    return module


@pytest.fixture
def task_server(monkeypatch: pytest.MonkeyPatch) -> Any:
    module = _server_copy(monkeypatch, "with_tasks", tasks=True, working_directory=False)
    assert hasattr(module, "task_create"), "tasks are not enabled in the copy"
    return module


@pytest.fixture
def wd_server(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The working-directory variants of ``handoff`` and ``assign`` (tasks off)."""
    return _server_copy(monkeypatch, "with_working_directory", tasks=False, working_directory=True)


@pytest.fixture
def wd_task_server(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The working-directory variant of ``assign_task`` (tasks on)."""
    return _server_copy(
        monkeypatch, "with_tasks_and_working_directory", tasks=True, working_directory=True
    )


def _elastic_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAO_ELASTIC_WORKER_ID", "deadbeef")
    monkeypatch.setenv("CAO_ELASTIC_BROKER_URL", "http://broker:9890")
    monkeypatch.setenv("CAO_ELASTIC_RELEASE_TOKEN", "release-token")


def _workflow_step_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CAO_WORKFLOW_RUN_ID", "r1")
    monkeypatch.setenv("CAO_WORKFLOW_STEP_ID", "s1")


def _unbound(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CAO_TERMINAL_ID")


# (tool, kwargs, extra setup, [(verb, url fragment) the tool must have called]).
# Every parameter is passed explicitly: called directly, an omitted ``Field(...)`` default
# arrives as a ``FieldInfo`` object, not its default.
_Setup = Optional[Callable[[pytest.MonkeyPatch], None]]
CASES: List[Tuple[str, Dict[str, Any], _Setup, List[Tuple[str, str]]]] = [
    # --- the 16 tools that call ``requests`` directly (the 3 task tools are listed below) ---
    (
        "complete_assignment",
        {"message": "done"},
        _elastic_env,
        [("get", f"/terminals/{TERMINAL}"), ("post", "/workers/deadbeef/complete")],
    ),
    ("emit_ui", {"component": "progress", "props": {}}, None, [("post", "/agui/v1/emit_ui")]),
    (
        "workflow_return",
        {"output": {}, "output_schema": None},
        _workflow_step_env,
        [("post", "/workflows/runs/r1/steps/s1/output")],
    ),
    ("workflow_plan_approval", {"run_id": "x"}, None, [("get", "/workflows/runs/x/plan")]),
    ("workflow_status", {"run_id": "x"}, None, [("get", "/workflows/runs/x")]),
    ("workflow_result", {"run_id": "x"}, None, [("get", "/workflows/runs/x/result")]),
    ("workflow_list", {"state": None, "limit": 5}, None, [("get", "/workflows/runs")]),
    (
        "workflow_wait",
        {"run_id": "x"},
        None,
        [("get", "/workflows/runs/x"), ("get", "/workflows/runs/x/result")],
    ),
    (
        "workflow_events",
        {"run_id": "x", "after_seq": None, "max_events": 5},
        None,
        [("get", "/workflows/runs/x/events")],
    ),
    ("workflow_create", {"name": "wf", "source": "s"}, None, [("post", "/workflows")]),
    (
        "workflow_update",
        {"name": "wf", "source": "s", "expected_hash": "h"},
        None,
        [("put", "/workflows/wf")],
    ),
    ("workflow_get", {"name": "wf"}, None, [("get", "/workflows/wf")]),
    ("workflow_validate", {"source": "s"}, None, [("post", "/workflows/validate")]),
    # --- the 13 tools that reach ``requests`` through a helper ---
    (
        "answer_user_prompt",
        {"terminal_id": CALLER, "answer": "1"},
        _unbound,
        [("get", f"/terminals/{CALLER}")],
    ),
    ("load_skill", {"name": "s"}, None, [("get", "/skills/s")]),
    (
        "list_siblings",
        {"depth": None, "cross_session": False},
        None,
        [("get", f"/terminals/{TERMINAL}"), ("get", "/siblings")],
    ),
    ("update_metadata", {"metadata": {"a": 1}}, None, [("patch", "/metadata")]),
    (
        "memory_store",
        {"content": "c", "scope": "project", "memory_type": "project", "key": None, "tags": None},
        None,
        [("get", f"/terminals/{TERMINAL}"), ("get", "/working-directory")],
    ),
    (
        "memory_recall",
        {
            "query": None,
            "scope": None,
            "memory_type": None,
            "limit": 5,
            "search_mode": None,
            "sort_by": None,
            "include_related": False,
        },
        None,
        [("get", f"/terminals/{TERMINAL}"), ("get", "/working-directory")],
    ),
    (
        "memory_related",
        {
            "key": "k",
            "scope": None,
            "depth": 1,
            "types": None,
            "direction": "both",
            "limit": 5,
        },
        None,
        [("get", f"/terminals/{TERMINAL}"), ("get", "/working-directory")],
    ),
    (
        "memory_map",
        {"scope": None, "entity_id": None, "kind": None, "limit": 5},
        None,
        [("get", f"/terminals/{TERMINAL}"), ("get", "/working-directory")],
    ),
    (
        "memory_restore",
        {"key": "k", "scope": "project", "version": None},
        None,
        [("get", f"/terminals/{TERMINAL}"), ("get", "/working-directory")],
    ),
    (
        "memory_forget",
        {"key": "k", "scope": "project"},
        None,
        [("get", f"/terminals/{TERMINAL}"), ("get", "/working-directory")],
    ),
    (
        "report_outcome",
        {
            "task_label": "t",
            "success": True,
            "workflow_name": None,
            "agent_profile": None,
            "score": None,
            "friction_notes": "",
            "terminal_id": None,
        },
        None,
        [("get", f"/terminals/{TERMINAL}"), ("post", "/outcomes")],
    ),
    (
        "list_outcomes",
        {"session_name": None, "agent_profile": None, "workflow_name": None, "limit": 5},
        None,
        [("get", f"/terminals/{TERMINAL}"), ("get", "/outcomes")],
    ),
    (
        "store_lesson",
        {"target_agent_profile": "dev", "content": "c", "key": None, "tags": None},
        None,
        [("post", "/lessons")],
    ),
    # --- the task tools: from the ``task_server`` copy of server.py, see that fixture ---
    (
        "task_create",
        {"title": "t", "expected_output": "o", "working_directory": "/tmp", "depends_on": None},
        None,
        [("post", "/tasks")],
    ),
    ("task_get", {"task_id": TASK}, None, [("get", f"/tasks/{TASK}")]),
    (
        "task_report_status",
        {"task_id": TASK, "worker_status": "working", "evidence": None},
        None,
        [("post", f"/tasks/{TASK}/status")],
    ),
    # --- found beyond the issue's 29: same defect, same file. ``memory_get`` is one of them:
    # #1445 added it after the issue was filed, with the same caller-context read as the other
    # memory tools ---
    (
        "memory_get",
        {"key": "k", "scope": None, "include_history": False, "max_chars": 100},
        None,
        [("get", f"/terminals/{TERMINAL}"), ("get", "/working-directory")],
    ),
    (
        "workflow_run",
        {"name_or_path": "wf", "inputs": None, "run_id": None, "working_directory": None},
        None,
        [("get", "/working-directory"), ("post", "/workflows/runs")],
    ),
    (
        "workflow_start",
        {"name_or_path": "wf", "inputs": None, "run_id": None, "working_directory": None},
        None,
        [("get", "/working-directory"), ("post", "/workflows/runs:submit")],
    ),
    (
        "workflow_resume",
        {"run_id": "x", "decisions": None},
        None,
        [("post", "/workflows/runs/x/resume")],
    ),
    ("workflow_cancel", {"run_id": "x"}, None, [("post", "/workflows/runs/x/cancel")]),
    (
        "send_message",
        {"message": "m", "receiver_id": None, "expect_reply": False},
        None,
        [("get", f"/terminals/{TERMINAL}"), ("post", f"/terminals/{CALLER}/inbox/messages")],
    ),
    # --- read_inbox (#1921): added to the server after the issue, and calls the HTTP helpers in
    # ``mcp_server.utils`` rather than ``requests`` itself, so no source-level guard sees it ---
    (
        "read_inbox",
        {"mark_read": [1], "after_id": 0},
        None,
        [
            ("post", f"/terminals/{TERMINAL}/inbox/messages/read"),
            ("get", f"/terminals/{TERMINAL}/inbox/messages"),
        ],
    ),
    # --- the four backlog tools (#1895): found after the issue, same defect ---
    (
        "backlog_list",
        {"workplace": "w", "state": "ready", "after": None},
        None,
        [("get", "/backlog/workplaces/w/items")],
    ),
    (
        "backlog_get",
        {"workplace": "w", "key": "k"},
        None,
        [
            ("get", "/backlog/workplaces/w/items"),
            ("get", f"/backlog/workplaces/w/items/{_ITEM_ID}"),
        ],
    ),
    (
        "backlog_request",
        {
            "workplace": "w",
            "kind": "propose",
            "key": "k",
            "title": "t",
            "group": None,
            "priority": None,
            "weight": None,
            "check": None,
            "dependency_key": None,
            "reason": None,
            "who": None,
            "on": None,
            "ask": None,
            "return_days": None,
            "hold_id": None,
            "request_key": None,
        },
        None,
        [("get", "/backlog/status"), ("post", "/backlog/workplaces/w/requests")],
    ),
    (
        "backlog_start",
        {"workplace": "w", "key": "k", "expected_output": "o", "request_key": None},
        None,
        [("get", "/backlog/workplaces/w/items"), ("post", f"/items/{_ITEM_ID}/start")],
    ),
    # --- the delegation tools (#1898): the allowlist gate, then the whole sync body ---
    (
        "handoff",
        {
            "agent_profile": "developer",
            "message": "m",
            "memory": None,
            "timeout": 60,
            "engine": None,
            "model": None,
            "use_worktree": False,
            "target_host": None,
            "description": None,
        },
        None,
        [("get", f"/terminals/{TERMINAL}"), ("post", "/terminals/run-step")],
    ),
    (
        "assign",
        {
            "agent_profile": "developer",
            "message": "m",
            "memory": None,
            "engine": None,
            "model": None,
            "use_worktree": False,
            "target_host": None,
            "description": None,
            "expect_callback": True,
        },
        None,
        [("get", f"/terminals/{TERMINAL}"), ("post", "/sessions/cao-session/terminals")],
    ),
    # ``assign_task`` is the tasks-enabled registration of the ``assign`` tool; it lives in
    # the ``task_server`` copy, like the task tools above.
    (
        "assign_task",
        {
            "agent_profile": "developer",
            "message": "m",
            "task_id": None,
            "memory": None,
            "engine": None,
            "model": None,
            "use_worktree": False,
            "target_host": None,
            "description": None,
            "expect_callback": True,
        },
        None,
        [("get", f"/terminals/{TERMINAL}"), ("post", "/sessions/cao-session/terminals")],
    ),
    # Registered through a custom Tool subclass, not ``@mcp.tool()``; already threaded.
    (
        "create_ephemeral_agent",
        {
            "purpose": "reviewer",
            "brief": "b",
            "tools": None,
            "provider": None,
            "model_tier": None,
            "effort": None,
            "description": None,
            "memory_family": None,
        },
        None,
        [("get", f"/terminals/{TERMINAL}"), ("post", "/ephemeral-agents")],
    ),
    # --- the working-directory variants: registered only with the flag on at import,
    # so these rows run against the wd_server / wd_task_server copies ---
    pytest.param(
        "handoff",
        {
            "agent_profile": "developer",
            "message": "m",
            "memory": None,
            "timeout": 60,
            "working_directory": "/repo",
            "engine": None,
            "model": None,
            "use_worktree": False,
            "target_host": None,
            "description": None,
        },
        None,
        [("get", f"/terminals/{TERMINAL}"), ("post", "/terminals/run-step")],
        id="handoff_working_directory",
    ),
    pytest.param(
        "assign",
        {
            "agent_profile": "developer",
            "message": "m",
            "memory": None,
            "working_directory": "/repo",
            "engine": None,
            "model": None,
            "use_worktree": False,
            "target_host": None,
            "description": None,
            "expect_callback": True,
        },
        None,
        [("get", f"/terminals/{TERMINAL}"), ("post", "/sessions/cao-session/terminals")],
        id="assign_working_directory",
    ),
    pytest.param(
        "assign_task",
        {
            "agent_profile": "developer",
            "message": "m",
            "task_id": None,
            "memory": None,
            "working_directory": "/repo",
            "engine": None,
            "model": None,
            "use_worktree": False,
            "target_host": None,
            "description": None,
            "expect_callback": True,
        },
        None,
        [("get", f"/terminals/{TERMINAL}"), ("post", "/sessions/cao-session/terminals")],
        id="assign_task_working_directory",
    ),
    # --- branches the rows above do not reach, each named so CHECKS can say what it proves ---
    pytest.param(
        "report_outcome",
        {
            "task_label": "t",
            "success": True,
            "workflow_name": None,
            "agent_profile": None,
            "score": None,
            "friction_notes": "",
            "terminal_id": WORKER,
        },
        None,
        [("get", f"/terminals/{WORKER}"), ("post", "/outcomes")],
        id="report_outcome_with_terminal_id",
    ),
    pytest.param(
        "send_message",
        {"message": "m", "receiver_id": None, "expect_reply": True},
        None,
        [("get", f"/terminals/{TERMINAL}"), ("post", f"/terminals/{CALLER}/inbox/messages")],
        id="send_message_expect_reply",
    ),
    pytest.param(
        "workflow_events",
        {"run_id": "gone", "after_seq": None, "max_events": 5},
        None,
        [("get", "/workflows/runs/gone/events")],
        id="workflow_events_404_probe",
    ),
]


def _reached_the_outcome_post(result: Any, calls: _Calls) -> None:
    """``_target_binding_denial`` let WORKER through, so the POST that follows it was made."""
    assert result == {"success": True, "outcome_id": 7, "launch_linked": False}, result


def _asked_for_a_reply(result: Any, calls: _Calls) -> None:
    assert any(
        isinstance(p, dict) and p.get("expect_reply") == "true" for p in calls.params
    ), f"the inbox POST did not ask for a reply: {calls.params}"


def _probed_the_snapshot_route(result: Any, calls: _Calls) -> None:
    """A 404 from the events route made ``_classify_events_404`` GET the run's snapshot."""
    assert result.get("events_unavailable") is True, result
    assert any(
        verb == "get" and url.endswith("/workflows/runs/gone") for verb, url, _ in calls.calls
    ), f"no probe of the snapshot route: {[(v, u) for v, u, _ in calls.calls]}"


def _backlog_answered_ok(result: Any, calls: _Calls) -> None:
    """The tool got through every step to its answer, not a refusal half way."""
    assert isinstance(result, dict) and result.get("ok") is True, result


def _handoff_succeeded(result: Any, calls: _Calls) -> None:
    assert result.success is True and result.output == "done", result
    assert result.terminal_id == WORKER, result


def _assigned(result: Any, calls: _Calls) -> None:
    assert result.get("success") is True and result.get("terminal_id") == WORKER, result


def _ephemeral_created(result: Any, calls: _Calls) -> None:
    assert result == {"success": True, "name": "eph-1"}, result


def _read_the_inbox(result: Any, calls: _Calls) -> None:
    """The tool marked the message, then read the page: not a refusal half way."""
    assert isinstance(result, dict) and result.get("success") is True, result
    assert result.get("marked") == [1] and result.get("working") is True, result
    assert [message["id"] for message in result.get("messages", [])] == [1], result


#: What each named row above must also show, beyond "every call ran off the loop".
CHECKS: Dict[str, Callable[[Any, _Calls], None]] = {
    "handoff": _handoff_succeeded,
    "assign": _assigned,
    "assign_task": _assigned,
    "handoff_working_directory": _handoff_succeeded,
    "assign_working_directory": _assigned,
    "assign_task_working_directory": _assigned,
    "create_ephemeral_agent": _ephemeral_created,
    "read_inbox": _read_the_inbox,
    "backlog_list": _backlog_answered_ok,
    "backlog_get": _backlog_answered_ok,
    "backlog_request": _backlog_answered_ok,
    "backlog_start": _backlog_answered_ok,
    "report_outcome_with_terminal_id": _reached_the_outcome_post,
    "send_message_expect_reply": _asked_for_a_reply,
    "workflow_events_404_probe": _probed_the_snapshot_route,
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_name, kwargs, setup, expected",
    CASES,
    ids=[case.id if hasattr(case, "marks") else case[0] for case in CASES],
)
async def test_tool_http_calls_run_off_the_event_loop(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    calls: _Calls,
    memory_backend: None,
    tool_name: str,
    kwargs: Dict[str, Any],
    setup: _Setup,
    expected: List[Tuple[str, str]],
) -> None:
    """Each tool's blocking ``requests`` calls must not run on the event-loop thread.

    Fails if a tool goes back to calling ``requests`` on the loop, directly or through a
    sync helper. The tool must also have made the calls listed for it: a tool that returned
    early would otherwise pass without having exercised its HTTP path.
    """
    if setup is not None:
        setup(monkeypatch)
    case_id = request.node.callspec.id
    if case_id in ("handoff_working_directory", "assign_working_directory"):
        owner = request.getfixturevalue("wd_server")
    elif case_id == "assign_task_working_directory":
        owner = request.getfixturevalue("wd_task_server")
    elif tool_name.startswith("task_") or tool_name == "assign_task":
        owner = request.getfixturevalue("task_server")
    elif tool_name.startswith("backlog_"):
        owner = backlog_tools
    else:
        owner = server
    tool = getattr(owner, tool_name)

    loop_thread = threading.get_ident()
    result = await tool(**kwargs)

    for verb, fragment in expected:
        assert calls.seen(verb, fragment), (
            f"{tool_name} made no requests.{verb} call to {fragment}; "
            f"saw {[(v, u) for v, u, _ in calls.calls]}"
        )
    on_loop = [(verb, url) for verb, url, thread in calls.calls if thread == loop_thread]
    assert not on_loop, f"{tool_name}: requests ran on the event loop thread: {on_loop}"
    if case_id in CHECKS:
        CHECKS[case_id](result, calls)
    if case_id == "workflow_events":
        # The GET is only the start: the tool then reads the SSE stream line by line, for up
        # to WORKFLOW_EVENTS_MCP_MAX_SECONDS. Threading only the GET would leave that on the loop.
        assert calls.read_threads, "workflow_events read no line of the stream"
        assert (
            loop_thread not in calls.read_threads
        ), "workflow_events read the SSE stream on the event loop thread"


@pytest.mark.asyncio
async def test_two_tools_run_concurrently(monkeypatch: pytest.MonkeyPatch, calls: _Calls) -> None:
    """Two tools under gather have their HTTP calls in flight at the same time.

    Each patched request waits on a shared ``Barrier(2)``. The barrier only opens when both
    calls are waiting at once, so it passes only if the tools do not block the event loop.
    Run one after another, or on the loop thread, the first call times out and raises
    ``BrokenBarrierError``.
    """
    barrier = threading.Barrier(2, timeout=5)

    def _meet(url: str, *args: Any, **kwargs: Any) -> _Resp:
        barrier.wait()
        return _answer("get", url)

    monkeypatch.setattr(server.requests, "get", _meet)
    monkeypatch.setattr(server.requests, "post", _meet)

    status, created = await asyncio.gather(
        server.workflow_status(run_id="x"),
        server.workflow_validate(source="s"),
    )

    assert status["ok"] is True and status["run_id"] == "x"
    assert created["ok"] is True


@pytest.mark.asyncio
async def test_a_long_handoff_does_not_block_another_tool(
    monkeypatch: pytest.MonkeyPatch, calls: _Calls
) -> None:
    """A handoff held in its run-step POST leaves the loop free for another tool (#1898).

    The patched POST reports that it has started, then holds until the test releases it.
    ``workflow_status`` must complete while the handoff is still held; on the loop thread
    it could not even start. Events order every step, so there are no sleeps to race.
    """
    entered = threading.Event()
    release = threading.Event()
    recorded_post = calls.hook("post")

    def _held_post(url: str, *args: Any, **kwargs: Any) -> _Resp:
        if "/terminals/run-step" not in url:
            return recorded_post(url, *args, **kwargs)
        calls.calls.append(("post", url, threading.get_ident()))
        calls.thread_names.append(threading.current_thread().name)
        entered.set()
        assert release.wait(10), "the test never released the handoff"
        return _answer("post", url)

    monkeypatch.setattr(server.requests, "post", _held_post)
    loop_thread = threading.get_ident()
    handoff = asyncio.create_task(
        server.handoff(
            agent_profile="developer",
            message="m",
            memory=None,
            timeout=60,
            engine=None,
            model=None,
            use_worktree=False,
            target_host=None,
            description=None,
        )
    )
    try:
        assert await asyncio.wait_for(asyncio.to_thread(entered.wait, 10), 15)
        status = await asyncio.wait_for(server.workflow_status(run_id="x"), 10)
        assert status["ok"] is True and status["run_id"] == "x"
        assert not handoff.done(), "the handoff finished before it was released"
    finally:
        release.set()
    result = await asyncio.wait_for(handoff, 10)
    assert result.success is True and result.output == "done", result
    on_loop = [(verb, url) for verb, url, thread in calls.calls if thread == loop_thread]
    assert not on_loop, f"requests ran on the event loop thread: {on_loop}"


@pytest.mark.asyncio
@pytest.mark.parametrize("owner_name", ["server", "wd_server"])
async def test_handoff_body_runs_on_the_long_pool(
    request: pytest.FixtureRequest, calls: _Calls, owner_name: str
) -> None:
    """The handoff body waits on ``cao-mcp-long``, not the default pool (PR #2019 review).

    The run-step POST reads up to ``timeout + 180`` s, past any client tool timeout; a
    cancelled handoff keeps its thread until the POST returns, so on the default pool
    enough of them would stall the allowlist gate and every other ``to_thread`` tool --
    the rule the pool comment in ``server.py`` already states for ``workflow_run``. The
    short allowlist-gate GET stays on the default pool. Both registrations are probed:
    the working-directory variant is a separate function, so it gets its own run.
    """
    owner = server if owner_name == "server" else request.getfixturevalue("wd_server")
    kwargs: Dict[str, Any] = {}
    if owner_name == "wd_server":
        kwargs["working_directory"] = "/repo"
    result = await owner.handoff(
        agent_profile="developer",
        message="m",
        memory=None,
        timeout=60,
        engine=None,
        model=None,
        use_worktree=False,
        target_host=None,
        description=None,
        **kwargs,
    )
    assert result.success is True and result.output == "done", result
    by_call = {
        (verb, url.rsplit("/", 1)[-1]): name
        for (verb, url, _thread), name in zip(calls.calls, calls.thread_names)
    }
    run_step = [name for (verb, tail), name in by_call.items() if tail == "run-step"]
    assert run_step and all(name.startswith("cao-mcp-long") for name in run_step), by_call
    # The first call is the allowlist gate, before the body hop: default pool. Later
    # GETs are the body's own context resolution and ride the long pool with it.
    assert calls.thread_names and not calls.thread_names[0].startswith("cao-mcp-long"), by_call


#: The plain ``def`` tools, with the HTTP calls each must make. ``find_profiles`` makes
#: none -- it searches the local profile store -- so its row proves the search itself ran
#: off the loop, recorded by the patched ``search_profiles`` in the test below.
SYNC_CASES: List[Tuple[str, Dict[str, Any], List[Tuple[str, str]]]] = [
    (
        "delete_terminal",
        {"terminal_id": WORKER},
        [("get", f"/terminals/{WORKER}"), ("delete", f"/terminals/{WORKER}")],
    ),
    ("get_handoff_result", {"job_id": "job1"}, [("get", "/handoff-results/job1")]),
    ("find_profiles", {"query": "dev", "limit": 5}, []),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_name, kwargs, expected", SYNC_CASES, ids=[case[0] for case in SYNC_CASES]
)
async def test_sync_tools_run_off_the_event_loop_through_fastmcp(
    monkeypatch: pytest.MonkeyPatch,
    calls: _Calls,
    tool_name: str,
    kwargs: Dict[str, Any],
    expected: List[Tuple[str, str]],
) -> None:
    """Plain ``def`` tools run in FastMCP's thread pool, probed rather than assumed.

    Called directly, a sync tool runs on the caller's thread and proves nothing: the
    threadpool hop is FastMCP's dispatch, so these go through an in-memory ``Client``.
    If a FastMCP change (or a conversion to ``async def`` without ``to_thread``) put one
    back on the loop, its HTTP calls -- or, for ``find_profiles``, its search -- would
    record the loop thread here.
    """
    from cli_agent_orchestrator.services import profile_search

    searched_on: List[int] = []

    def _search(query: str, limit: int = 5) -> List[Dict[str, Any]]:
        searched_on.append(threading.get_ident())
        return []

    monkeypatch.setattr(profile_search, "search_profiles", _search)
    loop_thread = threading.get_ident()
    async with Client(server.mcp) as client:
        await client.call_tool(tool_name, kwargs)

    for verb, fragment in expected:
        assert calls.seen(verb, fragment), (
            f"{tool_name} made no requests.{verb} call to {fragment}; "
            f"saw {[(v, u) for v, u, _ in calls.calls]}"
        )
    on_loop = [(verb, url) for verb, url, thread in calls.calls if thread == loop_thread]
    assert not on_loop, f"{tool_name}: requests ran on the event loop thread: {on_loop}"
    if tool_name == "find_profiles":
        assert searched_on and loop_thread not in searched_on, searched_on


#: Registered async tools with no ``CASES`` row, and why each is still probed. Keep this
#: short: a row in ``CASES`` is the default, and an entry here must name the test that
#: covers the tool instead.
_OFF_LOOP_CASE_EXCEPTIONS: Dict[str, str] = {
    "assign_elastic": "probed by test_assign_elastic_keeps_its_two_steps_on_the_default_pool",
}


def _registered_tools() -> Tuple[set, set]:
    """(async, sync) tool names registered in ``server.py``, read from its source.

    Registration shapes in that file: ``@mcp.tool(...)`` (with a ``name=`` override --
    ``assign_task`` registers as ``assign``), ``@_register_*`` helpers, and
    ``create_ephemeral_agent``, advertised through ``Tool.from_function`` and run by a
    custom ``Tool`` subclass. Conditional branches register the same names more than
    once; the sets collapse them. The backlog tools are defined in ``backlog_tools.py``
    and registered by assignment, so they are outside this enumeration; their ``CASES``
    rows are asserted separately below.
    """
    tree = ast.parse(Path(server.__file__).read_text())
    async_names: set = set()
    sync_names: set = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and ast.unparse(node.func).endswith("Tool.from_function"):
            if node.args and isinstance(node.args[0], ast.Name):
                async_names.add(node.args[0].id)
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for decorator in node.decorator_list:
            # ``@_register_memory_map`` / ``@_register_memory_restore`` register the
            # function they wrap, conditionally on the memory-entities configuration.
            if isinstance(decorator, ast.Name) and decorator.id.startswith("_register_"):
                target = async_names if isinstance(node, ast.AsyncFunctionDef) else sync_names
                target.add(node.name)
                continue
            if not isinstance(decorator, ast.Call):
                continue
            if ast.unparse(decorator.func) != "mcp.tool":
                continue
            name = node.name
            for keyword in decorator.keywords:
                if keyword.arg == "name" and isinstance(keyword.value, ast.Constant):
                    name = str(keyword.value.value)
            target = async_names if isinstance(node, ast.AsyncFunctionDef) else sync_names
            target.add(name)
    return async_names, sync_names


def test_every_registered_async_tool_has_an_off_loop_case() -> None:
    """No registered async tool may skip the off-loop probe unnoticed.

    ``CASES`` is maintained by hand, and ``read_inbox`` was added to the server while
    #1892 was open and missed until review. A tool added tomorrow now fails here until
    it gets a ``CASES`` row or a named exception. The exceptions are audited too: one
    for a tool that no longer exists, or that gained a row, is stale and fails.
    """
    async_names, sync_names = _registered_tools()
    assert async_names and sync_names, "no tools enumerated from server.py"
    # ``pytest.param`` rows carry their values under ``.values``; plain rows are tuples.
    case_names = {getattr(case, "values", case)[0] for case in CASES}
    # ``assign_task`` is a function name, not a registered name: it registers as
    # ``assign`` when tasks are enabled, and its row probes that registration.
    case_names.discard("assign_task")
    backlog_names = {"backlog_list", "backlog_get", "backlog_request", "backlog_start"}
    assert backlog_names <= case_names, "a backlog tool lost its off-loop case"

    missing = async_names - case_names - set(_OFF_LOOP_CASE_EXCEPTIONS)
    assert not missing, (
        f"registered async tools with no off-loop case: {sorted(missing)}; "
        "add a CASES row or a named exception with the covering test"
    )
    stale = set(_OFF_LOOP_CASE_EXCEPTIONS) - async_names
    assert not stale, f"off-loop exceptions for tools that no longer exist: {sorted(stale)}"
    covered = set(_OFF_LOOP_CASE_EXCEPTIONS) & case_names
    assert not covered, f"off-loop exceptions that now have a CASES row: {sorted(covered)}"
    unknown = case_names - async_names - backlog_names
    assert not unknown, f"CASES rows for tools server.py does not register: {sorted(unknown)}"
    assert {case[0] for case in SYNC_CASES} == sync_names, (
        "the sync-tool probe must cover every plain def tool server.py registers: "
        f"registered {sorted(sync_names)}, probed {sorted(case[0] for case in SYNC_CASES)}"
    )


@pytest.mark.asyncio
async def test_complete_assignment_releases_the_worker_when_cancelled_after_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A client cancel after the result is delivered must not skip the worker release.

    Before the threading change this tool had no ``await``, so delivering the result and
    releasing the worker always ran together. With one ``await`` per step, a cancel landing
    between them delivered the result and never released the worker. A cancelled
    ``to_thread`` does not stop its thread, so both steps now run in one hop.

    No sleeps: events order every step. The delivery step reports that it has delivered, then
    holds until the test has cancelled, so the cancel always lands after the delivery and
    before anything that follows it.
    """
    _elastic_env(monkeypatch)
    delivered = threading.Event()
    cancel_issued = threading.Event()
    released = threading.Event()

    def _deliver(receiver_id: Optional[str], message: str, expect_reply: bool = False) -> Any:
        delivered.set()
        assert cancel_issued.wait(10), "the test never cancelled"
        return {"success": True}

    def _release(url: str, *args: Any, **kwargs: Any) -> _Resp:
        released.set()
        return _Resp(200, {})

    monkeypatch.setattr(server, "_send_message_impl", _deliver)
    monkeypatch.setattr(server.requests, "post", _release)

    task = asyncio.ensure_future(server.complete_assignment(message="done"))
    assert await asyncio.to_thread(delivered.wait, 10), "the result was never delivered"
    task.cancel()
    cancel_issued.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert await asyncio.to_thread(
        released.wait, 5
    ), "the result was delivered, then the cancel skipped the worker release"


# ---------------------------------------------------------------------------
# The calls that can outlive any client timeout get their own thread pool.
#
# A cancelled ``to_thread`` keeps its thread until the blocking call returns. ``workflow_run`` and
# ``workflow_resume`` hold one for up to WORKFLOW_RUN_REQUEST_TIMEOUT (8820 s), far past what any
# client waits for. Enough cancelled runs would fill the default pool, and the allowlist gate also
# runs on it, so every tool would stall. Those two POSTs go to ``server._LONG_CALL_EXECUTOR``, a
# small bounded pool of their own. Nothing else does: ``assign_elastic`` stays on the default pool,
# as on main, because a supervisor places several workers in one turn.

_DEFAULT_POOL_FOR_TEST = 3


def _long_pool_capacity() -> int:
    """How many long calls can block at once: the dedicated pool's size, or, before it existed,
    the size of the default pool they shared with everything else."""
    return getattr(server, "LONG_CALL_MAX_WORKERS", _DEFAULT_POOL_FOR_TEST)


async def _eventually(condition: Callable[[], bool], what: str, within: float = 2.0) -> None:
    """Wait, in steps of 10 ms and for at most ``within`` seconds, until ``condition()`` holds.

    A task that was just started has not necessarily reached its ``submit`` after one turn of
    the loop, so a single ``await asyncio.sleep(0)`` before an assertion is a race. This returns
    as soon as the condition holds, and fails with ``what`` if it never does, rather than
    letting the assertion that follows report a half-finished state.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + within
    while not condition():
        if loop.time() >= deadline:
            pytest.fail(f"{what}: not true within {within} s")
        await asyncio.sleep(0.01)


async def _completes(awaitable: Any, what: str) -> Any:
    try:
        return await asyncio.wait_for(awaitable, 5)
    except asyncio.TimeoutError:
        pytest.fail(f"{what} did not complete in 5 s while long calls were blocked")


@pytest.mark.asyncio
async def test_blocked_long_calls_cannot_starve_a_normal_tool_or_the_gate(
    monkeypatch: pytest.MonkeyPatch, calls: _Calls
) -> None:
    """Fill the long-call capacity with blocked workflow_run POSTs. A normal tool and the
    allowlist gate still complete, and the blocked POSTs ran on the dedicated pool.

    The default pool is shrunk to 3 threads, so on the old code three blocked POSTs fill it and
    the tool and the gate (which both use it) wait behind them. The blocked calls are released
    in ``finally``, so a failure does not leave threads parked and the suite hangs at teardown.
    """
    monkeypatch.delenv("CAO_TERMINAL_ID")
    loop = asyncio.get_running_loop()
    default_pool = ThreadPoolExecutor(
        max_workers=_DEFAULT_POOL_FOR_TEST, thread_name_prefix="test-default"
    )
    loop.set_default_executor(default_pool)
    capacity = _long_pool_capacity()
    release = threading.Event()
    all_blocked = asyncio.Event()
    blocked_on: List[str] = []

    def _post(url: str, *args: Any, **kwargs: Any) -> _Resp:
        if url.endswith("/workflows/runs"):
            blocked_on.append(threading.current_thread().name)
            if len(blocked_on) == capacity:
                loop.call_soon_threadsafe(all_blocked.set)
            assert release.wait(30), "the test never released the blocked call"
        return _answer("post", url)

    monkeypatch.setattr(server.requests, "post", _post)
    runs = [
        asyncio.ensure_future(
            server.workflow_run(
                name_or_path="wf", inputs=None, run_id=None, working_directory="/tmp"
            )
        )
        for _ in range(capacity + 2)
    ]
    try:
        await asyncio.wait_for(all_blocked.wait(), 10)

        status = await _completes(server.workflow_status(run_id="x"), "a normal tool")
        assert status["ok"] is True

        async with Client(server.mcp) as client:
            through_gate = await _completes(
                client.call_tool("workflow_status", {"run_id": "x"}), "the allowlist gate"
            )
        assert through_gate.data["ok"] is True

        assert len(blocked_on) == capacity
        assert not any(
            name.startswith("test-default") for name in blocked_on
        ), f"a long call held a default-pool thread: {blocked_on}"
        assert all(name.startswith("cao-mcp-long") for name in blocked_on), blocked_on
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(*runs, return_exceptions=True), 30)
        default_pool.shutdown(wait=True)
        # The shrunk pool is shut down, so it must not stay the loop's default. The loop has no
        # public getter for the pool it had, so put a fresh default in its place.
        loop.set_default_executor(ThreadPoolExecutor(thread_name_prefix="asyncio"))


@pytest.mark.asyncio
async def test_a_full_long_pool_queues_and_a_cancelled_waiter_never_starts() -> None:
    """With the dedicated pool full, one more long call waits for a free thread, with no bound
    of its own beyond a worker freeing up. If the client cancels it first, it never runs."""
    capacity = server.LONG_CALL_MAX_WORKERS
    loop = asyncio.get_running_loop()
    release = threading.Event()
    all_blocked = asyncio.Event()
    running: List[str] = []
    waiter_ran: List[str] = []

    def _hold() -> str:
        running.append(threading.current_thread().name)
        if len(running) == capacity:
            loop.call_soon_threadsafe(all_blocked.set)
        assert release.wait(30), "the test never released the blocked call"
        return "held"

    holders = [asyncio.ensure_future(server._long_to_thread(_hold)) for _ in range(capacity)]
    try:
        await asyncio.wait_for(all_blocked.wait(), 10)
        waiter = asyncio.ensure_future(server._long_to_thread(lambda: waiter_ran.append("ran")))
        # The waiter is started on the next turn of the loop and parks behind the busy workers
        # at its submit. Nothing else can run it before the holders end.
        await _eventually(
            lambda: server._long_in_flight_count() == capacity + 1, "the waiter was not submitted"
        )
        assert not waiter.done()
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
    finally:
        release.set()
        results = await asyncio.wait_for(asyncio.gather(*holders, return_exceptions=True), 30)
    assert results == ["held"] * capacity
    assert waiter_ran == [], "the cancelled waiter ran after all"
    assert all(name.startswith("cao-mcp-long") for name in running), running


@pytest.mark.asyncio
async def test_a_refused_submit_gives_the_slot_back_and_raises_the_same_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """If the executor refuses the call (it has been shut down), the caller gets that very
    error, the call never runs, and the slot taken for it is released, so the count is 0 again.
    The pool was empty, so no warning is logged either."""
    error = RuntimeError("cannot schedule new futures after shutdown")
    ran: List[str] = []

    def _refuse(*args: Any, **kwargs: Any) -> Any:
        raise error

    assert server._long_in_flight_count() == 0, "an earlier test left a slot taken"
    monkeypatch.setattr(server._LONG_CALL_EXECUTOR, "submit", _refuse)
    caplog.set_level(logging.WARNING, logger=_POOL_LOGGER)

    with pytest.raises(RuntimeError) as caught:
        await server._long_to_thread(lambda: ran.append("ran"), _tool="workflow_run")

    assert caught.value is error
    assert ran == []
    assert server._long_in_flight_count() == 0, "the refused call kept its slot"
    assert _pool_warnings(caplog) == [], "a call that found the pool empty logged a warning"


_UNSET = contextvars.ContextVar("_unset", default="default")


@pytest.mark.asyncio
async def test_long_to_thread_carries_context_returns_and_raises_like_to_thread() -> None:
    """``run_in_executor`` does not copy the context the way ``to_thread`` does; the helper must."""
    token = _UNSET.set("from the caller")
    try:
        seen = await server._long_to_thread(lambda: (_UNSET.get(), threading.current_thread().name))
    finally:
        _UNSET.reset(token)
    assert seen[0] == "from the caller"
    assert seen[1].startswith("cao-mcp-long")
    assert await server._long_to_thread(lambda a, b=1: a + b, 2, b=3) == 5
    with pytest.raises(ValueError, match="boom"):
        await server._long_to_thread(lambda: (_ for _ in ()).throw(ValueError("boom")))


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["workflow_run", "workflow_resume"])
async def test_the_long_workflow_posts_answer_the_same_on_every_path(
    monkeypatch: pytest.MonkeyPatch, calls: _Calls, tool_name: str
) -> None:
    """Success, a server refusal and an unreachable server give the envelopes they always did,
    and the POST runs on the dedicated pool."""
    monkeypatch.delenv("CAO_TERMINAL_ID")
    kwargs: Dict[str, Any] = (
        {"name_or_path": "wf", "inputs": None, "run_id": None, "working_directory": "/tmp"}
        if tool_name == "workflow_run"
        else {"run_id": "x", "decisions": None}
    )
    tool = getattr(server, tool_name)
    threads: List[str] = []
    mode = {"now": "ok"}

    def _post(url: str, *args: Any, **kwargs_: Any) -> _Resp:
        threads.append(threading.current_thread().name)
        if mode["now"] == "refused":
            return _Resp(409, {"detail": "no"})
        if mode["now"] == "down":
            raise requests.ConnectionError("boom")
        return _answer("post", url)

    monkeypatch.setattr(server.requests, "post", _post)

    assert await tool(**kwargs) == {"ok": True, "run_id": "x", "state": "completed", "steps": []}
    mode["now"] = "refused"
    assert await tool(**kwargs) == {"ok": False, "error": "no"}
    mode["now"] = "down"
    assert await tool(**kwargs) == {"ok": False, "error": "could not reach cao-server: boom"}
    assert len(threads) == 3 and all(n.startswith("cao-mcp-long") for n in threads), threads


@pytest.mark.asyncio
async def test_assign_elastic_keeps_its_two_steps_on_the_default_pool(
    monkeypatch: pytest.MonkeyPatch, calls: _Calls
) -> None:
    """``assign_elastic``'s broker POST and its assignment run on the default pool, as on main,
    not the pool for the 8820 s workflow POSTs: a supervisor places several workers in a turn,
    and each placement is two hops. Their results, and the failure text, are what they were."""
    monkeypatch.setenv("CAO_ELASTIC_BROKER_URL", "http://broker:9890")
    monkeypatch.setenv("CAO_ELASTIC_BROKER_TOKEN", "t")
    on: Dict[str, str] = {}

    def _post(url: str, *args: Any, **kwargs: Any) -> _Resp:
        on["lease"] = threading.current_thread().name
        return _Resp(
            200,
            {
                "worker_id": "w1",
                "working_directory": "/tmp",
                "target_host": "h",
                "session_name": "s",
            },
        )

    def _assign(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        on["assign"] = threading.current_thread().name
        return {"success": True, "terminal_id": "t1"}

    monkeypatch.setattr(server.requests, "post", _post)
    monkeypatch.setattr(server, "_assign_impl", _assign)
    result = await server.assign_elastic(
        agent_profile="dev",
        message="m",
        engine=None,
        model=None,
        provider=None,
        description=None,
    )
    assert result["success"] is True and result["worker_id"] == "w1" and result["elastic"] is True
    assert not on["lease"].startswith("cao-mcp-long"), on
    assert not on["assign"].startswith("cao-mcp-long"), on

    def _refused(url: str, *args: Any, **kwargs: Any) -> _Resp:
        return _Resp(503, {"detail": "no capacity"})

    monkeypatch.setattr(server.requests, "post", _refused)
    failed = await server.assign_elastic(
        agent_profile="dev",
        message="m",
        engine=None,
        model=None,
        provider=None,
        description=None,
    )
    assert failed["success"] is False and failed["elastic"] is True
    assert failed["message"].startswith("Elastic assignment failed: "), failed


_POOL_LOGGER = "cli_agent_orchestrator.mcp_server.server"


def _pool_warnings(caplog: pytest.LogCaptureFixture) -> List[logging.LogRecord]:
    return [
        r for r in caplog.records if r.name == _POOL_LOGGER and "cao-mcp-long" in r.getMessage()
    ]


@pytest.mark.asyncio
async def test_a_call_submitted_to_a_full_long_pool_logs_one_warning_naming_the_tool(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The warning says why a ``workflow_run`` is waiting: every long-pool thread is busy.

    Calls that find a free thread log nothing; the one that finds none logs once, with the tool,
    how many calls are in flight and the pool size, and nothing about the call's arguments.
    """
    capacity = server.LONG_CALL_MAX_WORKERS
    loop = asyncio.get_running_loop()
    release = threading.Event()
    all_blocked = asyncio.Event()
    started: List[int] = []

    def _hold() -> str:
        started.append(1)
        if len(started) == capacity:
            loop.call_soon_threadsafe(all_blocked.set)
        assert release.wait(30), "the test never released the blocked call"
        return "held"

    caplog.set_level(logging.WARNING, logger=_POOL_LOGGER)
    holders = [
        asyncio.ensure_future(server._long_to_thread(_hold, _tool="holder"))
        for _ in range(capacity)
    ]
    extra = None
    try:
        await asyncio.wait_for(all_blocked.wait(), 10)
        assert _pool_warnings(caplog) == [], "a call that found a free thread logged"
        assert server._long_in_flight_count() == capacity

        def _queued(*args: Any, **kwargs: Any) -> str:
            return "queued"

        extra = asyncio.ensure_future(
            server._long_to_thread(
                _queued, "secret-argument-1", _tool="workflow_run", token="secret-token"
            )
        )
        await _eventually(
            lambda: len(_pool_warnings(caplog)) >= 1,
            "no warning for a call that found the pool full",
        )
        warned = _pool_warnings(caplog)
        assert len(warned) == 1, [r.getMessage() for r in warned]
        record = warned[0]
        assert record.levelno == logging.WARNING
        assert (record.tool, record.in_flight, record.max_workers) == (
            "workflow_run",
            capacity,
            capacity,
        )
        text = record.getMessage()
        assert "workflow_run" in text and str(capacity) in text
        assert "secret" not in text and "secret" not in str(record.__dict__)
    finally:
        release.set()
        results = await asyncio.wait_for(asyncio.gather(*holders, return_exceptions=True), 30)
        if extra is not None:
            results.append(await asyncio.wait_for(extra, 30))
    assert results[:capacity] == ["held"] * capacity
    assert results[capacity:] == ["queued"], "the queued call's result changed"
    assert server._long_in_flight_count() == 0


@pytest.mark.asyncio
async def test_the_long_pool_count_returns_to_zero_after_a_cancelled_waiter_and_an_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A queued call that the client cancels, a call that raises and a call that returns all
    give their slot back, so the next warning is not a false alarm and never a missed one."""
    capacity = server.LONG_CALL_MAX_WORKERS
    loop = asyncio.get_running_loop()
    release = threading.Event()
    all_blocked = asyncio.Event()
    started: List[int] = []

    def _hold() -> str:
        started.append(1)
        if len(started) == capacity:
            loop.call_soon_threadsafe(all_blocked.set)
        assert release.wait(30), "the test never released the blocked call"
        return "held"

    caplog.set_level(logging.WARNING, logger=_POOL_LOGGER)
    holders = [
        asyncio.ensure_future(server._long_to_thread(_hold, _tool="holder"))
        for _ in range(capacity)
    ]
    try:
        await asyncio.wait_for(all_blocked.wait(), 10)
        waiter = asyncio.ensure_future(server._long_to_thread(lambda: "x", _tool="workflow_run"))
        await _eventually(
            lambda: server._long_in_flight_count() == capacity + 1, "the waiter was not submitted"
        )
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert server._long_in_flight_count() == capacity, "a cancelled waiter kept its slot"
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(*holders, return_exceptions=True), 30)

    def _boom() -> None:
        raise ValueError("boom")

    with pytest.raises(ValueError, match="boom"):
        await server._long_to_thread(_boom, _tool="workflow_run")
    assert await server._long_to_thread(lambda: "ok", _tool="workflow_run") == "ok"
    assert server._long_in_flight_count() == 0
    # With the pool empty again, one more call finds a free thread and logs nothing new.
    before = len(_pool_warnings(caplog))
    await server._long_to_thread(lambda: None, _tool="workflow_run")
    assert len(_pool_warnings(caplog)) == before


# ---------------------------------------------------------------------------
# The task tools: registered only when ``tasks.enabled`` is true at import.

_TASK_SCENARIO = r"""
import asyncio, json, os, sys, threading

os.environ["CAO_TERMINAL_ID"] = "a1b2c3d4"
TASK = "7f3c1a52-8b9d-4e6f-a1c2-3d4e5f607182"  # a canonical UUIDv4, as validate_task_id requires

from cli_agent_orchestrator.mcp_server import server

assert hasattr(server, "task_create"), "tasks are not enabled in this process"
seen = []


def hook(verb):
    def call(url, *args, **kwargs):
        seen.append((verb, url, threading.get_ident()))
        r = type("R", (), {})()
        r.status_code, r.ok, r.headers, r.text = 200, True, {}, "{}"
        r.json = lambda: {"id": "t1"}
        r.raise_for_status = lambda: None
        return r
    return call


for verb in ("get", "post"):
    setattr(server.requests, verb, hook(verb))


async def main():
    loop_thread = threading.get_ident()
    await server.task_create("title", "out", "/tmp", None)
    await server.task_get(TASK)
    await server.task_report_status(TASK, "working", None)
    return loop_thread


loop_thread = asyncio.run(main())
print(json.dumps({
    "loop": loop_thread,
    "calls": [[v, u, t] for v, u, t in seen],
}))
"""


def test_task_tools_http_calls_run_off_the_event_loop(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / "settings.json").write_text(json.dumps({"tasks": {"enabled": True}}))
    env = {k: v for k, v in os.environ.items() if not k.startswith("CAO_")}
    env["CAO_HOME_DIR"] = str(home)
    result = subprocess.run(
        [sys.executable, "-c", _TASK_SCENARIO],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout.strip().splitlines()[-1])

    seen = {(verb, url.rsplit("/", 1)[-1]) for verb, url, _ in report["calls"]}
    assert ("post", "tasks") in seen  # task_create
    assert ("get", "7f3c1a52-8b9d-4e6f-a1c2-3d4e5f607182") in seen  # task_get
    assert ("post", "status") in seen  # task_report_status
    on_loop = [(verb, url) for verb, url, thread in report["calls"] if thread == report["loop"]]
    assert not on_loop, f"task tools ran requests on the event loop thread: {on_loop}"


# ---------------------------------------------------------------------------
# Source-level backstop.


def _requests_calls_on_the_loop(function: ast.AST) -> List[str]:
    """``requests.<verb>(...)`` calls in a coroutine that run on the event loop.

    The walker does not name a thread hop (``asyncio.to_thread``, ``_long_to_thread``, an alias of
    either, ``run_in_executor``). It walks every node of the coroutine, including the receiver of
    a ``.to_thread(...)`` or ``.partial(...)`` call, except two things: the body of a nested
    ``def`` or lambda, which runs where it is called, and a nested ``def``'s annotations, which it
    does not read (only its decorators and defaults are walked). What a hop is handed to run in the thread is
    a reference (``requests.get``), a lambda or a ``functools.partial`` of a reference, and none
    of those is a ``requests.<verb>(...)`` call node, so the walk finds nothing in them. Whatever
    is evaluated before the hop runs is a call node, and is found: ``to_thread(f, requests.get(url))``
    makes the request on the loop, as does a request in a lambda's defaults.
    """
    found: List[str] = []

    def is_partial(callee: ast.AST) -> bool:
        return (isinstance(callee, ast.Attribute) and callee.attr == "partial") or (
            isinstance(callee, ast.Name) and callee.id == "partial"
        )

    def visit(node: ast.AST) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            # The body of a nested def or lambda only runs where it is called. Its defaults and
            # decorators are evaluated here, where it is created, whatever hop it is handed to.
            for decorator in getattr(node, "decorator_list", []):
                visit(decorator)
            for default in [*node.args.defaults, *node.args.kw_defaults]:
                if default is not None:
                    visit(default)
            return
        if isinstance(node, ast.Call):
            callee = node.func
            if (
                isinstance(callee, ast.Attribute)
                and isinstance(callee.value, ast.Name)
                and callee.value.id == "requests"
                and callee.attr in _EVERY_REQUESTS_FUNCTION
            ):
                found.append(f"requests.{callee.attr} at line {node.lineno}")
            elif isinstance(callee, ast.Call) and is_partial(callee.func) and callee.args:
                # ``partial(requests.get, url)()``: the partial only binds, but it is called here.
                bound = callee.args[0]
                if (
                    isinstance(bound, ast.Attribute)
                    and isinstance(bound.value, ast.Name)
                    and bound.value.id == "requests"
                    and bound.attr in _EVERY_REQUESTS_FUNCTION
                ):
                    found.append(f"requests.{bound.attr} (through a partial) at line {node.lineno}")
        for child in ast.iter_child_nodes(node):
            visit(child)

    for child in ast.iter_child_nodes(function):
        visit(child)
    return found


def _on_the_loop(source: str) -> List[str]:
    """Run the backstop's own walker on the first function defined in ``source``."""
    tree = ast.parse(source)
    function = next(
        node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    )
    return _requests_calls_on_the_loop(function)


@pytest.mark.parametrize("function", _EVERY_REQUESTS_FUNCTION)
def test_the_backstop_flags_every_requests_function_on_the_loop(function: str) -> None:
    """A call to any ``requests`` function from a coroutine is flagged, not only the common five.

    ``requests.request("GET", url)`` is the generic form and ``requests.head`` and
    ``requests.options`` are verbs of their own; a walker keyed to get/post/put/patch/delete
    would pass a tool that called one of them on the loop.
    """
    args = '"GET", "http://x"' if function == "request" else '"http://x"'
    found = _on_the_loop(f"async def tool():\n    return requests.{function}({args})\n")
    assert found == [f"requests.{function} at line 2"], found


@pytest.mark.parametrize("function", _EVERY_REQUESTS_FUNCTION)
def test_the_backstop_accepts_every_requests_function_in_a_thread(function: str) -> None:
    """Control: the same calls handed to ``asyncio.to_thread`` or ``_long_to_thread``, directly or
    in a lambda, are clean."""
    args = '"GET", "http://x"' if function == "request" else '"http://x"'
    direct = f"async def tool():\n    return await asyncio.to_thread(requests.{function}, {args})\n"
    in_lambda = (
        f"async def tool():\n"
        f"    return await asyncio.to_thread(lambda: requests.{function}({args}))\n"
    )
    assert _on_the_loop(direct) == []
    assert _on_the_loop(in_lambda) == []
    # The dedicated long-call pool's helper is a thread hop too.
    assert _on_the_loop(direct.replace("asyncio.to_thread", "_long_to_thread")) == []
    assert _on_the_loop(in_lambda.replace("asyncio.to_thread", "_long_to_thread")) == []


_HOPS = ("asyncio.to_thread", "_long_to_thread")


@pytest.mark.parametrize("hop", _HOPS)
@pytest.mark.parametrize(
    "arguments",
    [
        pytest.param('f, requests.get("http://x")', id="positional"),
        pytest.param('f, url=requests.get("http://x")', id="keyword"),
        pytest.param('f, (1, requests.get("http://x"))', id="in-a-tuple"),
        pytest.param('f, {"k": [requests.get("http://x")]}', id="in-a-dict-and-list"),
        pytest.param('f, *[requests.get("http://x")]', id="starred"),
        pytest.param('requests.get("http://x")', id="as-the-callable"),
        pytest.param('functools.partial(f, requests.get("http://x"))', id="bound-by-a-partial"),
        pytest.param('lambda u=requests.get("http://x"): u', id="lambda-default"),
    ],
)
def test_the_backstop_flags_a_request_made_before_the_thread_hop(hop: str, arguments: str) -> None:
    """``to_thread(f, requests.get(url))`` makes the request on the loop, then hands the result
    to a thread: the argument is evaluated before the hop. The walker must look at the
    arguments, not skip the whole call, or a request made this way passes unseen.
    """
    found = _on_the_loop(f"async def tool():\n    return await {hop}({arguments})\n")
    assert len(found) == 1 and found[0].endswith("at line 2"), found


@pytest.mark.parametrize("hop", _HOPS)
@pytest.mark.parametrize(
    "arguments",
    [
        pytest.param('requests.get, "http://x"', id="bare-reference"),
        pytest.param('lambda: requests.get("http://x")', id="lambda-body"),
        pytest.param('functools.partial(requests.get, "http://x")', id="partial-of-a-reference"),
        pytest.param('partial(requests.get, "http://x", timeout=5)', id="bare-partial"),
        pytest.param('f, "http://x", timeout=5', id="plain-arguments"),
        pytest.param("f, data=helper(1), *rest", id="a-call-that-is-not-a-request"),
    ],
)
def test_the_backstop_accepts_what_only_binds_or_runs_in_the_thread(
    hop: str, arguments: str
) -> None:
    """A bare ``requests.get``, a lambda body and a ``partial`` of a reference are the thread's
    work: nothing is requested until the hop runs them. Only a call evaluated before it counts."""
    assert _on_the_loop(f"async def tool():\n    return await {hop}({arguments})\n") == []


@pytest.mark.parametrize("spelling", ["partial", "functools.partial"])
def test_the_backstop_flags_a_partial_of_a_request_that_is_called_on_the_loop(
    spelling: str,
) -> None:
    """``partial(requests.get, url)()`` only binds in the partial, but the call is made here."""
    found = _on_the_loop(
        f"async def tool():\n    return {spelling}(requests.get, 'http://x', timeout=5)()\n"
    )
    assert found == ["requests.get (through a partial) at line 2"], found


@pytest.mark.parametrize(
    "call",
    [
        pytest.param("loop.run_in_executor(None, requests.get, 'http://x')", id="a-reference"),
        pytest.param(
            "loop.run_in_executor(None, functools.partial(requests.get, 'http://x', timeout=5))",
            id="a-partial-of-a-reference",
        ),
    ],
)
def test_the_backstop_accepts_a_request_run_by_run_in_executor(call: str) -> None:
    """``run_in_executor`` is a thread hop: a reference or a partial of one is the thread's work."""
    assert _on_the_loop(f"async def tool(loop):\n    return await {call}\n") == []


@pytest.mark.parametrize(
    "call",
    [
        pytest.param("loop.run_in_executor(None, requests.get('http://x'))", id="called-as-func"),
        pytest.param("loop.run_in_executor(None, f, requests.get('http://x'))", id="as-argument"),
    ],
)
def test_the_backstop_flags_a_request_evaluated_before_run_in_executor(call: str) -> None:
    """The arguments of ``run_in_executor`` are evaluated on the loop, like a ``to_thread``'s."""
    found = _on_the_loop(f"async def tool(loop):\n    return await {call}\n")
    assert len(found) == 1 and found[0].endswith("at line 2"), found


_ALIASED_PRELUDE = (
    "from asyncio import to_thread as tt\nfrom functools import partial\nimport requests\n"
)


@pytest.mark.parametrize(
    ("arguments", "on_the_loop"),
    [
        pytest.param("requests.get, 'http://x'", 0, id="bare-reference"),
        pytest.param("partial(requests.get, 'http://x')", 0, id="partial-of-a-reference"),
        pytest.param("lambda: requests.get('http://x')", 0, id="lambda-body"),
        pytest.param("requests.get('http://x')", 1, id="as-the-callable"),
        pytest.param("f, requests.get('http://x')", 1, id="argument"),
        pytest.param("partial(requests.get, 'http://x')()", 1, id="partial-called-on-the-loop"),
        pytest.param(
            "partial(requests.get, 'http://x'), timeout=requests.get('http://x')",
            1,
            id="keyword",
        ),
        pytest.param("lambda u=requests.get('http://x'): u", 1, id="lambda-default"),
        pytest.param("lambda *, u=requests.get('http://x'): u", 1, id="lambda-keyword-default"),
        pytest.param("partial(lambda u=requests.get('http://x'): u)", 1, id="partial-of-a-lambda"),
    ],
)
def test_the_backstop_reads_an_aliased_to_thread_like_to_thread(
    arguments: str, on_the_loop: int
) -> None:
    """``from asyncio import to_thread as tt`` is read like ``asyncio.to_thread``.

    The walker does not name the hop, so an alias changes nothing, and this pins that: a request
    evaluated where the hop is called (an argument, a keyword, a lambda's defaults, a partial
    called on the loop) is found under ``tt`` as under ``asyncio.to_thread``, and what only runs
    in the thread (a reference, a lambda body, a partial of a reference) is not. The snippet has
    the real import. If the walker ever starts keying on the hop's name, it has to handle the
    alias or these cases fail.
    """

    def found(callee: str) -> List[str]:
        return _on_the_loop(
            f"{_ALIASED_PRELUDE}async def tool():\n    return await {callee}({arguments})\n"
        )

    aliased = found("tt")
    assert len(aliased) == on_the_loop, aliased
    assert aliased == found("asyncio.to_thread"), (aliased, found("asyncio.to_thread"))


@pytest.mark.parametrize(
    "call",
    [
        pytest.param("asyncio.to_thread({d})", id="asyncio.to_thread"),
        pytest.param("_long_to_thread({d})", id="_long_to_thread"),
        pytest.param("to_thread({d})", id="bare-to_thread"),
        pytest.param("tt({d})", id="aliased-to_thread"),
        pytest.param("loop.run_in_executor(None, {d})", id="run_in_executor"),
        pytest.param("tt(partial({d}))", id="partial-in-a-hop"),
        pytest.param("({d})", id="standing-alone"),
    ],
)
def test_the_backstop_flags_a_request_in_a_lambda_default_whatever_the_hop_is_called(
    call: str,
) -> None:
    """A lambda's defaults are evaluated where the lambda is created, on the loop."""
    lambda_default = "lambda u=requests.get('http://x'): u"
    found = _on_the_loop(
        f"{_ALIASED_PRELUDE}async def tool(loop):\n    return await "
        + call.format(d=lambda_default)
        + "\n"
    )
    assert found == ["requests.get at line 5"], found


@pytest.mark.parametrize(
    ("definition", "flagged"),
    [
        pytest.param(
            "def inner(u=requests.get('http://x')):\n        return u", True, id="default"
        ),
        pytest.param(
            "def inner(*, u=requests.get('http://x')):\n        return u",
            True,
            id="keyword-default",
        ),
        pytest.param(
            "async def inner(u=requests.get('http://x')):\n        return u",
            True,
            id="async-default",
        ),
        pytest.param(
            "@deco(requests.get('http://x'))\n    def inner():\n        return 1",
            True,
            id="decorator",
        ),
        pytest.param(
            "def inner():\n        return requests.get('http://x')", False, id="body-runs-elsewhere"
        ),
    ],
)
def test_the_backstop_reads_what_a_nested_def_evaluates_where_it_is_defined(
    definition: str, flagged: bool
) -> None:
    """Defaults and decorators run when the ``def`` statement does, which is on the loop; the
    body runs where the function is called."""
    found = _on_the_loop(f"async def tool():\n    {definition}\n    return inner\n")
    assert len(found) == (1 if flagged else 0), found


@pytest.mark.parametrize(
    "call",
    [
        pytest.param("make_runner(requests.get('http://x')).to_thread(f)", id="to_thread-receiver"),
        pytest.param("requests.get('http://x').to_thread(f)", id="to_thread-receiver-is-a-request"),
        pytest.param(
            "partial(requests.get, 'http://x')().to_thread(f)",
            id="to_thread-receiver-partial-called",
        ),
        pytest.param(
            "asyncio.to_thread(binder(requests.get('http://x')).partial(f))", id="partial-receiver"
        ),
        pytest.param(
            "asyncio.to_thread(requests.get('http://x').partial(f))",
            id="partial-receiver-is-a-request",
        ),
    ],
)
def test_the_backstop_flags_a_request_in_the_receiver_of_a_hop_or_partial_call(call: str) -> None:
    """``make(requests.get(url)).to_thread(f)`` and ``binder(requests.get(url)).partial(f)`` evaluate
    the receiver on the loop before the hop or the partial is called. The walker once skipped the
    receiver of both, because its hop branches did not visit the callee; it reads every node now."""
    found = _on_the_loop(f"{_ALIASED_PRELUDE}async def tool():\n    return await {call}\n")
    assert len(found) == 1 and found[0].endswith("at line 5"), found


def test_no_async_tool_calls_requests_on_the_loop() -> None:
    """No ``async def`` in ``server.py`` calls ``requests.<verb>`` outside ``to_thread`` or
    ``_long_to_thread``.

    A direct-call backstop only: it cannot see a call made through a helper, which
    ``test_tool_http_calls_run_off_the_event_loop`` covers for the tools it lists. It does not
    read requests through the bearer census's view, because it asks a different question: which
    part of a coroutine runs on the loop. The view merges a hop and its arguments into one
    request and cannot say that ``to_thread(f, requests.get(url))`` makes the request here.
    """
    tree = ast.parse(Path(server.__file__).read_text())
    offenders = {
        node.name: hits
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef)
        for hits in [_requests_calls_on_the_loop(node)]
        if hits
    }
    assert not offenders, f"async tools call requests on the event loop: {offenders}"


def test_no_async_backlog_tool_calls_requests_on_the_loop() -> None:
    """The same backstop over ``backlog_tools.py``, whose four tools are registered on this server
    but defined in another module, so the test above never reads them.

    It pins only a future direct ``requests.<verb>`` call in the body of one of the four async
    tools. It does not show the tools are off the loop: the backlog tools reach ``requests``
    through ``_get``, ``_post`` and a nested ``call`` that ``_guarded`` runs, and the walker skips
    nested defs and never follows a helper, so this test also passes on the base, where the tools
    block the loop with ``return _guarded(call)``. The real cover is the parametrized backlog
    cases of ``test_tool_http_calls_run_off_the_event_loop``, which fail on the base."""
    tree = ast.parse(Path(backlog_tools.__file__).read_text())
    tools = [node for node in ast.walk(tree) if isinstance(node, ast.AsyncFunctionDef)]
    assert {node.name for node in tools} >= {
        "backlog_list",
        "backlog_get",
        "backlog_request",
        "backlog_start",
    }, "the backstop no longer sees the backlog tools"
    offenders = {
        node.name: hits for node in tools for hits in [_requests_calls_on_the_loop(node)] if hits
    }
    assert not offenders, f"async backlog tools call requests on the event loop: {offenders}"
