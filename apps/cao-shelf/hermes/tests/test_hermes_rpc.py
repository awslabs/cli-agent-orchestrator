"""The plugin RPC methods (``plugin.cao-shelf.<name>``) the page calls on each connected machine.

Each method must make the same shelf-core call as its REST route (``test_hermes_api.py``), with
the same checks, and answer a refusal with the error envelope instead of raising.
"""

from __future__ import annotations

import importlib.util
import json
import socket
import sys
import time
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

HERMES = Path(__file__).resolve().parents[1]
DASHBOARD = HERMES / "dashboard"
sys.path.insert(0, str(DASHBOARD))

import plugin_api  # noqa: E402
import plugin_rpc  # noqa: E402

METHODS = {
    "shelf",
    "profiles",
    "profiles.start_timeout",
    "history",
    "history.rows",
    "history.all",
    "prompt",
    "ask",
    "answer",
    "start",
    "start.result",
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


HOST_ENV = "HERMES_PLUGIN_HOST_PROCESS"


ROOT = Path("/home/u/.hermes")


class _Hermes:
    """The Hermes signals the RPC door reads to tell whether this process owns the profile's shelf:
    ``hermes_cli.plugin_isolation.HOST_PROCESS_ENV`` (set to "1" inside a plugin host) and
    ``hermes_cli.web_server_plugin_profiles.secondary_profile_home()`` (the REST rule: None for the
    profile whose REST routes this process runs). Default: the launch profile, in-process. And the
    profile home the call is served in (``hermes_constants.get_hermes_home()``, the scope's override
    else the process's), named as Hermes names it (``profile_layout_name``, as at Hermes
    5abc6e4a31: ``<root>/profiles/<name>`` is ``<name>``, else None for the root). Default: the root
    home, the ``default`` profile."""

    def __init__(self, monkeypatch):
        self.secondary = None
        self.asked = 0
        self.home = ROOT
        package = types.ModuleType("hermes_cli")
        package.__path__ = []
        self.isolation = types.ModuleType("hermes_cli.plugin_isolation")
        self.isolation.HOST_PROCESS_ENV = HOST_ENV
        self.profiles = types.ModuleType("hermes_cli.web_server_plugin_profiles")
        self.profiles.secondary_profile_home = self._secondary_profile_home
        self.constants = types.ModuleType("hermes_constants")
        self.constants.get_hermes_home = lambda: self.home
        self.constants.profile_layout_name = lambda home: (
            home.name if home.parent.name == "profiles" else None
        )
        for module in (package, self.isolation, self.profiles, self.constants):
            monkeypatch.setitem(sys.modules, module.__name__, module)
        monkeypatch.delenv(HOST_ENV, raising=False)

    def _secondary_profile_home(self):
        self.asked += 1
        if isinstance(self.secondary, BaseException):
            raise self.secondary
        return self.secondary


@pytest.fixture
def hermes(monkeypatch):
    plugin_api._runtimes.WARNED.clear()
    yield _Hermes(monkeypatch)
    plugin_api._runtimes.WARNED.clear()


WRITES = {"ask", "answer", "start", "stop.plan", "stop.execute"}


@pytest.fixture
def raw(tmp_path, monkeypatch, closed_cao_url, hermes):
    """The handlers as Hermes calls them."""
    monkeypatch.setenv("CAO_SHELF_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CAO_SHELF_CAO_URL", closed_cao_url)
    monkeypatch.delenv("KIROCREW_SPAWNED", raising=False)
    plugin_api.reset_runtime_for_tests()
    yield plugin_rpc.methods(plugin_api)
    plugin_api.reset_runtime_for_tests()


def in_time(seconds=60.0):
    """An ``expires_at`` for a write: this backend's clock now plus ``seconds``, in ms."""
    return int((time.time() + seconds) * 1000)


def start_deadline_ms():
    """The page's deadline of an RPC Start (``rpc.ts`` ``startRpcTimeoutMs``) on these fake CAOs:
    their /health says no ``start_allowance_seconds``, so the Start waits the fallback allowance
    plus the setup margin (#2048, ``start_wait_from_cao``); the page adds the connect and 15 s."""
    from cao_shelf import actions, cao

    wait = actions.FALLBACK_START_ALLOWANCE + actions.START_SETUP_MARGIN
    return int((cao.CONNECT_TIMEOUT + wait) * 1000 + 15000)


def write_time(name):
    """A write's ``expires_at`` a minute from now; a Start's, its page deadline from now."""
    return in_time(start_deadline_ms() / 1000 if name == "start" else 60.0)


@pytest.fixture
def rpc(raw):
    """The handlers as the page calls them on a route of the profile the gateway serves (the
    default): each call names that profile (``expect_profile``), each write the time the page
    stops waiting for it (``expires_at``, a minute from now), and each answer must name the profile
    (``served_profile``) and the backend's clock (``served_at``), which are then dropped so a test
    compares the route's own JSON."""

    def door(name, handler):
        def call(params, **kwargs):
            sent = params
            if isinstance(params, dict):
                sent = {"expect_profile": "default", **params}
                if name in WRITES:
                    sent = {"expires_at": write_time(name), **sent}
            before = int(time.time() * 1000)
            result = handler(sent, **kwargs)
            assert result.pop("served_profile") == "default"
            served_at = result.pop("served_at")
            assert isinstance(served_at, int) and before <= served_at <= time.time() * 1000
            return result

        return call

    return {name: door(name, handler) for name, handler in raw.items()}


DEADLINE = "<a monotonic deadline>"


class _Recorder:
    """One part of the runtime tuple; each method records its name and arguments."""

    def __init__(self, part, calls):
        self._part = part
        self._calls = calls

    def __getattr__(self, method):
        def call(*args, **kwargs):
            if isinstance(kwargs.get("expiry"), float):
                kwargs["expiry"] = DEADLINE  # a monotonic time: compared by kind
            self._calls.append((self._part, method, args, *([kwargs] if kwargs else [])))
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
        assert copy._runtimes is plugin_api._runtimes  # one table, one lock, one owner lock each
        body = ctx.methods["shelf"]({}, session_id=None)
        assert body["cao"]["reachable"] is False
        assert (
            len(plugin_api._runtimes.RUNTIMES) == 1
        )  # the RPC call built the runtime both copies see
    finally:
        for key in [k for k in sys.modules if k.startswith("hermes_plugins_test")]:
            del sys.modules[key]


def test_the_runtime_table_is_one_module_a_remount_keeps(rpc):
    """F1 (round 15): the table and the owner lock are in ``dashboard/runtimes.py``, loaded once per
    process under a name Hermes does not drop when it remounts the API (``api_module_names``: the
    ``hermes_dashboard_plugin_cao-shelf*`` modules from the dashboard folder)."""
    shared = sys.modules[plugin_api.RUNTIMES_MODULE]
    assert shared is plugin_api._runtimes
    assert Path(shared.__file__) == DASHBOARD / "runtimes.py"
    assert not plugin_api.RUNTIMES_MODULE.startswith("hermes_dashboard_plugin_cao-shelf")
    rpc["shelf"]({})
    # a remount: Hermes loads plugin_api.py again under its own module name
    name = "hermes_dashboard_plugin_cao-shelf"
    spec = importlib.util.spec_from_file_location(name, DASHBOARD / "plugin_api.py")
    again = importlib.util.module_from_spec(spec)
    sys.modules[name] = again
    try:
        spec.loader.exec_module(again)
        assert again._runtimes is shared and len(shared.RUNTIMES) == 1
    finally:
        del sys.modules[name]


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
        (
            # the Start wait of this machine's CAO, for the Start the page sends to this machine
            "profiles.start_timeout",
            {"name": "developer", "idempotency_key": "k" * 16},
            ("actions", "profile_start_timeout", ("developer", "k" * 16)),
        ),
        (
            "profiles.start_timeout",
            {"name": "developer"},
            ("actions", "profile_start_timeout", ("developer", None)),
        ),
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
            ("actions", "ask", ("payments-fix", {"k": "v"}), {"expiry": DEADLINE}),
        ),
        (
            # the RPC answer has a deadline (the page's), so its checks get the budget
            "answer",
            {"terminal_id": TID, "body": {"k": "v"}},
            ("actions", "answer", (TID, {"k": "v"}), {"within": 24.0, "expiry": DEADLINE}),
        ),
        ("start", {"body": {"k": "v"}}, ("actions", "start", ({"k": "v"},), {"expiry": DEADLINE})),
        (
            # pr-review F1 on 24d821ff: off the gateway's serial lane, answered at once
            "start",
            {"body": {"k": "v"}, "background": True},
            ("actions", "start_begin", ({"k": "v"},), {"expiry": DEADLINE}),
        ),
        (
            # only a JSON true asks for the background: anything else is the Start as before
            "start",
            {"body": {"k": "v"}, "background": "yes"},
            ("actions", "start", ({"k": "v"},), {"expiry": DEADLINE}),
        ),
        (
            "start.result",
            {"idempotency_key": "k" * 16},
            ("actions", "start_result", ("k" * 16,)),
        ),
        (
            "stop.plan",
            {"body": {"k": "v"}},
            ("actions", "stop_plan", ({"k": "v"},), {"expiry": DEADLINE}),
        ),
        (
            "stop.execute",
            {"body": {"k": "v"}},
            ("actions", "stop_execute", ({"k": "v"},), {"expiry": DEADLINE}),
        ),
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
        (
            "actions",
            "start",
            ({"agent_profile": "dev", "working_directory": "/w"},),
            {"expiry": DEADLINE},
        )
    ]


