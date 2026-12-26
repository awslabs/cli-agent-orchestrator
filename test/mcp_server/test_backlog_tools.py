"""The four backlog MCP tools behind ``backlog.mcp.enabled`` (#1648 slice 2c)."""

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from test.mcp_server.test_backlog_defaults import BASE_DESCRIPTIONS
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest

BACKLOG_TOOLS = {"backlog_list", "backlog_get", "backlog_request", "backlog_start"}
CALLER = f"{0xA9000001:08x}"
ITEM_ID = str(uuid4())
TASK_ID = str(uuid4())
ATTEMPT_ID = "ab" * 32

PROBE = """
import asyncio
import json
import sys
from pathlib import Path

sandbox = Path(sys.argv[1]).resolve()
Path.home = classmethod(lambda cls: sandbox / "host")

from cli_agent_orchestrator.mcp_server.server import mcp

tools = asyncio.run(mcp.list_tools())
if sys.argv[2] == "hold-schema":
    tool = next(tool for tool in tools if tool.name == "backlog_request")
    fields = tool.parameters["properties"]
    print(json.dumps([(name, fields[name]["description"]) for name in ("on", "return_days")]))
else:
    print(json.dumps(sorted((tool.name, tool.description) for tool in tools)))
"""


def catalog(tmp_path, settings, *, probe="catalog"):
    sandbox = tmp_path / uuid4().hex
    home = sandbox / "cao"
    home.mkdir(parents=True)
    if settings is not None:
        (home / "settings.json").write_text(json.dumps(settings))
    result = subprocess.run(
        [sys.executable, "-c", PROBE, str(sandbox), probe],
        env={
            "CAO_HOME_DIR": str(home),
            "CAO_TUI_AUTOBUILD": "0",
            "CAO_API_PORT": "1",
            "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src"),
        },
        capture_output=True,
        check=True,
    )
    return [tuple(pair) for pair in json.loads(result.stdout)]


def description_hash(tools):
    data = json.dumps(sorted(tools), ensure_ascii=True, separators=(",", ":")).encode()
    return hashlib.sha256(data).hexdigest()


def settings(mcp=True, *, attempts=True, tasks=True, backlog=True, ttl=None):
    block: dict = {"enabled": backlog, "attempts": {"enabled": attempts}}
    if ttl is not None:
        block["attempts"]["external_ttl_seconds"] = ttl
    if mcp is not None:
        block["mcp"] = {"enabled": mcp}
    return {"backlog": block, "tasks": {"enabled": tasks}}


# ------------------------------------------------------------------ registration


def test_all_three_conditions_register_exactly_the_four_tools(tmp_path):
    tools = catalog(tmp_path, settings())
    names = {name for name, _ in tools}
    assert BACKLOG_TOOLS <= names
    assert {name for name in names if name.startswith("backlog")} == BACKLOG_TOOLS
    # Every other description is the base's, byte for byte.
    others = [pair for pair in tools if pair[0] not in BACKLOG_TOOLS]
    assert description_hash(others) == BASE_DESCRIPTIONS[True]
    for forbidden in ("approve", "accept", "bind", "observe", "close", "cancel", "weight", "done"):
        assert not any(forbidden in name for name in names if name.startswith("backlog")), forbidden


def test_backlog_hold_parameter_descriptions(tmp_path):
    descriptions = catalog(tmp_path, settings(), probe="hold-schema")
    assert (
        description_hash(descriptions)
        == "b0026ca693963ca2e08cf976b4905f6bf144c62cd22c7c786582b30bd395e3f5"
    )


@pytest.mark.parametrize(
    "variant, tasks_on",
    [
        (settings(mcp=None), True),
        (settings(mcp=False), True),
        (settings(mcp="true"), True),
        (settings(mcp=1), True),
        (settings(attempts=False), True),
        (settings(ttl=5), True),
        (settings(backlog=False), True),
        (settings(tasks=False), False),
        (None, False),
    ],
    ids=[
        "mcp-absent",
        "mcp-false",
        "mcp-string",
        "mcp-one",
        "attempts-off",
        "attempts-invalid",
        "backlog-off",
        "backlog-diagnostic",
        "no-settings",
    ],
)
def test_any_condition_missing_keeps_the_base_description_bytes(tmp_path, variant, tasks_on):
    tools = catalog(tmp_path, variant)
    assert not BACKLOG_TOOLS & {name for name, _ in tools}
    assert description_hash(tools) == BASE_DESCRIPTIONS[tasks_on]


