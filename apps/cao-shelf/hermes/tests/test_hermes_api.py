"""Hermes host for the CAO Shelf backend.

The engine tests live with the shared package in ``apps/cao-shelf/shelf-core/tests``
and import ``cao_shelf`` from there. These tests cover only the FastAPI routes added for Hermes.
"""

from __future__ import annotations

import asyncio
import socket
import sys
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

DASHBOARD = Path(__file__).resolve().parents[1] / "dashboard"
sys.path.insert(0, str(DASHBOARD))

import plugin_api  # noqa: E402

# the shared schemas as the Hermes host widens them (shelf-core/tests, ``validate_hermes``)
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "shelf-core" / "tests"))
import cao_shelf_support as sup  # noqa: E402


@pytest.fixture
def closed_cao_url():
    """A loopback port this test holds bound but not listening, so connecting to it is refused.

    The shelf must never read a real cao-server the developer has running.
    """
    holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    holder.bind(("127.0.0.1", 0))
    try:
        yield f"http://127.0.0.1:{holder.getsockname()[1]}"
    finally:
        holder.close()


@pytest.fixture
def client(tmp_path, monkeypatch, closed_cao_url):
    monkeypatch.setenv("CAO_SHELF_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CAO_SHELF_CAO_URL", closed_cao_url)
    monkeypatch.delenv("KIROCREW_SPAWNED", raising=False)
    plugin_api.reset_runtime_for_tests()
    app = FastAPI()
    app.include_router(plugin_api.router, prefix="/api/plugins/cao-shelf")
    with TestClient(app) as test_client:
        yield test_client
    plugin_api.reset_runtime_for_tests()


def test_shelf_reports_cao_down_without_inventing_sessions(client):
    response = client.get("/api/plugins/cao-shelf/shelf")
    assert response.status_code == 200
    body = response.json()
    assert body["cao"]["reachable"] is False
    assert body["cao"]["error"]["code"] in {"cao_unreachable", "cao_timeout"}
    assert body["sessions"] == []
    assert set(body["counts"]["by_tier"]) == {"needs_you", "live", "parked", "stale"}


def test_the_shelf_route_names_this_backends_clock_as_it_answers(client):
    """``served_at`` (ms) on each REST shelf answer, full or unchanged, as on the RPC door: the
    page's Start anyway mark (Copilot 5065981858). Only the shelf route: the other answers are
    main's, and ``served_profile`` stays the RPC door's."""
    before = int(time.time() * 1000)
    full = client.get("/api/plugins/cao-shelf/shelf").json()
    stub = client.get("/api/plugins/cao-shelf/shelf", params={"since": full["revision"]}).json()
    after = time.time() * 1000
    assert before <= full["served_at"] <= stub["served_at"] <= after
    assert isinstance(full["served_at"], int) and isinstance(stub["served_at"], int)
    sup.validate_hermes("shelf.schema.json", full)
    assert stub["unchanged"] is True
    sup.validate_hermes("shelf.schema.json", stub, "unchanged")
    assert "served_profile" not in full and "served_profile" not in stub
    for path in ("/config", "/status", "/profiles", "/history"):
        assert "served_at" not in client.get(f"/api/plugins/cao-shelf{path}").json(), path
    # the shared schema, Kiro Crew's, has no such field
    with pytest.raises(Exception, match="served_at"):
        sup.validate("shelf.schema.json", full)