def test_a_write_without_a_body_sends_an_empty_object(rpc, recorded):
    rpc["stop.plan"]({}, session_id=None)
    assert recorded == [("actions", "stop_plan", ({},), {"expiry": DEADLINE})]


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


@pytest.mark.parametrize(
    ("params", "message"),
    [
        ({}, "agent_profile must be 1 to 200 characters"),
        ({"name": ""}, "agent_profile must be 1 to 200 characters"),
        ({"name": "x" * 201}, "agent_profile must be 1 to 200 characters"),
        ({"name": 5}, "agent_profile must be 1 to 200 characters"),
        ({"name": "dev\x07"}, "control characters are not allowed"),
        ({"name": "developer", "idempotency_key": "x"}, "idempotency_key is not valid"),
        ({"name": "developer", "idempotency_key": 7}, "idempotency_key is not valid"),
    ],
)
def test_a_bad_start_wait_lookup_is_refused_before_the_runtime(rpc, no_runtime, params, message):
    """pr-review F3 on ac663a69: ``profiles.start_timeout`` checks its name and key first, as the
    other methods do (``shelf-core/api-contract.md``, "Hermes plugin RPC methods")."""
    result = rpc["profiles.start_timeout"](params, session_id=None)
    assert result["status"] == 400
    assert result["error"]["code"] == "invalid_request"
    assert result["error"]["message"] == message


def test_the_start_wait_route_refuses_a_bad_key_before_the_runtime(no_runtime):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(plugin_api.router)
    with TestClient(app) as client:
        rest = client.get("/profiles/developer/start-timeout?idempotency_key=x")
    assert rest.status_code == 400
    assert rest.json()["error"]["message"] == "idempotency_key is not valid"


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
        def ask(self, name, body, **kwargs):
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


# --------------------------------------------------------------------- one owner per profile directory
SECOND = Path("/home/u/.hermes/profiles/second")


@pytest.fixture
def watched(rpc, tmp_path, monkeypatch):
    """Records each runtime() call and lets it build for real, so a refused call that reached it
    would also create the data directory and start a poller."""
    data = tmp_path / "data"
    monkeypatch.setenv("CAO_SHELF_DATA_DIR", str(data))
    calls = []
    real = plugin_api.runtime

    def spy():
        calls.append(1)
        return real()

    monkeypatch.setattr(plugin_api, "runtime", spy)
    return SimpleNamespace(calls=calls, data=data)


def _refused(result, unknown=False):
    from cao_shelf.errors import RUNTIME_ELSEWHERE_MESSAGE

    # through the `rpc` fixture the profile and the clock are already checked and dropped; a raw
    # handler's too
    assert result.pop("served_profile", "default") == "default"
    assert isinstance(result.pop("served_at", 0), int)
    assert result == {
        "status": 409,
        "error": {
            "code": "runtime_elsewhere",
            "message": plugin_rpc.RUNTIME_UNKNOWN_MESSAGE if unknown else RUNTIME_ELSEWHERE_MESSAGE,
            "retryable": False,
        },
    }