def test_backlog_tool_registration_reads_settings_once(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "settings.json").write_text(json.dumps(settings()))
    code = (
        "from cli_agent_orchestrator.services import settings_service; "
        "checks = []; "
        "settings_service.is_backlog_mcp_enabled = lambda: (checks.append(True), True)[1]; "
        "from cli_agent_orchestrator.mcp_server import server; "
        "print(len(checks))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        env={**os.environ, "CAO_HOME_DIR": str(home)},
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "1"


def test_mcp_enabled_rule_matches_the_server_rule():
    from cli_agent_orchestrator.utils.backlog_mode import mcp_enabled

    assert mcp_enabled(settings(), True) is True
    assert mcp_enabled(settings(), False) is False
    for variant in (
        settings(mcp=None),
        settings(mcp="true"),
        settings(attempts=False),
        settings(ttl=5),
        settings(tasks=False),
        settings(backlog=False),
        None,
        [],
    ):
        assert mcp_enabled(variant, True) is False, variant


def test_every_backlog_tool_parameter_has_a_description():
    import inspect
    import typing

    from cli_agent_orchestrator.mcp_server import backlog_tools

    for name in sorted(BACKLOG_TOOLS):
        tool = getattr(backlog_tools, name)
        hints = typing.get_type_hints(tool, include_extras=True)
        for param in inspect.signature(tool).parameters:
            meta = getattr(hints[param], "__metadata__", ())
            assert any(getattr(entry, "description", None) for entry in meta), (name, param)
    hints = typing.get_type_hints(backlog_tools.backlog_request, include_extras=True)
    on = hints["on"].__metadata__[0].description
    assert '"none"' in on and '"item:<key>"' in on


def test_tool_kinds_are_the_union_of_the_agent_roles():
    from cli_agent_orchestrator.mcp_server import backlog_tools
    from cli_agent_orchestrator.services.backlog import models

    assert backlog_tools.AGENT_KINDS == models.CONDUCTOR_KINDS | models.WORKER_KINDS
    assert models.WORKER_KINDS == {"propose", "hold", "release"}
    assert models.CONDUCTOR_KINDS == {
        "add",
        "propose",
        "set_check",
        "depend",
        "hold",
        "park",
        "release",
        "undepend",
        "unpark",
        "prioritise",
    }
    operator_only = {
        "approve",
        "accept",
        "cancel",
        "set_weight",
        "observe_source",
        "observe_attempt",
        "close_attempt",
        "start",
        "bind_conductor",
        "clear_conductor",
    }
    assert not backlog_tools.AGENT_KINDS & operator_only


# ------------------------------------------------------------------ calls against a stub


class Stub:
    """A loopback HTTP stub that records every request and answers from a route table."""

    def __init__(self):
        self.calls: list[dict] = []
        self.routes: dict[tuple[str, str], tuple[int, object]] = {}
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self):
                url = urlsplit(self.path)
                length = int(self.headers.get("content-length") or 0)
                body = self.rfile.read(length) if length else b""
                stub.calls.append(
                    {
                        "method": self.command,
                        "path": url.path,
                        "query": parse_qs(url.query),
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": json.loads(body) if body else None,
                    }
                )
                code, payload = stub.routes.get((self.command, url.path), (404, {"detail": "no"}))
                data = json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = _answer

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def stub(monkeypatch):
    from cli_agent_orchestrator.mcp_server import backlog_tools

    server = Stub()
    monkeypatch.setattr(backlog_tools, "API_BASE_URL", server.url)
    monkeypatch.setenv("CAO_TERMINAL_ID", CALLER)
    for name in ("CAO_AUTH_LOCAL_TOKEN", "AUTH0_DOMAIN", "CAO_AUTH_JWKS_URI"):
        monkeypatch.delenv(name, raising=False)
    server.routes[("GET", "/backlog/workplaces/demo/items")] = (
        200,
        {"items": [{"item_id": ITEM_ID, "key": "one"}], "next_cursor": None},
    )
    server.routes[("GET", "/backlog/status")] = (
        200,
        {"mode": "effective", "attempts": "effective", "agents": "effective"},
    )
    try:
        yield server
    finally:
        server.close()


def run(coroutine):
    return asyncio.run(coroutine)


@pytest.mark.parametrize(
    "kind",
    [
        "approve",
        "accept",
        "cancel",
        "set_weight",
        "observe_source",
        "observe_attempt",
        "close_attempt",
        "start",
        "bind_conductor",
        "clear_conductor",
        "done",
    ],
)
def test_a_disallowed_kind_is_refused_before_any_http(stub, kind):
    from cli_agent_orchestrator.mcp_server import backlog_tools

    result = run(backlog_tools.backlog_request("demo", kind, "one"))
    assert result["ok"] is False
    assert "kind" in result["error"]
    assert stub.calls == []