def test_config_refuses_a_non_loopback_cao(client):
    response = client.put(
        "/api/plugins/cao-shelf/config",
        json={"cao_url": "http://example.com:9889"},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "forbidden_host"


def test_ask_rejects_a_body_that_is_not_an_object(client):
    response = client.post("/api/plugins/cao-shelf/sessions/payments-fix/ask", json=["nope"])
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"


def test_stop_plan_rejects_an_unknown_field(client):
    response = client.post(
        "/api/plugins/cao-shelf/stop/plan",
        json={"scope": "named", "sessions": ["payments-fix"], "all": True},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"


@pytest.mark.parametrize("since", ["no", "\u00b2", "\u0661\u0662", "1" * 13])
def test_since_must_be_an_ascii_revision(client, since):
    response = client.get("/api/plugins/cao-shelf/shelf", params={"since": since})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"


def test_a_body_that_is_not_json_is_a_400_envelope(client):
    response = client.post(
        "/api/plugins/cao-shelf/stop/plan",
        content=b"{not json",
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"


def test_a_body_not_sent_as_json_is_refused(client):
    # A cross-site form or text/plain POST needs no CORS preflight; the router refuses it.
    response = client.post(
        "/api/plugins/cao-shelf/sessions",
        content=b'{"agent_profile": "x", "working_directory": "/tmp"}',
        headers={"content-type": "text/plain"},
    )
    assert response.status_code == 415
    assert response.json()["error"]["code"] == "invalid_request"


def test_a_body_over_64_kib_is_refused(client):
    response = client.post(
        "/api/plugins/cao-shelf/sessions/payments-fix/ask",
        json={"message": "x" * (64 * 1024)},
    )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "invalid_request"


def test_a_content_length_over_64_kib_is_refused_before_the_body_is_read(client):
    # The header alone decides: the small body that follows is never read.
    response = client.post(
        "/api/plugins/cao-shelf/stop/plan",
        content=b"{}",
        headers={"content-type": "application/json", "content-length": str(64 * 1024 + 1)},
    )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "invalid_request"


def test_a_chunked_body_over_64_kib_is_refused(client):
    sent = []

    def chunks():
        for _ in range(20):
            sent.append(8 * 1024)
            yield b" " * (8 * 1024)

    response = client.post(
        "/api/plugins/cao-shelf/stop/plan",
        content=chunks(),
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "invalid_request"


def test_a_chunked_body_is_not_buffered_past_the_limit():
    # TestClient buffers a streamed body before the app sees it, so drive the ASGI receive
    # channel directly and count what the reader pulled.
    from starlette.requests import Request as StarletteRequest

    pulled = []

    async def receive():
        pulled.append(1)
        return {"type": "http.request", "body": b" " * (8 * 1024), "more_body": len(pulled) < 100}

    scope = {"type": "http", "method": "POST", "path": "/", "headers": [], "query_string": b""}
    with pytest.raises(plugin_api.ShelfError) as caught:
        asyncio.run(plugin_api._read_capped(StarletteRequest(scope, receive)))
    assert caught.value.http_status == 413
    assert len(pulled) == 9  # 8 chunks fill 64 KiB, the 9th passes it, nothing more is read


def test_a_shelf_never_read_keeps_last_good_at_null(client):
    # The poller marks even an empty shelf stale after a second failure; the page tells
    # "never read" from "last read" by last_good_at, so it must stay null while CAO is down.
    plugin_api.runtime()[2].wake()
    for _ in range(3):
        body = client.get("/api/plugins/cao-shelf/shelf").json()
        assert body["cao"]["reachable"] is False
        assert body["last_good_at"] is None
        assert body["sessions"] == []


class _FakeActions:
    """Records where each write ran, in place of the CAO-calling ``Actions``."""

    def __init__(self):
        self.calls = []

    def _record(self, name, body):
        try:
            asyncio.get_running_loop()
            on_loop = True
        except RuntimeError:
            on_loop = False
        self.calls.append((name, body, on_loop))
        return {"ok": name}

    def ask(self, session, body):
        return self._record("ask", body)

    def answer(self, terminal_id, body):
        return self._record("answer", body)

    def start(self, body, told_wait=None):
        return self._record("start", body)

    def stop_plan(self, body):
        return self._record("stop_plan", body)

    def stop_execute(self, body):
        return self._record("stop_execute", body)


@pytest.fixture
def fake_actions(client, monkeypatch):
    fake = _FakeActions()
    monkeypatch.setattr(plugin_api, "runtime", lambda: (None, None, None, fake))
    return fake


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/sessions/payments-fix/ask", 200),
        ("/terminals/t1/answer", 200),
        ("/sessions", 201),  # the Kiro contract: a start is 201, every other write 200
        ("/stop/plan", 200),
        ("/stop/execute", 200),
    ],
)
def test_write_routes_call_cao_off_the_event_loop(client, fake_actions, path, expected):
    response = client.post(f"/api/plugins/cao-shelf{path}", json={"k": "v"})
    assert response.status_code == expected
    [(_name, body, on_loop)] = fake_actions.calls
    assert body == {"k": "v"}
    assert on_loop is False


def test_an_empty_body_is_an_empty_object(client, fake_actions):
    response = client.post("/api/plugins/cao-shelf/stop/plan")
    assert response.status_code == 200
    assert fake_actions.calls[0][1] == {}


def test_an_unexpected_error_keeps_the_envelope_and_logs_the_route(client, monkeypatch, caplog):
    class Broken(_FakeActions):
        def ask(self, session, body):
            raise KeyError("boom")

    monkeypatch.setattr(plugin_api, "runtime", lambda: (None, None, None, Broken()))
    with caplog.at_level("ERROR", logger=plugin_api.log.name):
        response = client.post("/api/plugins/cao-shelf/sessions/payments-fix/ask", json={})
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "internal"
    assert "unhandled KeyError in /sessions/{name}/ask" in caplog.text
    assert "<lambda>" not in caplog.text


def test_a_content_length_that_is_not_a_number_is_a_400(client):
    response = client.post(
        "/api/plugins/cao-shelf/stop/plan",
        content=b"{}",
        headers={"content-type": "application/json", "content-length": "abc"},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"


class _Recorder:
    """One part of the runtime tuple; each method records its name and arguments."""

    def __init__(self, part, calls):
        self._part = part
        self._calls = calls

    def __getattr__(self, method):
        def call(*args, **kwargs):
            self._calls.append((self._part, method, args) + ((kwargs,) if kwargs else ()))
            return {"part": self._part, "method": method}

        return call


@pytest.fixture
def recorded(client, monkeypatch):
    calls = []
    parts = tuple(_Recorder(part, calls) for part in ("config", "ledger", "poller", "actions"))
    monkeypatch.setattr(plugin_api, "runtime", lambda: parts)
    return calls


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/shelf", ("poller", "shelf", (None,))),
        ("/shelf?since=7", ("poller", "shelf", (7,))),
        ("/status", ("poller", "status", ())),
        ("/config", ("config", "get", ())),
        ("/profiles", ("actions", "profiles", ())),
        (
            "/profiles/my%20dev/start-timeout",
            ("actions", "profile_start_timeout", ("my dev", None)),
        ),
        (
            "/profiles/dev/start-timeout?idempotency_key=" + "k" * 32,
            ("actions", "profile_start_timeout", ("dev", "k" * 32)),
        ),
        ("/sessions/payments-fix/history", ("poller", "history", ("payments-fix",))),
        ("/history", ("poller", "history_all", ())),
        (
            "/sessions/payments-fix/history/0a1b2c3d/rows",
            ("poller", "history_rows", ("payments-fix", "0a1b2c3d")),
        ),
        ("/terminals/t1/prompt", ("actions", "prompt", ("t1",))),
    ],
)
def test_each_read_route_asks_the_right_part_of_the_runtime(client, recorded, path, expected):
    response = client.get(f"/api/plugins/cao-shelf{path}")
    assert response.status_code == 200
    assert recorded == [expected]
    if path == "/status":
        assert response.json()["host"] == "hermes"


@pytest.mark.parametrize(
    "path",
    [
        "/sessions/bad.name/history",
        "/sessions/bad.name/history/0a1b2c3d/rows",
        "/sessions/payments-fix/history/NOT-A-TID/rows",
        "/sessions/payments-fix/history/0a1b2c3/rows",
    ],
)
def test_history_routes_refuse_a_bad_name_or_terminal_id_before_the_runtime(
    client, monkeypatch, path
):
    built = []

    def runtime():  # building the runtime makes its data directory and starts a poller
        built.append(path)
        raise RuntimeError("the runtime must not be built for a bad request")

    monkeypatch.setattr(plugin_api, "runtime", runtime)
    response = client.get(f"/api/plugins/cao-shelf{path}")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"
    assert built == []


def test_history_rows_of_an_unknown_session_is_not_found(client):
    # CAO is down in this fixture, so no session is known. The "no such closed helper" branch of a
    # known session is covered with the shared package (shelf-core/tests).
    response = client.get("/api/plugins/cao-shelf/sessions/payments-fix/history/0a1b2c3d/rows")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_all_history_with_cao_down_is_an_empty_document(client):
    response = client.get("/api/plugins/cao-shelf/history")
    assert response.status_code == 200
    body = response.json()
    assert body["closed"] == []
    assert isinstance(body["complete"], bool)


@pytest.mark.parametrize(
    ("method", "path", "expected"),
    [
        ("PUT", "/config", ("config", "update", ({"k": "v"},))),
        ("POST", "/sessions/payments-fix/ask", ("actions", "ask", ("payments-fix", {"k": "v"}))),
        ("POST", "/terminals/t1/answer", ("actions", "answer", ("t1", {"k": "v"}))),
        ("POST", "/sessions", ("actions", "start", ({"k": "v"},), {"told_wait": None})),
        (
            "POST",
            "/sessions?start_timeout_seconds=445",
            ("actions", "start", ({"k": "v"},), {"told_wait": 445}),
        ),
        ("POST", "/stop/plan", ("actions", "stop_plan", ({"k": "v"},))),
        ("POST", "/stop/execute", ("actions", "stop_execute", ({"k": "v"},))),
    ],
)
def test_each_write_route_asks_the_right_part_of_the_runtime(
    client, recorded, method, path, expected
):
    client.request(method, f"/api/plugins/cao-shelf{path}", json={"k": "v"})
    assert recorded[0] == expected


def test_each_profile_data_directory_keeps_its_own_runtime(tmp_path, monkeypatch, closed_cao_url):
    """Copilot P1 on #1676: one cached runtime must not serve another profile's requests."""
    monkeypatch.setenv("CAO_SHELF_CAO_URL", closed_cao_url)
    monkeypatch.delenv("KIROCREW_SPAWNED", raising=False)
    plugin_api.reset_runtime_for_tests()
    app = FastAPI()
    app.include_router(plugin_api.router, prefix="/api/plugins/cao-shelf")
    a, b = tmp_path / "profile-a", tmp_path / "profile-b"
    try:
        with TestClient(app) as client:
            monkeypatch.setenv("CAO_SHELF_DATA_DIR", str(a))
            assert (
                client.put("/api/plugins/cao-shelf/config", json={"poll_seconds": 7}).status_code
                == 200
            )
            monkeypatch.setenv("CAO_SHELF_DATA_DIR", str(b))
            assert client.get("/api/plugins/cao-shelf/config").json()["poll_seconds"] != 7
            assert (
                client.put("/api/plugins/cao-shelf/config", json={"poll_seconds": 9}).status_code
                == 200
            )
            monkeypatch.setenv("CAO_SHELF_DATA_DIR", str(a))  # back to A, no reset in between
            assert client.get("/api/plugins/cao-shelf/config").json()["poll_seconds"] == 7
        assert (a / "config.json").is_file() and (b / "config.json").is_file()
        pollers = [built[2] for built in plugin_api._runtimes.RUNTIMES.values()]
        assert len(pollers) == 2
    finally:
        plugin_api.reset_runtime_for_tests()
    assert plugin_api._runtimes.RUNTIMES == {}
    assert not any(p.running() for p in pollers)


def test_the_hermes_host_turns_every_host_option_on(client):
    """The Hermes host is the one that turns shelf-core's host options on (cao_shelf/options.py);
    Kiro Crew's server turns none on. Its runtime (REST routes and plugin RPC alike) gets them: the
    poller, the actions, and the CAO clients' loopback numbers."""
    from cao_shelf.options import HostOptions

    every = {name: True for name in HostOptions.__dataclass_fields__}
    assert plugin_api.OPTIONS == HostOptions(**every)
    _, _, poller, actions = plugin_api.runtime()
    assert poller._options is plugin_api.OPTIONS
    assert actions._options is plugin_api.OPTIONS
    handlers = [type(h).__name__ for h in poller.client()._opener.handlers]
    assert "_NumberedHandler" in handlers
    writer = actions._writer()
    assert "_NumberedHandler" in [type(h).__name__ for h in writer._opener.handlers]
    # the shelf answer is main's: no read says it is complete (the page ends no Start on a read)
    poller.tick()
    assert "complete" not in client.get("/api/plugins/cao-shelf/shelf").json()


def test_kiro_crews_server_turns_no_host_option_on(tmp_path):
    """The other host: http.App passes no options, so its runtime is main's."""
    from cao_shelf.http import App
    from cao_shelf.options import DEFAULTS

    app = App(tmp_path / "data", "s" * 32, environ={})
    assert app.poller._options == DEFAULTS and app.actions._options == DEFAULTS
    assert not any(DEFAULTS.__dict__.values())
    handlers = [type(h).__name__ for h in app.poller.client()._opener.handlers]
    assert "_LoopbackHandler" in handlers and "_NumberedHandler" not in handlers


def test_the_hermes_host_times_a_writes_deadlines_on_a_clock_that_counts_a_suspend(client):
    """Copilot 5071889853: the Hermes runtime's actions and CAO writers check a write's deadline on
    the clock of its expiry (``served.monotonic``), which on this platform counts a suspend."""
    from cao_shelf import served

    _, _, _, actions = plugin_api.runtime()
    assert actions._monotonic is served.monotonic
    assert actions._writer().monotonic is served.monotonic
    clock = {"linux": "CLOCK_BOOTTIME", "darwin": "CLOCK_MONOTONIC"}.get(sys.platform)
    if clock is None:
        assert served._CLOCK is time.monotonic
    else:
        assert served._CLOCK.func is time.clock_gettime
        assert served._CLOCK.args == (getattr(time, clock),)


def test_kiro_crews_server_keeps_time_monotonic_for_its_deadlines(tmp_path):
    """The other host keeps ``time.monotonic`` exactly, as on ``main``."""
    from cao_shelf.http import App

    app = App(tmp_path / "data", "s" * 32, environ={})
    assert app.actions._monotonic is time.monotonic
    assert app.actions._writer().monotonic is time.monotonic


def test_a_localhost_override_is_resolved_once_by_the_hermes_settings(
    tmp_path, monkeypatch, closed_cao_url
):
    """Copilot 5065350421: with ``CAO_SHELF_CAO_URL=http://localhost:...`` every settings read
    (each poll, each Ask's checks) validates the override. The Hermes host resolves localhost once
    per process (``loopback_numbers``), its settings reads too, so none of them waits on the
    resolver again."""
    from cao_shelf import cao

    port = closed_cao_url.rsplit(":", 1)[1]
    monkeypatch.setenv("CAO_SHELF_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CAO_SHELF_CAO_URL", f"http://localhost:{port}")
    monkeypatch.delenv("KIROCREW_SPAWNED", raising=False)
    monkeypatch.setattr(cao, "_RESOLVED", {})
    asked = []
    real = socket.getaddrinfo

    def counting(host, *args, **kwargs):
        if str(host).lower() == "localhost":
            asked.append(host)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", int(port)))]
        return real(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", counting)
    plugin_api.reset_runtime_for_tests()
    try:
        config, _, poller, _ = plugin_api.runtime()
        for _ in range(3):
            assert config.get()["cao_url"] == f"http://localhost:{port}"
        poller.tick()
        assert len(asked) == 1, asked
    finally:
        plugin_api.reset_runtime_for_tests()


def test_kiro_crews_settings_resolve_a_localhost_override_on_each_read(tmp_path, monkeypatch):
    """The other host: ``ConfigStore`` without ``once`` resolves on each read, as on main."""
    from cao_shelf.config import ConfigStore

    asked = []
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, *a, **k: asked.append(host)
        or [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 9889))],
    )
    store = ConfigStore(tmp_path / "config.json", {"CAO_SHELF_CAO_URL": "http://localhost:9889"})
    store.get()
    store.get()
    assert asked == ["localhost", "localhost"]