def _nothing_built(watched):
    assert watched.calls == []
    assert not watched.data.exists()
    assert plugin_api._runtimes.RUNTIMES == {}


def test_launch_profile_in_process_serves(rpc, hermes, watched):
    body = rpc["shelf"]({}, session_id=None)
    assert body["cao"]["reachable"] is False
    assert watched.calls == [1]
    assert hermes.asked == 1


def test_launch_profile_in_its_plugin_host_serves(rpc, hermes, watched, monkeypatch):
    monkeypatch.setenv(HOST_ENV, "1")
    body = rpc["shelf"]({}, session_id=None)
    assert body["cao"]["reachable"] is False
    assert watched.calls == [1]


def test_secondary_profile_in_the_gateway_is_refused_before_the_runtime(rpc, hermes, watched):
    hermes.secondary = SECOND
    _refused(rpc["shelf"]({}, session_id=None))
    _nothing_built(watched)


def test_secondary_profile_in_its_plugin_host_serves(rpc, hermes, watched, monkeypatch):
    # inside a plugin host the host's profile is the one this process serves: the REST rule is
    # not even asked
    monkeypatch.setenv(HOST_ENV, "1")
    hermes.secondary = AssertionError("asked inside the plugin host")
    body = rpc["shelf"]({}, session_id=None)
    assert body["cao"]["reachable"] is False
    assert watched.calls == [1]
    assert hermes.asked == 0


@pytest.mark.parametrize("value", ["", "0", "true"])
def test_only_the_plugin_hosts_own_value_counts_as_the_plugin_host(
    rpc, hermes, watched, monkeypatch, value
):
    monkeypatch.setenv(HOST_ENV, value)
    hermes.secondary = SECOND
    _refused(rpc["shelf"]({}, session_id=None))
    _nothing_built(watched)


@pytest.mark.parametrize("method", sorted(METHODS))
def test_every_method_is_refused_first_on_a_secondary_profile_in_the_gateway(
    rpc, hermes, watched, method
):
    hermes.secondary = SECOND
    # a bad name, terminal id and body: the refusal comes before any check of the call
    _refused(rpc[method]({"name": "../x", "terminal_id": "x", "body": []}, session_id=None))
    _nothing_built(watched)


def test_the_owner_is_checked_at_each_call_not_once(rpc, hermes, watched):
    """A gateway dispatches one profile's call in that profile's scope (session_controls.py
    _dispatch_scope), so the same handler can see another profile on the next call."""
    assert rpc["shelf"]({}, session_id=None)["cao"]["reachable"] is False
    hermes.secondary = SECOND
    _refused(rpc["profiles"]({}, session_id=None))
    assert watched.calls == [1]


def _drop_module(hermes, monkeypatch):
    monkeypatch.setitem(sys.modules, "hermes_cli.web_server_plugin_profiles", None)


def _drop_function(hermes, monkeypatch):
    del hermes.profiles.secondary_profile_home


def _drop_isolation(hermes, monkeypatch):
    monkeypatch.setitem(sys.modules, "hermes_cli.plugin_isolation", None)


def _drop_env_name(hermes, monkeypatch):
    del hermes.isolation.HOST_PROCESS_ENV


def _raises(hermes, monkeypatch):
    hermes.secondary = RuntimeError("scope not bound")


@pytest.mark.parametrize(
    ("break_hermes", "named"),
    [
        (_drop_module, "hermes_cli.web_server_plugin_profiles"),
        (_drop_function, "secondary_profile_home"),
        (_drop_isolation, "hermes_cli.plugin_isolation"),
        (_drop_env_name, "HOST_PROCESS_ENV"),
        (_raises, "scope not bound"),
    ],
)
def test_a_hermes_without_the_signals_is_refused_and_warned_once(
    rpc, hermes, watched, monkeypatch, caplog, break_hermes, named
):
    break_hermes(hermes, monkeypatch)
    with caplog.at_level("WARNING", logger=plugin_api.log.name):
        _refused(rpc["shelf"]({}, session_id=None), unknown=True)
        _refused(rpc["start"]({"body": {}}, session_id=None), unknown=True)
    _nothing_built(watched)
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1, caplog.text
    assert named in warnings[0].getMessage()
    assert "plugin.cao-shelf" in warnings[0].getMessage()


def test_the_warning_is_once_per_process_across_the_plugin_copies(
    rpc, hermes, watched, monkeypatch, caplog
):
    """Hermes loads the plugin package once per profile manager, so one process can hold several
    copies of plugin_rpc. The warning is logged once for the process, not once per copy."""
    _drop_function(hermes, monkeypatch)
    package = _load_plugin_package()
    try:
        ctx = _Ctx()
        package.register(ctx)
        copy = sys.modules["hermes_plugins_test.cao_shelf.dashboard.plugin_rpc"]
        assert copy is not plugin_rpc
        warned = lambda: len([r for r in caplog.records if r.levelname == "WARNING"])  # noqa: E731
        with caplog.at_level("WARNING"):
            _refused(rpc["shelf"]({}, session_id=None), unknown=True)
            assert warned() == 1, caplog.text
            _refused(ctx.methods["shelf"]({}, session_id=None), unknown=True)
            assert warned() == 1, caplog.text
    finally:
        for key in [k for k in sys.modules if k.startswith("hermes_plugins_test")]:
            del sys.modules[key]
    _nothing_built(watched)


def test_the_plugin_package_refuses_a_secondary_profile_in_the_gateway(rpc, hermes, watched):
    hermes.secondary = SECOND
    package = _load_plugin_package()
    try:
        ctx = _Ctx()
        package.register(ctx)
        _refused(ctx.methods["shelf"]({}, session_id=None))
    finally:
        for key in [k for k in sys.modules if k.startswith("hermes_plugins_test")]:
            del sys.modules[key]
    _nothing_built(watched)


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