def test_an_allowed_kind_posts_only_its_fields_with_caller_and_key(stub):
    from cli_agent_orchestrator.mcp_server import backlog_tools

    stub.routes[("POST", "/backlog/workplaces/demo/requests")] = (
        202,
        {"request_id": "cd" * 32, "status": "pending"},
    )
    result = run(
        backlog_tools.backlog_request(
            "demo", "hold", "one", who="user", on="none", ask="Need you", request_key="retry-1"
        )
    )
    assert result == {"ok": True, "request": {"request_id": "cd" * 32, "status": "pending"}}
    status, call = stub.calls
    assert status["path"] == "/backlog/status"
    assert call["method"] == "POST"
    assert call["query"] == {"caller_id": [CALLER]}
    assert call["headers"]["idempotency-key"] == "retry-1"
    assert call["body"] == {
        "kind": "hold",
        "key": "one",
        "who": "user",
        "on": "none",
        "ask": "Need you",
    }


def test_without_a_request_key_each_call_gets_a_new_random_key(stub):
    from cli_agent_orchestrator.mcp_server import backlog_tools

    stub.routes[("POST", "/backlog/workplaces/demo/requests")] = (202, {"status": "pending"})
    for _ in range(2):
        run(backlog_tools.backlog_request("demo", "propose", "idea", title="Idea"))
    keys = [call["headers"]["idempotency-key"] for call in stub.calls if call["method"] == "POST"]
    assert len(set(keys)) == 2
    assert all(16 <= len(key) <= 128 for key in keys)


def test_a_server_refusal_uses_the_task_error_shape(stub):
    from cli_agent_orchestrator.mcp_server import backlog_tools

    stub.routes[("POST", "/backlog/workplaces/demo/requests")] = (
        403,
        {"detail": "kind not allowed for this agent"},
    )
    result = run(backlog_tools.backlog_request("demo", "add", "one", title="One"))
    assert result == {
        "ok": False,
        "error": "kind not allowed for this agent",
        "status_code": 403,
    }


def test_no_caller_terminal_or_a_bad_workplace_is_refused_before_http(stub, monkeypatch):
    from cli_agent_orchestrator.mcp_server import backlog_tools

    for slug in ("../x", "Demo", "", "a" * 65):
        result = run(backlog_tools.backlog_list(slug))
        assert result["ok"] is False, slug
    monkeypatch.delenv("CAO_TERMINAL_ID")
    for call in (
        backlog_tools.backlog_list("demo"),
        backlog_tools.backlog_get("demo", "one"),
        backlog_tools.backlog_request("demo", "propose", "one", title="One"),
        backlog_tools.backlog_start("demo", "one", "brief"),
    ):
        assert run(call) == {"ok": False, "error": "caller terminal required"}
    assert stub.calls == []


def test_backlog_list_reads_a_page_of_100(stub):
    from cli_agent_orchestrator.mcp_server import backlog_tools

    stub.routes[("GET", "/backlog/workplaces/demo/items")] = (
        200,
        {"items": [{"item_id": ITEM_ID, "key": "one"}], "next_cursor": "one"},
    )
    result = run(backlog_tools.backlog_list("demo", after="zeta"))
    # Flat: the page's items and the cursor for the next one.
    assert result == {
        "ok": True,
        "items": [{"item_id": ITEM_ID, "key": "one"}],
        "next_cursor": "one",
    }
    (call,) = stub.calls
    assert call["path"] == "/backlog/workplaces/demo/items"
    assert call["query"] == {
        "state": ["ready"],
        "after": ["zeta"],
        "limit": ["100"],
        "caller_id": [CALLER],
    }


@pytest.mark.parametrize("body", [[{"item_id": ITEM_ID}], "items", 7, None, {"items": {"a": 1}}])
def test_a_body_that_is_not_the_expected_object_is_the_task_error_shape(stub, body):
    from cli_agent_orchestrator.mcp_server import backlog_tools

    invalid = {"ok": False, "error": "invalid backlog response", "status_code": 200}
    stub.routes[("GET", "/backlog/workplaces/demo/items")] = (200, body)
    assert run(backlog_tools.backlog_list("demo")) == invalid
    assert run(backlog_tools.backlog_get("demo", "one")) == invalid
    assert run(backlog_tools.backlog_start("demo", "one", "brief")) == invalid
    # Each stopped at the key lookup: nothing was posted.
    assert {call["method"] for call in stub.calls} == {"GET"}


@pytest.mark.parametrize("body", [["started"], "started", 7])
def test_backlog_start_with_a_success_body_that_is_not_an_object_is_an_error(stub, body):
    from cli_agent_orchestrator.mcp_server import backlog_tools

    stub.routes[("POST", f"/backlog/workplaces/demo/items/{ITEM_ID}/start")] = (201, body)
    result = run(backlog_tools.backlog_start("demo", "one", "brief"))
    assert result == {"ok": False, "error": "invalid backlog response", "status_code": 201}