class _StubWriter:
    """The write client of the shared runtime, without a CAO."""

    def __init__(self, start_error=None, allowance=430):
        self.start_error = start_error
        self.allowance = allowance
        self.read_timeouts = []
        self.allowance_reads = []

    def list_profiles(self):
        return [{"name": "developer", "description": "writes code"}]

    def profile_allowance(self, name, read_timeout):
        self.allowance_reads.append(name)
        if isinstance(self.allowance, Exception):
            raise self.allowance
        return self.allowance

    def create_session(self, **kwargs):
        self.read_timeouts.append(kwargs["read_timeout"])
        raise self.start_error


def test_profiles_say_the_start_wait_from_cao_health(client, monkeypatch):
    """The shared ``Actions`` serves ``start_timeout_seconds``: CAO's own
    ``start_allowance_seconds`` from the poller's health read plus the 15 s margin."""
    _, _, poller, actions = plugin_api.runtime()
    monkeypatch.setattr(actions, "_writer", lambda: _StubWriter())
    monkeypatch.setattr(poller, "start_allowance", lambda: 540)
    body = client.get("/api/plugins/cao-shelf/profiles").json()
    assert body["start_timeout_seconds"] == 555
    assert [p["name"] for p in body["profiles"]] == ["developer"]


def test_a_start_cao_did_not_answer_is_result_unknown_still_starting(client, monkeypatch):
    """#2040's ``result_unknown`` (not sent again with the same key), with #2048's reason: the
    Start waited CAO's own allowance, so CAO may still be starting it."""
    from cao_shelf.errors import START_UNKNOWN_MESSAGE, ShelfError

    _, _, poller, actions = plugin_api.runtime()
    writer = _StubWriter(ShelfError("cao_timeout", "CAO did not answer in time"))
    monkeypatch.setattr(actions, "_writer", lambda: writer)
    response = client.post(
        "/api/plugins/cao-shelf/sessions",
        json={
            "idempotency_key": "k" * 32,
            "agent_profile": "analysis_supervisor",
            "working_directory": "/work/project",
        },
    )
    assert response.status_code == 502
    error = response.json()["error"]
    assert error["code"] == "result_unknown" and error["retryable"] is False
    assert error["message"] == START_UNKNOWN_MESSAGE
    assert error["detail"] == {"reason": "still_starting"}
    # no health read yet: not known to be an older CAO, so the profile's allowance is read
    # (Copilot 5097499237), 430 + 15
    assert writer.read_timeouts == [445.0] and writer.allowance_reads == ["analysis_supervisor"]