# ----------------------------------------------------------------- a write CAO did not answer
def test_both_doors_give_result_unknown_for_an_ask_cao_got_but_did_not_answer(rpc, monkeypatch):
    """PR #2040 (Copilot 5058557026): the inbox post went out and CAO's answer did not come. Both
    doors run the same shelf-core ask, so both answer result_unknown with its text, not cao_timeout.
    """
    from cao_shelf import actions
    from cao_shelf.errors import ASK_UNKNOWN_MESSAGE, ShelfError
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    def no_answer(self, receiver_id, sender_id, message, **kwargs):
        raise ShelfError("cao_timeout", "CAO did not answer in time")  # read timeout: sent

    monkeypatch.setattr(
        actions.CaoWriter, "get_session", lambda self, name, **kw: {"terminals": [{"id": TID}]}
    )
    monkeypatch.setattr(
        actions.Actions, "_conductor_of", lambda self, writer, rows, within=None: TID
    )
    monkeypatch.setattr(actions.CaoWriter, "post_inbox_message", no_answer)
    body = {"message": "hi", "conductor_id": TID}
    app = FastAPI()
    app.include_router(plugin_api.router)
    with TestClient(app) as client:
        rest = client.post("/sessions/payments-fix/ask", json=body)
    sent = rpc["ask"]({"name": "payments-fix", "body": body}, session_id=None)
    assert rest.status_code == 502
    assert rest.json() == {
        "error": {"code": "result_unknown", "message": ASK_UNKNOWN_MESSAGE, "retryable": False}
    }
    assert {"status": sent.pop("status"), **sent} == {"status": rest.status_code, **rest.json()}


# ------------------------------------------------- the history calls: the routes of #2036 and these
@pytest.mark.parametrize(
    ("path", "method", "params"),
    [
        ("/history", "history.all", {}),
        ("/sessions/payments-fix/history", "history", {"name": "payments-fix"}),
        (
            f"/sessions/payments-fix/history/{TID}/rows",
            "history.rows",
            {"name": "payments-fix", "terminal_id": TID},
        ),
    ],
)
def test_both_doors_make_the_same_history_call(rpc, recorded, path, method, params):
    """The history routes came with phase 2b (#2036). Each RPC method asks the same part of the
    runtime with the same arguments as its route, and answers the same JSON."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(plugin_api.router)
    with TestClient(app) as client:
        rest = client.get(path)
    via_rest = list(recorded)
    recorded.clear()
    sent = rpc[method](params, session_id=None)
    assert rest.status_code == 200
    assert via_rest == recorded and len(recorded) == 1
    assert sent == rest.json()


@pytest.mark.parametrize(
    ("path", "params"),
    [
        (
            "/profiles/developer/start-timeout?idempotency_key=" + "k" * 16,
            {"name": "developer", "idempotency_key": "k" * 16},
        ),
        ("/profiles/developer/start-timeout", {"name": "developer"}),
    ],
)
def test_both_doors_make_the_same_start_wait_lookup(rpc, recorded, path, params):
    """#2048 on #2040's door: the page asks the machine it starts on for that machine's Start wait,
    over RPC as over REST. Each asks the runtime's actions the same thing and answers the same."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(plugin_api.router)
    with TestClient(app) as client:
        rest = client.get(path)
    via_rest = list(recorded)
    recorded.clear()
    sent = rpc["profiles.start_timeout"](params, session_id=None)
    assert rest.status_code == 200
    assert via_rest == recorded and len(recorded) == 1
    assert sent == rest.json()