def test_backlog_get_finds_the_key_then_shows_the_item(stub):
    from cli_agent_orchestrator.mcp_server import backlog_tools

    stub.routes[("GET", f"/backlog/workplaces/demo/items/{ITEM_ID}")] = (
        200,
        {"item_id": ITEM_ID, "key": "one", "attempt": {"attempt_id": ATTEMPT_ID}},
    )
    result = run(backlog_tools.backlog_get("demo", "one"))
    assert result == {
        "ok": True,
        "item": {"item_id": ITEM_ID, "key": "one", "attempt": {"attempt_id": ATTEMPT_ID}},
    }
    assert [call["query"].get("key") for call in stub.calls] == [["one"], None]


def test_backlog_get_of_an_unknown_key_is_404(stub):
    from cli_agent_orchestrator.mcp_server import backlog_tools

    stub.routes[("GET", "/backlog/workplaces/demo/items")] = (200, {"items": []})
    result = run(backlog_tools.backlog_get("demo", "absent"))
    assert result == {"ok": False, "error": "backlog item not found", "status_code": 404}
    assert len(stub.calls) == 1


def test_backlog_start_round_trip_returns_the_task_and_the_next_step(stub):
    from cli_agent_orchestrator.mcp_server import backlog_tools

    stub.routes[("POST", f"/backlog/workplaces/demo/items/{ITEM_ID}/start")] = (
        201,
        {
            "attempt_id": ATTEMPT_ID,
            "request_id": ATTEMPT_ID,
            "task_id": TASK_ID,
            "status": "reserved",
            "reserved_until": 1,
            "next": f"assign(task_id={TASK_ID})",
        },
    )
    result = run(
        backlog_tools.backlog_start("demo", "one", "Write the file", request_key="start-1")
    )
    assert result["ok"] is True
    assert result["task_id"] == TASK_ID
    assert result["next"] == f"assign(task_id={TASK_ID})"
    assert result["attempt"]["attempt_id"] == ATTEMPT_ID
    lookup, post = stub.calls
    assert lookup["query"]["key"] == ["one"]
    assert post["query"] == {"caller_id": [CALLER]}
    assert post["headers"]["idempotency-key"] == "start-1"
    assert post["body"] == {"expected_output": "Write the file"}


def test_backlog_start_attempt_live_returns_the_live_attempt_for_recovery(stub):
    from cli_agent_orchestrator.mcp_server import backlog_tools

    stub.routes[("POST", f"/backlog/workplaces/demo/items/{ITEM_ID}/start")] = (
        409,
        {
            "reason": "attempt_live",
            "detail": "start refused",
            "request_id": "ef" * 32,
            "attempt": {"attempt_id": ATTEMPT_ID, "status": "reserved", "task_id": TASK_ID},
        },
    )
    result = run(backlog_tools.backlog_start("demo", "one", "Write the file"))
    assert result["ok"] is False
    assert result["status_code"] == 409
    assert result["reason"] == "attempt_live"
    assert result["attempt_id"] == ATTEMPT_ID
    assert result["task_id"] == TASK_ID
    assert "backlog_get" in result["advice"]


def test_backlog_start_other_refusals_keep_their_reason(stub):
    from cli_agent_orchestrator.mcp_server import backlog_tools

    stub.routes[("POST", f"/backlog/workplaces/demo/items/{ITEM_ID}/start")] = (
        403,
        {"detail": "conductor required"},
    )
    result = run(backlog_tools.backlog_start("demo", "one", "Write the file"))
    assert result == {"ok": False, "error": "conductor required", "status_code": 403}


def test_an_unreachable_server_is_an_error_not_a_raise(monkeypatch):
    from cli_agent_orchestrator.mcp_server import backlog_tools

    monkeypatch.setattr(backlog_tools, "API_BASE_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("CAO_TERMINAL_ID", CALLER)
    result = run(backlog_tools.backlog_list("demo"))
    assert result == {"ok": False, "error": "backlog unavailable"}


@pytest.mark.parametrize(
    "status_body",
    [
        {"mode": "effective", "attempts": "effective"},
        {"mode": "diagnostic", "reason": "tasks_required"},
        {"mode": "effective", "attempts": "effective", "agents": "off"},
    ],
    ids=["agents-absent", "diagnostic", "agents-other"],
)
def test_a_server_that_ignores_caller_id_gets_no_agent_request(stub, status_body):
    """With attempts on but the flag off on the server, caller_id is ignored there.

    Posting anyway would record the agent's request as the local operator's own.
    """
    from cli_agent_orchestrator.mcp_server import backlog_tools

    stub.routes[("GET", "/backlog/status")] = (200, status_body)
    result = run(backlog_tools.backlog_request("demo", "propose", "idea", title="Idea"))
    assert result["ok"] is False
    assert "agent requests are off" in result["error"]
    assert [call["method"] for call in stub.calls] == ["GET"]