def test_the_runtime_turns_on_the_hermes_host_options(client):
    """The shelf-core behaviours the Kiro Crew host leaves off are this host's (HostOptions), and
    its runtime's revisions and CAO clients use them."""
    import time

    _, _, poller, actions = plugin_api.runtime()
    assert actions._options is plugin_api.OPTIONS
    assert plugin_api.OPTIONS.start_wait_from_cao and plugin_api.OPTIONS.screen_prompts
    # revisions start from the clock (hundredths of a second), so a restart cannot reuse one
    assert poller._revision >= int((time.time() - 3600) * 100)
    for client_of in (poller._factory, actions._factory):
        assert client_of("http://127.0.0.1:9889", lambda m, p: None)._connect_timeout_not_sent


def test_a_profile_start_wait_is_caos_allowance_and_the_start_waits_it(client, monkeypatch):
    """The page's lookup gives CAO's allowance for the profile plus 15 s, and the Start with the
    same key waits exactly that, even if CAO would now say more (page wait >= backend wait)."""
    from cao_shelf.errors import ShelfError

    _, _, poller, actions = plugin_api.runtime()
    writer = _StubWriter(ShelfError("cao_timeout", "CAO did not answer in time"), allowance=1260)
    monkeypatch.setattr(actions, "_writer", lambda: writer)
    monkeypatch.setattr(poller, "start_allowance", lambda: 430)
    key = "k" * 32
    response = client.get(
        f"/api/plugins/cao-shelf/profiles/slow-one/start-timeout?idempotency_key={key}"
    )
    assert response.status_code == 200
    assert response.json() == {"start_timeout_seconds": 1275}
    writer.allowance = 2000  # CAO's answer changes between the lookup and the Start
    client.post(
        "/api/plugins/cao-shelf/sessions",
        json={"idempotency_key": key, "agent_profile": "slow-one", "working_directory": "/w"},
    )
    assert writer.read_timeouts == [1275.0] and writer.allowance_reads == ["slow-one"]
    bad = client.get("/api/plugins/cao-shelf/profiles/bad%07name/start-timeout")
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "invalid_request"
    bad_key = client.get("/api/plugins/cao-shelf/profiles/dev/start-timeout?idempotency_key=x")
    assert bad_key.status_code == 400 and bad_key.json()["error"]["code"] == "invalid_request"