def test_a_bad_start_wait_lookup_is_refused_the_same_way_by_both_doors(rpc, closed_cao_url):
    """A bad key is refused before CAO is asked, over RPC as over REST."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(plugin_api.router)
    with TestClient(app) as client:
        rest = client.get("/profiles/developer/start-timeout?idempotency_key=x")
    sent = rpc["profiles.start_timeout"]({"name": "developer", "idempotency_key": "x"})
    assert rest.status_code == 400 and rest.json()["error"]["code"] == "invalid_request"
    assert {"status": sent.pop("status"), **sent} == {"status": rest.status_code, **rest.json()}


@pytest.mark.parametrize(
    ("path", "method", "params"),
    [
        ("/sessions/a%20b/history", "history", {"name": "a b"}),
        (
            f"/sessions/a%20b/history/{TID}/rows",
            "history.rows",
            {"name": "a b", "terminal_id": TID},
        ),
        (
            "/sessions/payments-fix/history/ABCD1234/rows",
            "history.rows",
            {"name": "payments-fix", "terminal_id": "ABCD1234"},
        ),
    ],
)
def test_both_doors_refuse_a_bad_history_call_the_same_way(rpc, no_runtime, path, method, params):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(plugin_api.router)
    with TestClient(app) as client:
        rest = client.get(path)
    sent = rpc[method](params, session_id=None)
    assert rest.status_code == 400
    assert {"status": sent.pop("status"), **sent} == {"status": rest.status_code, **rest.json()}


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
    assert page("CAO_ASK_CHECK_S") == actions.ASK_CHECK_SECONDS
    assert page("CAO_ANSWER_CHECK_S") == actions.ANSWER_CHECK_SECONDS
    assert page("STOP_LOCK_WAIT_S") == actions.STOP_LOCK_WAIT_SECONDS


# ------------------------------------------- the profile the call ran in (Copilot 5063708307)
WORK = ROOT / "profiles" / "work"


def _wrong_profile(result, served):
    from cao_shelf.errors import WRONG_PROFILE_MESSAGE

    assert isinstance(result.pop("served_at"), int)
    assert result == {
        "status": 409,
        "error": {"code": "wrong_profile", "message": WRONG_PROFILE_MESSAGE, "retryable": False},
        "served_profile": served,
    }


@pytest.mark.parametrize("method", sorted(WRITES))
def test_a_gateway_launched_as_a_named_profile_runs_no_write_of_the_default_route(
    raw, hermes, watched, method
):
    """On a secondary URL connection Desktop sends the call without the route's profile, so a
    gateway launched as `work` would run the `default` route's write in `work`: refused, before
    the runtime is built and before any CAO call, and the answer names the profile it ran in."""
    hermes.home = WORK
    params = {"name": "payments-fix", "terminal_id": TID, "body": {}, "expect_profile": "default"}
    _wrong_profile(raw[method](params, session_id=None), "work")
    _nothing_built(watched)


def test_a_gateway_launched_as_a_named_profile_answers_a_read_and_names_its_profile(
    raw, hermes, watched
):
    """A read changes nothing, so it is answered; its answer names `work`, and the page shows the
    route as another profile (no actions)."""
    hermes.home = WORK
    body = raw["shelf"]({"expect_profile": "default"}, session_id=None)
    assert body["served_profile"] == "work"
    assert body["cao"]["reachable"] is False


@pytest.mark.parametrize("method", sorted(METHODS))
def test_every_answer_names_the_profile_it_was_served_in(raw, recorded, hermes, method):
    hermes.home = WORK
    params = {"name": "payments-fix", "terminal_id": TID, "body": {}, "expect_profile": "work"}
    params["expires_at"] = in_time()
    params["idempotency_key"] = "k" * 16
    result = raw[method](params, session_id=None)
    assert result["served_profile"] == "work"
    assert len(recorded) == 1, "a write for the served profile runs"


@pytest.mark.parametrize("expect", [None, "", 5, "work"])
@pytest.mark.parametrize("method", sorted(WRITES))
def test_a_write_that_names_no_profile_or_another_is_refused(
    raw, hermes, no_runtime, method, expect
):
    params = {"name": "payments-fix", "terminal_id": TID, "body": {}}
    if expect is not None:
        params["expect_profile"] = expect
    _wrong_profile(raw[method](params, session_id=None), "default")


def test_a_refusal_names_the_profile_too(raw, hermes, watched):
    hermes.home = WORK
    hermes.secondary = SECOND
    result = raw["start"]({"body": {}, "expect_profile": "work"}, session_id=None)
    assert result["error"]["code"] == "runtime_elsewhere"
    assert result["served_profile"] == "work"
    _nothing_built(watched)


def _no_constants(hermes, monkeypatch):
    monkeypatch.setitem(sys.modules, "hermes_constants", None)


def _home_raises(hermes, monkeypatch):
    def boom():
        raise RuntimeError("no home")

    hermes.constants.get_hermes_home = boom


@pytest.mark.parametrize("break_hermes", [_no_constants, _home_raises])
def test_a_hermes_that_cannot_tell_its_profile_runs_no_write(
    raw, hermes, watched, monkeypatch, caplog, break_hermes
):
    break_hermes(hermes, monkeypatch)
    with caplog.at_level("WARNING", logger=plugin_api.log.name):
        _wrong_profile(
            raw["start"]({"body": {}, "expect_profile": "default"}, session_id=None), None
        )
        read = raw["shelf"]({}, session_id=None)
    assert read["served_profile"] is None  # the page shows it as another profile
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1 and "profile" in warnings[0].getMessage(), caplog.text


# ------------------------------------------- one process per data directory (the owner lock, J2)
# another Hermes process (a standalone hermes dashboard beside this gateway) builds the CAO Shelf
# of the data directory argv[1] through its own REST door, and runs until its stdin closes
HOLDER = """
import os, sys
os.environ["CAO_SHELF_DATA_DIR"] = sys.argv[1]
os.environ["CAO_SHELF_CAO_URL"] = "http://127.0.0.1:9"
os.environ.pop("KIROCREW_SPAWNED", None)
sys.path.insert(0, sys.argv[2])
import plugin_api
sys.argv = ["hermes", "dashboard"]
plugin_api.runtime()
print(os.getpid(), flush=True)
sys.stdin.read()
"""


@pytest.fixture
def other_owner(watched):
    import subprocess

    proc = subprocess.Popen(
        [sys.executable, "-I", "-c", HOLDER, str(watched.data), str(DASHBOARD)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    pid = int(proc.stdout.readline())

    def leave():
        if proc.poll() is None:
            proc.stdin.close()
            proc.wait(10)

    yield SimpleNamespace(pid=pid, leave=leave)
    leave()


CALLS = {
    "shelf": {},
    "profiles": {},
    "profiles.start_timeout": {"name": "developer", "idempotency_key": "k" * 16},
    "history": {"name": "payments-fix"},
    "history.rows": {"name": "payments-fix", "terminal_id": TID},
    "history.all": {},
    "prompt": {"terminal_id": TID},
    "ask": {"name": "payments-fix", "body": {"message": "hi"}},
    "answer": {"terminal_id": TID, "body": {"answer": "1"}},
    "start": {"body": {}},
    "start.result": {"idempotency_key": "k" * 16},
    "stop.plan": {"body": {"scope": "stale"}},
    "stop.execute": {"body": {"plan_id": "p"}},
}


def _owned_elsewhere(result, pid):
    assert result["status"] == 409, result
    err = result["error"]
    assert err["code"] == "runtime_elsewhere" and err["retryable"] is False
    assert err["message"].startswith("Another process on this machine runs this CAO Shelf (pid ")
    assert f"(pid {pid}, hermes dashboard, since " in err["message"]


@pytest.mark.parametrize("method", sorted(METHODS))
def test_every_method_is_refused_while_another_process_owns_the_directory(
    rpc, hermes, watched, other_owner, method
):
    assert set(CALLS) == METHODS
    _owned_elsewhere(rpc[method](dict(CALLS[method]), session_id=None), other_owner.pid)
    assert sorted(p.name for p in watched.data.iterdir()) == ["owner.lock"]  # nothing was built
    assert plugin_api._runtimes.RUNTIMES == {}


def test_the_gateway_serves_once_the_other_process_has_exited(rpc, hermes, watched, other_owner):
    _owned_elsewhere(rpc["shelf"]({}, session_id=None), other_owner.pid)
    other_owner.leave()
    assert rpc["shelf"]({}, session_id=None)["cao"]["reachable"] is False  # asked again: served
    assert len(plugin_api._runtimes.RUNTIMES) == 1


def test_the_rest_door_is_refused_the_same_way(rpc, hermes, watched, other_owner):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(plugin_api.router, prefix="/api/plugins/cao-shelf")
    with TestClient(app) as client:
        for method, path in [("GET", "/shelf"), ("GET", "/config"), ("POST", "/sessions")]:
            response = client.request(method, f"/api/plugins/cao-shelf{path}", json={})
            assert response.status_code == 409, path
            _owned_elsewhere({"status": 409, **response.json()}, other_owner.pid)
        other_owner.leave()
        assert client.get("/api/plugins/cao-shelf/shelf").status_code == 200


@pytest.mark.parametrize(
    "argv, host, kind",
    [
        (["hermes", "gateway", "run"], "", "hermes gateway"),
        (["hermes", "dashboard"], "", "hermes dashboard"),
        (["hermes", "serve", "--isolated"], "1", "Hermes plugin host"),
        (["hermes", "--token=abc"], "", "Hermes"),
        # an option before the sub-command, with or without a value (pr-review F1 at a93f0af3)
        (["hermes", "--yolo", "gateway", "run"], "", "hermes gateway"),
        (["hermes", "--config", "/x/y.yaml", "dashboard"], "", "hermes dashboard"),
        (["hermes", "-p", "work", "gateway"], "", "hermes gateway"),
        (["hermes", "chat"], "", "Hermes"),
        (["hermes"], "", "Hermes"),
    ],
)
def test_the_lock_names_this_process_without_its_arguments(hermes, monkeypatch, argv, host, kind):
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setenv(HOST_ENV, host)
    assert plugin_api._process_kind() == kind


def test_a_hermes_without_the_plugin_host_name_still_names_this_process(monkeypatch):
    monkeypatch.setitem(sys.modules, "hermes_cli.plugin_isolation", None)
    monkeypatch.setattr(sys, "argv", ["hermes", "gateway"])
    assert plugin_api._process_kind() == "hermes gateway"


# --------------------------------------------- the time a write expires (round 10: 5064422085)
class _Cao:
    """A loopback CAO that records each call: the session, its terminal, a create, an inbox post."""

    def __init__(self):
        import http.server
        import threading

        calls = self.calls = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def _send(self, body):
                raw = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                calls.append(("GET", self.path))
                if self.path.startswith("/sessions/cao-payments-fix"):
                    when = "2026-12-27T10:00:00Z"
                    self._send({"terminals": [{"id": TID, "status": "idle", "last_active": when}]})
                elif self.path.startswith(f"/terminals/{TID}/inbox"):
                    self._send([])
                elif self.path.startswith(f"/terminals/{TID}"):
                    self._send({"id": TID, "status": "idle", "caller_id": None})
                elif self.path.startswith("/sessions"):
                    self._send([])
                elif self.path.endswith("/start-allowance"):
                    # a CAO of 2.8.0 or earlier (its /health has no allowance): no such route
                    self.send_error(404)
                else:
                    self._send({})

            def do_POST(self):
                calls.append(("POST", self.path.split("?")[0]))
                if self.path.startswith("/sessions"):
                    self._send({"id": "feed0001", "session_name": "cao-new-one"})
                else:
                    self._send({"message_id": 7})

            def log_message(self, *a):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def writes(self):
        return [c for c in self.calls if c[0] == "POST"]


@pytest.fixture
def cao(raw, monkeypatch):
    server = _Cao()
    monkeypatch.setenv("CAO_SHELF_CAO_URL", server.url)
    plugin_api.reset_runtime_for_tests()
    yield server
    plugin_api.reset_runtime_for_tests()
    server.server.shutdown()


START_BODY = {"idempotency_key": "k" * 16, "agent_profile": "dev", "working_directory": "/tmp"}
ASK_BODY = {"message": "status?", "conductor_id": TID}


class _Page:
    """The page's side (``ui/src/rpc.ts``): it keeps this backend's clock from the last answer
    (``served_at`` minus the midpoint of its send and its receive, on the page's own clock) and
    sends a write's ``expires_at`` in the backend's clock: its estimate of the backend's time now,
    plus its deadline, less half the round trip and a margin."""

    MARGIN_MS = 1000

    def __init__(self, raw, page_clock):
        self.raw = raw
        self.clock = page_clock
        self.offset = None
        self.rtt = None

    def call(self, method, params, deadline_ms=None):
        sent = self.clock()
        params = {"expect_profile": "default", **params}
        if deadline_ms is not None:
            est = sent + self.offset + deadline_ms - self.rtt / 2 - self.MARGIN_MS
            params["expires_at"] = int(est)
        result = self.raw[method](params, session_id=None)
        received = self.clock()
        self.offset = result["served_at"] - (sent + received) / 2
        self.rtt = received - sent
        return result


@pytest.mark.parametrize("skew_s", [-300.0, -90.0, 90.0, 300.0])
def test_a_backend_clock_minutes_off_the_pages_runs_a_write_in_time(raw, cao, monkeypatch, skew_s):
    """This backend's clock is minutes ahead of the page's or behind it: the page sends the time
    in the backend's clock, from its last answer, so the Start runs."""
    from cao_shelf import served

    real = served.wall
    monkeypatch.setattr(served, "wall", lambda: real() + skew_s)
    page = _Page(raw, lambda: time.time() * 1000)
    page.call("shelf", {})
    got = page.call("start", {"body": START_BODY}, deadline_ms=start_deadline_ms())
    assert "error" not in got, got
    assert cao.writes() == [("POST", "/sessions")]


@pytest.mark.parametrize("skew_s", [-300.0, 300.0])
@pytest.mark.parametrize(
    ("method", "params", "deadline_ms"),
    [
        ("start", {"body": START_BODY}, None),
        ("ask", {"name": "payments-fix", "body": ASK_BODY}, 63000),
    ],
)
def test_a_write_queued_past_its_expiry_sends_nothing_to_cao(
    raw, cao, monkeypatch, skew_s, method, params, deadline_ms
):
    """Copilot 5064422085: the write waited in the gateway's serial lane behind another call for
    longer than the page's deadline (the page said "not known" and gave up). When it runs, it is
    refused before any CAO call, whatever the skew between the two clocks."""
    from cao_shelf import served
    from cao_shelf.errors import REQUEST_EXPIRED_MESSAGE

    deadline_ms = start_deadline_ms() if deadline_ms is None else deadline_ms
    waited = {"s": 0.0}
    real = served.wall
    monkeypatch.setattr(served, "wall", lambda: real() + skew_s + waited["s"])
    page = _Page(raw, lambda: (time.time() + waited["s"]) * 1000)
    page.call("shelf", {})
    before = list(cao.calls)
    # the write is sent now; it runs only after the page's deadline (the lane was busy)
    sent = page.clock()
    params = {"expect_profile": "default", **params}
    params["expires_at"] = int(sent + page.offset + deadline_ms - page.rtt / 2 - page.MARGIN_MS)
    waited["s"] = deadline_ms / 1000 + 0.5
    got = raw[method](params, session_id=None)
    assert got["error"] == {
        "code": "request_expired",
        "message": REQUEST_EXPIRED_MESSAGE,
        "retryable": False,
    }
    assert got["status"] == 409
    assert [c for c in cao.calls if c not in before and c[0] == "POST"] == []
    assert cao.writes() == []


class _Suspend:
    """A system suspend of ``SECONDS`` at a moment the test picks. The clocks that count it jump
    by it: this backend's wall clock (``served.wall``) and its deadline clock (``served.monotonic``,
    ``CLOCK_BOOTTIME`` on Linux). ``time.monotonic`` (Linux ``CLOCK_MONOTONIC``) does not."""

    SECONDS = 600.0

    def __init__(self, monkeypatch):
        import threading

        from cao_shelf import cao as cao_module
        from cao_shelf import served

        self.slept = 0.0
        self.caller = threading.get_ident()  # the write's thread: not the poller's reads
        self.done = False
        monkeypatch.setattr(served, "wall", lambda: time.time() + self.slept)
        monkeypatch.setattr(served, "monotonic", lambda: time.monotonic() + self.slept)
        converted, connect = served.expiry_of, cao_module.socket.create_connection

        def expiry_of(expires_at):
            deadline = converted(expires_at)
            if self.at == "converted":
                self.sleep()
            return deadline

        def create_connection(*a, **kw):  # a CAO call has connected, and sent nothing yet
            sock = connect(*a, **kw)
            if self.at == "connected" and threading.get_ident() == self.caller:
                self.sleep()
            return sock

        monkeypatch.setattr(served, "expiry_of", expiry_of)
        monkeypatch.setattr(cao_module.socket, "create_connection", create_connection)
        self.at = None

    def sleep(self):
        if not self.done:
            self.done, self.slept = True, self.slept + self.SECONDS


@pytest.mark.parametrize("at", ["converted", "connected"])
@pytest.mark.parametrize(
    ("method", "params"),
    [("start", {"body": START_BODY}), ("ask", {"name": "payments-fix", "body": ASK_BODY})],
)
def test_a_write_whose_deadline_passed_in_a_system_suspend_sends_nothing(
    raw, cao, monkeypatch, at, method, params
):
    """Copilot 5071889853: the machine sleeps after the write's ``expires_at`` became a deadline
    (``converted``), or once its first CAO call has connected, before it sends (``connected``),
    for longer than the time it had left. ``time.monotonic`` does not count a suspend on Linux
    (nor on macOS), so on it the deadline would still be ahead after the resume. Every check of
    the write is on this host's one deadline clock, which counts it: nothing is sent."""
    from cao_shelf.errors import REQUEST_EXPIRED_MESSAGE

    suspend = _Suspend(monkeypatch)
    suspend.at = at
    sent = {"expect_profile": "default", "expires_at": write_time(method), **params}
    got = raw[method](sent, session_id=None)
    assert suspend.done, "no suspend happened"
    assert "error" in got, f"the write ran after the suspend: {got}"
    assert got["error"] == {
        "code": "request_expired",
        "message": REQUEST_EXPIRED_MESSAGE,
        "retryable": False,
    }
    assert cao.writes() == []
    assert [c for c in cao.calls if c[0] == "GET" and not c[1].startswith("/sessions?")] == []


@pytest.mark.parametrize(
    ("method", "params"),
    [("start", {"body": START_BODY}), ("ask", {"name": "payments-fix", "body": ASK_BODY})],
)
def test_a_write_in_time_runs_on_a_machine_that_slept_before(raw, cao, monkeypatch, method, params):
    """The machine slept for an hour before the write came: the deadline clock is that hour ahead of
    ``time.monotonic``. The expiry and every check of it are on the one clock, so a write in time
    runs."""
    from cao_shelf import served

    suspend = _Suspend(monkeypatch)
    suspend.slept = 3600.0
    # the page sends the time in this backend's clock (``served_at``)
    left = start_deadline_ms() / 1000 if method == "start" else 60
    expires_at = int((served.wall() + left) * 1000)
    sent = {"expect_profile": "default", "expires_at": expires_at, **params}
    got = raw[method](sent, session_id=None)
    assert "error" not in got, got
    assert len(cao.writes()) == 1


def test_a_rest_ask_whose_checks_end_in_a_system_suspend_posts_nothing(raw, cao, monkeypatch):
    """The REST ask has no expiry, but its checks have a 24 s budget (``write_bounds``) on the
    same deadline clock. The machine sleeps once its first read has connected: that read ends at
    the budget, and the post is not made."""
    from cao_shelf.actions import ASK_LATE_MESSAGE

    suspend = _Suspend(monkeypatch)
    suspend.at = "connected"
    with pytest.raises(plugin_api.ShelfError) as exc:
        plugin_api.runtime()[3].ask("payments-fix", ASK_BODY)  # the REST route's call
    assert suspend.done, "no suspend happened"
    assert exc.value.message == ASK_LATE_MESSAGE
    assert cao.writes() == []


# 10**400: a JSON integer no float can hold is 400, not 500 internal (Copilot 5065564122)
@pytest.mark.parametrize("value", [None, "soon", True, 10**400])
@pytest.mark.parametrize("method", sorted(WRITES))
def test_a_write_without_its_time_is_refused_before_the_runtime(raw, no_runtime, method, value):
    params = {"name": "payments-fix", "terminal_id": TID, "body": {}, "expect_profile": "default"}
    if value is not None:
        params["expires_at"] = value
    result = raw[method](params, session_id=None)
    assert result["status"] == 400 and result["error"]["code"] == "invalid_request"


@pytest.mark.parametrize("method", sorted(METHODS - WRITES))
def test_a_read_needs_no_time(rpc, recorded, method):
    params = {"name": "payments-fix", "terminal_id": TID, "idempotency_key": "k" * 16}
    rpc[method](params, session_id=None)
    assert len(recorded) == 1 and len(recorded[0]) == 3, "a read got an expiry"


def test_the_runtime_unknown_refusal_says_which_side_to_update() -> None:
    """pr-review F2: a Hermes without ``HOST_PROCESS_ENV`` or ``secondary_profile_home`` is older
    than the plugin, and a plugin update cannot add them; a newer Hermes may have renamed them.
    The machine's status line says which to update, as the guide's row does. Hermes only: the text
    is the Hermes host's, not shelf-core's, so Kiro Crew can never show it."""
    import cao_shelf.errors as shared

    message = plugin_rpc.RUNTIME_UNKNOWN_MESSAGE
    assert "older than the plugin, update Hermes on this machine" in message
    assert "newer, update the CAO Shelf plugin" in message
    assert not hasattr(shared, "RUNTIME_UNKNOWN_MESSAGE")
    # the page shows it whole as the status line: the schema's 300 at most
    assert len(message) <= 300
    assert shared.ShelfError("runtime_elsewhere", message).envelope()["error"]["message"] == message


# ------------------------------------- a Start off the gateway's serial lane (pr-review F1, 24d821ff)
@pytest.mark.parametrize("key", [None, "", "short", "k" * 65, "k" * 15 + "!", 7])
def test_a_bad_start_result_key_is_refused_before_the_runtime(rpc, no_runtime, key):
    params = {} if key is None else {"idempotency_key": key}
    got = rpc["start.result"](params, session_id=None)
    assert got["status"] == 400
    assert got["error"]["code"] == "invalid_request"


class _SlowCao(_Cao):
    """``_Cao`` whose ``POST /sessions`` answers only once the test opens ``gate``."""

    def __init__(self):
        import threading

        self.gate = threading.Event()
        self.creating = threading.Event()
        super().__init__()
        handler = self.server.RequestHandlerClass
        post = handler.do_POST
        gate, creating = self.gate, self.creating

        def do_POST(handler_self):
            if handler_self.path.startswith("/sessions"):
                creating.set()
                gate.wait(30)
            post(handler_self)

        handler.do_POST = do_POST


@pytest.fixture
def slow_cao(raw, monkeypatch):
    server = _SlowCao()
    monkeypatch.setenv("CAO_SHELF_CAO_URL", server.url)
    plugin_api.reset_runtime_for_tests()
    yield server
    server.gate.set()
    plugin_api.reset_runtime_for_tests()
    server.server.shutdown()


def _lane(page, method, params, deadline_ms=None):
    """One call on the gateway's serial lane (this test's one thread), and how long it took."""
    began = time.monotonic()
    got = page.call(method, params, deadline_ms)
    return got, time.monotonic() - began


def _final(page, key):
    deadline = time.monotonic() + 10
    while (result := page.call("start.result", key))["state"] == "running":
        assert time.monotonic() < deadline
        time.sleep(0.02)
    return result


def test_a_start_in_progress_does_not_hold_the_machines_other_calls(raw, slow_cao):
    """pr-review F1 on 24d821ff: the gateway runs one connection's calls one after another. An RPC
    Start sent with ``background`` answers at once while CAO is still creating the session, so the
    shelf read, the prompt read and an Ask after it on the same lane answer promptly; the page then
    reads the Start's result by its key."""
    page = _Page(raw, lambda: time.time() * 1000)
    page.call("shelf", {})
    got, took = _lane(page, "start", {"body": START_BODY, "background": True}, start_deadline_ms())
    assert took < 2.0
    assert {k: got[k] for k in ("state", "idempotency_key")} == {
        "state": "running",
        "idempotency_key": START_BODY["idempotency_key"],
    }
    assert slow_cao.creating.wait(10), "the worker never sent the create call"
    for method, params, deadline in (
        ("shelf", {}, None),
        ("prompt", {"terminal_id": TID}, None),
        ("ask", {"name": "payments-fix", "body": ASK_BODY}, 63000),
    ):
        answer, took = _lane(page, method, params, deadline)
        assert took < 5.0, (method, took)
        if method == "ask":
            assert "error" not in answer, answer
    key = {"idempotency_key": START_BODY["idempotency_key"]}
    # the same Start again, while it runs, joins it: no second create call
    again, _ = _lane(page, "start", {"body": START_BODY, "background": True}, start_deadline_ms())
    assert again["state"] == "running"
    assert page.call("start.result", key)["state"] == "running"
    slow_cao.gate.set()
    result = _final(page, key)
    assert result["state"] == "done"
    assert result["result"] == {"session": "new-one", "conductor_id": "feed0001"}
    assert [c for c in slow_cao.writes() if c[1] == "/sessions"] == [("POST", "/sessions")]


def test_a_start_result_for_a_key_this_backend_does_not_hold_is_result_unknown(rpc):
    """A backend that restarted, or forgot the key: CAO may have the Start, so the page holds Start
    and reads the shelf as for any Start whose result is not known."""
    from cao_shelf.errors import START_UNKNOWN_MESSAGE

    got = rpc["start.result"]({"idempotency_key": "u" * 16}, session_id=None)
    assert got == {
        "state": "failed",
        "failure": {
            "status": 502,
            "error": {
                "code": "result_unknown",
                "message": START_UNKNOWN_MESSAGE,
                "retryable": False,
            },
        },
    }


def test_a_background_start_cao_refuses_is_failed_with_the_routes_envelope(raw):
    """CAO is down: the worker's Start is refused as the route refuses it, and the result says so."""
    page = _Page(raw, lambda: time.time() * 1000)
    page.call("shelf", {})
    got = page.call("start", {"body": START_BODY, "background": True}, start_deadline_ms())
    assert got["state"] == "running"
    result = _final(page, {"idempotency_key": START_BODY["idempotency_key"]})
    assert result["state"] == "failed"
    assert result["failure"]["status"] == 502
    assert result["failure"]["error"]["code"] == "cao_unreachable"


def test_a_bad_background_start_is_refused_at_once_with_no_worker(rpc):
    got = rpc["start"]({"body": {"agent_profile": "dev"}, "background": True}, session_id=None)
    assert got["status"] == 400 and got["error"]["code"] == "invalid_request"
    got = rpc["start.result"]({"idempotency_key": START_BODY["idempotency_key"]}, session_id=None)
    assert got["failure"]["error"]["code"] == "result_unknown"


def test_the_runtime_going_away_forgets_the_background_starts(raw, slow_cao):
    """Stopping the runtime cancels nothing in CAO, but the backend no longer holds the key."""
    page = _Page(raw, lambda: time.time() * 1000)
    page.call("shelf", {})
    page.call("start", {"body": START_BODY, "background": True}, start_deadline_ms())
    assert slow_cao.creating.wait(10)
    plugin_api.reset_runtime_for_tests()
    got = page.call("start.result", {"idempotency_key": START_BODY["idempotency_key"]})
    assert got["failure"]["error"]["code"] == "result_unknown"
