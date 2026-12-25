"""The plugin RPC methods (``plugin.cao-shelf.<name>``) the page calls on each connected machine.

Each method must make the same shelf-core call as its REST route (``test_hermes_api.py``), with
the same checks, and answer a refusal with the error envelope instead of raising.
"""

from __future__ import annotations

import importlib.util
import json
import socket
import sys
import types
from pathlib import Path

import pytest

HERMES = Path(__file__).resolve().parents[1]
DASHBOARD = HERMES / "dashboard"
sys.path.insert(0, str(DASHBOARD))

import plugin_api  # noqa: E402
import plugin_rpc  # noqa: E402

METHODS = {
    "shelf",
    "profiles",
    "history",
    "history.rows",
    "history.all",
    "prompt",
    "ask",
    "answer",
    "start",
    "stop.plan",
    "stop.execute",
}
TID = "abcd1234"


@pytest.fixture
def closed_cao_url():
    """A loopback port this test holds bound but not listening, so connecting to it is refused."""
    holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    holder.bind(("127.0.0.1", 0))
    try:
        yield f"http://127.0.0.1:{holder.getsockname()[1]}"
    finally:
        holder.close()


@pytest.fixture
def rpc(tmp_path, monkeypatch, closed_cao_url):
    monkeypatch.setenv("CAO_SHELF_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CAO_SHELF_CAO_URL", closed_cao_url)
    monkeypatch.delenv("KIROCREW_SPAWNED", raising=False)
    plugin_api.reset_runtime_for_tests()
    yield plugin_rpc.methods(plugin_api)
    plugin_api.reset_runtime_for_tests()


class _Recorder:
    """One part of the runtime tuple; each method records its name and arguments."""

    def __init__(self, part, calls):
        self._part = part
        self._calls = calls

    def __getattr__(self, method):
        def call(*args):
            self._calls.append((self._part, method, args))
            return {"part": self._part, "method": method}

        return call


@pytest.fixture
def recorded(rpc, monkeypatch):
    calls = []
    parts = tuple(_Recorder(part, calls) for part in ("config", "ledger", "poller", "actions"))
    monkeypatch.setattr(plugin_api, "runtime", lambda: parts)
    return calls


@pytest.fixture
def no_runtime(rpc, monkeypatch):
    """Fails the test if a method builds the runtime."""

    def refuse():
        raise AssertionError("the runtime was built")

    monkeypatch.setattr(plugin_api, "runtime", refuse)