def test_a_start_that_carries_its_told_wait_waits_it_after_the_lookup_was_lost(client, monkeypatch):
    """Copilot 5097499269: the page sends the wait it was told with its Start. A backend that
    lost the lookup (a restart, an eviction, an expiry) waits that, not what CAO says now, and
    does not read CAO's allowance again. A told wait that is not a believable number is refused
    before anything is sent."""
    from cao_shelf.errors import ShelfError

    _, _, poller, actions = plugin_api.runtime()
    writer = _StubWriter(ShelfError("cao_timeout", "CAO did not answer in time"), allowance=1260)
    monkeypatch.setattr(actions, "_writer", lambda: writer)
    monkeypatch.setattr(poller, "start_allowance", lambda: 430)
    body = {"idempotency_key": "t" * 32, "agent_profile": "slow-one", "working_directory": "/w"}
    # no lookup was remembered for this key: the told 445 s is the wait, not CAO's 1275 s
    client.post("/api/plugins/cao-shelf/sessions?start_timeout_seconds=445", json=body)
    assert writer.read_timeouts == [445.0] and writer.allowance_reads == []
    for bad in ("0", "-1", "4.5", "x", "99999999", "0445", str(5 * 86400 + 16)):
        response = client.post(
            f"/api/plugins/cao-shelf/sessions?start_timeout_seconds={bad}",
            json={**body, "idempotency_key": "u" * 32},
        )
        assert response.status_code == 400, bad
        assert response.json()["error"]["code"] == "invalid_request"
    assert writer.read_timeouts == [445.0]  # none of those was sent


def test_a_failed_allowance_read_is_an_error_not_the_server_wait(client, monkeypatch):
    """Copilot on #2048: the lookup never answers the server-wide wait when CAO's allowance for
    the profile could not be read, and a Start whose wait cannot be read is not sent."""
    from cao_shelf.errors import ShelfError

    _, _, poller, actions = plugin_api.runtime()
    writer = _StubWriter(allowance=ShelfError("cao_timeout", "CAO did not answer in time"))
    monkeypatch.setattr(actions, "_writer", lambda: writer)
    monkeypatch.setattr(poller, "start_allowance", lambda: 430)
    response = client.get("/api/plugins/cao-shelf/profiles/slow-one/start-timeout")
    assert response.status_code == 504
    assert response.json()["error"]["code"] == "cao_timeout"
    assert response.json()["error"]["retryable"] is True
    start = client.post(
        "/api/plugins/cao-shelf/sessions",
        json={"idempotency_key": "j" * 32, "agent_profile": "slow-one", "working_directory": "/w"},
    )
    assert start.status_code == 504 and start.json()["error"]["retryable"] is True
    assert writer.read_timeouts == []  # nothing was sent to POST /sessions