# ------------------------------------------------------------------------------------ the plugin
def _load_plugin_package():
    """Import apps/cao-shelf/hermes the way Hermes imports a directory plugin: as
    ``<namespace>.<slug>`` under an empty namespace package (hermes_cli/plugins_loader.py)."""
    parent = types.ModuleType("hermes_plugins_test")
    parent.__path__ = []
    sys.modules["hermes_plugins_test"] = parent
    name = "hermes_plugins_test.cao_shelf"
    spec = importlib.util.spec_from_file_location(
        name, HERMES / "__init__.py", submodule_search_locations=[str(HERMES)]
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class _Ctx:
    def __init__(self):
        self.methods = {}

    def register_rpc(self, name, handler):
        assert name not in self.methods
        self.methods[name] = handler


def test_the_plugin_serves_each_method_and_shares_the_runtime_table(rpc):
    package = _load_plugin_package()
    try:
        ctx = _Ctx()
        package.register(ctx)
        assert set(ctx.methods) == METHODS
        # the package's own copy of plugin_api reads the table the dashboard copy reads
        copy = sys.modules["hermes_plugins_test.cao_shelf.dashboard.plugin_api"]
        assert copy is not plugin_api
        assert copy._built is plugin_api._built
        assert copy._lock is plugin_api._lock
        body = ctx.methods["shelf"]({}, session_id=None)
        assert body["cao"]["reachable"] is False
        assert len(plugin_api._built) == 1  # the RPC call built the runtime both copies see
    finally:
        for key in [k for k in sys.modules if k.startswith("hermes_plugins_test")]:
            del sys.modules[key]


def test_a_hermes_without_plugin_rpc_gets_no_methods():
    package = _load_plugin_package()
    try:
        assert package.register(object()) is None
        assert "hermes_plugins_test.cao_shelf.dashboard.plugin_api" not in sys.modules
    finally:
        for key in [k for k in sys.modules if k.startswith("hermes_plugins_test")]:
            del sys.modules[key]


# ------------------------------------------------------------------------- the same shelf-core call
@pytest.mark.parametrize(
    ("method", "params", "expected"),
    [
        ("shelf", {}, ("poller", "shelf", (None,))),
        ("shelf", {"since": 7}, ("poller", "shelf", (7,))),
        ("shelf", {"since": "7"}, ("poller", "shelf", (7,))),
        ("profiles", {}, ("actions", "profiles", ())),
        ("history", {"name": "payments-fix"}, ("poller", "history", ("payments-fix",))),
        (
            "history.rows",
            {"name": "payments-fix", "terminal_id": TID},
            ("poller", "history_rows", ("payments-fix", TID)),
        ),
        ("history.all", {}, ("poller", "history_all", ())),
        ("prompt", {"terminal_id": TID}, ("actions", "prompt", (TID,))),
        (
            "ask",
            {"name": "payments-fix", "body": {"k": "v"}},
            ("actions", "ask", ("payments-fix", {"k": "v"})),
        ),
        (
            "answer",
            {"terminal_id": TID, "body": {"k": "v"}},
            ("actions", "answer", (TID, {"k": "v"})),
        ),
        ("start", {"body": {"k": "v"}}, ("actions", "start", ({"k": "v"},))),
        ("stop.plan", {"body": {"k": "v"}}, ("actions", "stop_plan", ({"k": "v"},))),
        ("stop.execute", {"body": {"k": "v"}}, ("actions", "stop_execute", ({"k": "v"},))),
    ],
)
def test_each_method_asks_the_same_part_of_the_runtime_as_its_route(
    rpc, recorded, method, params, expected
):
    result = rpc[method](params, session_id=None)
    assert recorded == [expected]
    assert result == {"part": expected[0], "method": expected[1]}


def test_the_profile_the_desktop_adds_is_ignored_and_the_body_stays_nested(rpc, recorded):
    # host.requestProfile can add `profile` (the Hermes profile) beside the page's own keys
    rpc["start"](
        {"profile": "default", "body": {"agent_profile": "dev", "working_directory": "/w"}},
        session_id=None,
    )
    assert recorded == [
        ("actions", "start", ({"agent_profile": "dev", "working_directory": "/w"},))
    ]


def test_a_write_without_a_body_sends_an_empty_object(rpc, recorded):
    rpc["stop.plan"]({}, session_id=None)
    assert recorded == [("actions", "stop_plan", ({},))]


# ------------------------------------------------------------------------- refused before the runtime
@pytest.mark.parametrize("name", [None, "", "../etc", "a b", 5, "x" * 200])
@pytest.mark.parametrize("method", ["history", "history.rows", "ask"])
def test_a_bad_session_name_is_refused_before_the_runtime(rpc, no_runtime, method, name):
    result = rpc[method]({"name": name, "terminal_id": TID, "body": {}}, session_id=None)
    assert result["status"] == 400
    assert result["error"]["code"] == "invalid_request"
    assert result["error"]["message"] == "invalid session name"


@pytest.mark.parametrize("terminal_id", [None, "", "ABCD1234", "abcd123", "../abcd12", 7])
@pytest.mark.parametrize("method", ["prompt", "answer", "history.rows"])
def test_a_bad_terminal_id_is_refused_before_the_runtime(rpc, no_runtime, method, terminal_id):
    result = rpc[method](
        {"name": "payments-fix", "terminal_id": terminal_id, "body": {}}, session_id=None
    )
    assert result["status"] == 400
    assert result["error"]["code"] == "invalid_request"
    assert result["error"]["message"] == "invalid terminal id"


@pytest.mark.parametrize("since", [True, -1, 1.5, "no", "\u00b2", "1" * 13, [], {}])
def test_since_must_be_a_revision_number(rpc, no_runtime, since):
    result = rpc["shelf"]({"since": since}, session_id=None)
    assert result["status"] == 400
    assert result["error"]["code"] == "invalid_request"


@pytest.mark.parametrize("body", [None, [], "text", 3])
@pytest.mark.parametrize("method", ["start", "stop.plan", "stop.execute"])
def test_a_body_that_is_not_an_object_is_refused(rpc, no_runtime, method, body):
    result = rpc[method]({"body": body}, session_id=None)
    assert result["status"] == 400
    assert result["error"]["message"] == "the body must be a JSON object"


def test_a_body_over_64_kib_is_refused(rpc, no_runtime):
    result = rpc["ask"](
        {"name": "payments-fix", "body": {"message": "x" * (64 * 1024)}}, session_id=None
    )
    assert result["status"] == 413
    assert result["error"]["code"] == "invalid_request"


def test_a_lone_surrogate_is_measured_not_a_500(rpc, no_runtime):
    # json.loads turns a "\ud800" escape into a lone surrogate, which strict UTF-8 cannot encode
    lone = json.loads('"a\\ud800b"')
    result = rpc["ask"](
        {"name": "payments-fix", "body": {"message": lone * (32 * 1024)}}, session_id=None
    )
    assert result["status"] == 413
    assert result["error"]["code"] == "invalid_request"


def test_a_lone_surrogate_gets_the_answer_the_rest_route_gives(rpc, tmp_path):
    """The RPC door passes the body on as the route does; it does not fail while measuring it."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    raw = '{"message": "a\\ud800b", "conductor_id": "%s"}' % TID
    app = FastAPI()
    app.include_router(plugin_api.router)
    with TestClient(app) as client:
        rest = client.post(
            "/sessions/payments-fix/ask", content=raw, headers={"content-type": "application/json"}
        )
    sent = rpc["ask"]({"name": "payments-fix", "body": json.loads(raw)}, session_id=None)
    assert rest.status_code == 502  # CAO is down here: the call got past the body checks
    assert {"status": sent.pop("status"), **sent} == {"status": rest.status_code, **rest.json()}


def test_params_that_are_not_an_object_are_refused(rpc, no_runtime):
    result = rpc["shelf"](["since"], session_id=None)
    assert result["status"] == 400
    assert result["error"]["code"] == "invalid_request"


def test_an_unexpected_error_keeps_the_envelope_and_logs_the_method(rpc, monkeypatch, caplog):
    class Broken:
        def ask(self, name, body):
            raise KeyError("boom")

    monkeypatch.setattr(plugin_api, "runtime", lambda: (None, None, None, Broken()))
    with caplog.at_level("ERROR", logger=plugin_api.log.name):
        result = rpc["ask"]({"name": "payments-fix", "body": {}}, session_id=None)
    assert result == {
        "status": 500,
        "error": {"code": "internal", "message": "internal error", "retryable": False},
    }
    assert "unhandled KeyError in plugin.cao-shelf.ask" in caplog.text
    assert "boom" not in caplog.text


# ---------------------------------------------------------------------------------------- CAO down
def test_shelf_reports_cao_down_without_inventing_sessions(rpc):
    body = rpc["shelf"]({}, session_id=None)
    json.dumps(body, allow_nan=False)  # the gateway sends the result as strict JSON
    assert body["cao"]["reachable"] is False
    assert body["cao"]["error"]["code"] in {"cao_unreachable", "cao_timeout"}
    assert body["sessions"] == []


@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("profiles", {}),
        (
            "start",
            {
                "body": {
                    "idempotency_key": "k" * 16,
                    "agent_profile": "dev",
                    "working_directory": "/tmp",
                }
            },
        ),
        ("prompt", {"terminal_id": TID}),
    ],
)
def test_cao_down_is_a_retryable_envelope_not_a_raise(rpc, method, params):
    result = rpc[method](params, session_id=None)
    json.dumps(result, allow_nan=False)
    assert result["status"] in {502, 504}
    assert result["error"]["code"] in {"cao_unreachable", "cao_timeout"}
    assert result["error"]["retryable"] is True


# ------------------------------------------------------------------------------- page deadlines
def test_the_page_deadlines_use_the_backend_limits():
    """ui/src/rpc.ts sets each write's deadline from these shelf-core limits (cao.py, actions.py).
    A change here must change the page's deadlines too, or the page gives up before the backend."""
    import re

    from cao_shelf import actions, cao

    source = (HERMES / "ui" / "src" / "rpc.ts").read_text(encoding="utf-8")

    def page(name):
        found = re.search(rf"^export const {name} = (\d+)$", source, re.M)
        assert found, name
        return int(found.group(1))

    assert page("CAO_CONNECT_S") == cao.CONNECT_TIMEOUT
    assert page("CAO_READ_S") == cao.READ_TIMEOUT
    assert page("CAO_START_READ_S") == actions.START_READ_TIMEOUT
    assert page("MAX_STOP_TARGETS") == actions.MAX_STOP_TARGETS
