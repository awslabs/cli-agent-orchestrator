"""Unit tests for the MCP App tools and their registration.

Covers ``render_dashboard`` building a snapshot from HTTP data, correct
``visibility`` annotations per tool, default-off registration returning ``False``,
and the Phase II ``submit_command`` skeleton (classification + scope pre-check).
"""

import asyncio
import threading
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

import pytest

from cli_agent_orchestrator.mcp_server import app_tools
from cli_agent_orchestrator.services import event_log_service


class _FakeMCP:
    """Records tool registrations so tests can assert names + ``_meta``."""

    def __init__(self) -> None:
        self.registered: Dict[str, Dict[str, Any]] = {}

    def tool(self, name: str, meta: Dict[str, Any] | None = None):
        def _decorator(fn):
            self.registered[name] = {"fn": fn, "meta": meta}
            return fn

        return _decorator

    # No ``resource`` attr is required; register_apps degrades gracefully without it.


def _fake_get_factory(sessions: List[Dict], terminals_by_session: Dict[str, List[Dict]]):
    """Build a fake ``requests.get`` routing /sessions and per-session terminals."""

    def _fake_get(url: str, params=None, headers=None, timeout=None):
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        if url.endswith("/sessions"):
            resp.json.return_value = sessions
        elif "/terminals" in url and "/sessions/" in url:
            name = url.split("/sessions/")[1].split("/terminals")[0]
            resp.json.return_value = terminals_by_session.get(name, [])
        else:
            resp.json.return_value = {}
        return resp

    return _fake_get


def test_render_dashboard_builds_snapshot_from_http() -> None:
    """render_dashboard aggregates /sessions + per-session terminals into a snapshot."""

    sessions = [{"id": "cao-foo", "name": "cao-foo", "status": "active"}]
    terminals = {"cao-foo": [{"id": "abcd1234", "tmux_session": "cao-foo", "provider": "kiro_cli"}]}

    with patch.object(app_tools.requests, "get", _fake_get_factory(sessions, terminals)):
        snap = app_tools._render_dashboard_impl()

    assert snap["counts"] == {"sessions": 1, "terminals": 1}
    assert snap["terminals"][0]["session_name"] == "cao-foo"
    # default-off => full scope set surfaced to the UI
    assert snap["scopes"] == ["cao:read", "cao:write", "cao:admin"]


def _fake_history_get(
    events: List[Dict[str, Any]],
    recorder: List[Dict[str, Any]] | None = None,
):
    """Build a fake ``requests.get`` serving ``GET /events/history``."""

    def _fake_get(url: str, params=None, headers=None, timeout=None):
        if recorder is not None:
            recorder.append({"url": url, "params": params, "headers": headers, "timeout": timeout})
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = {"events": events}
        return resp

    return _fake_get


def test_cao_fetch_history_returns_normalized_events() -> None:
    """History replay reads GET /events/history and defensively re-normalizes kinds."""

    from cli_agent_orchestrator.services.event_log_service import get_event_log, reset_event_log

    reset_event_log()
    assert get_event_log().history() == []

    server_events = [
        {
            "id": "ev-1",
            "kind": "other",
            "terminal_id": "abcd1234",
            "session_name": "cao-foo",
            "timestamp": "2026-12-17T00:00:00+00:00",
            "detail": {"event_type": "post_create_terminal"},
        },
        {
            "id": "ev-2",
            "kind": "completion",
            "terminal_id": "abcd1234",
            "session_name": "cao-foo",
            "timestamp": "2026-12-17T00:00:01+00:00",
            "detail": {},
        },
    ]
    calls: List[Dict[str, Any]] = []
    with patch.object(app_tools.requests, "get", _fake_history_get(server_events, calls)):
        result = app_tools._cao_fetch_history_impl(limit=10)

    assert len(calls) == 1
    assert calls[0]["url"].endswith("/events/history")
    assert calls[0]["params"] == {"limit": 10}
    assert len(result["events"]) == 2
    assert result["events"][0]["kind"] == "launch"
    assert result["events"][1]["kind"] == "completion"


def test_cao_fetch_history_reads_server_http_when_local_log_empty() -> None:
    """With the MCP process's own EventLog empty, HTTP history returns all three server events."""

    from cli_agent_orchestrator.services.event_log_service import get_event_log, reset_event_log

    reset_event_log()
    assert get_event_log().history() == []

    server_events = [
        {
            "id": "ev-1",
            "kind": "launch",
            "terminal_id": "aaaa1111",
            "session_name": "cao-a",
            "timestamp": "2026-12-17T00:00:00+00:00",
            "detail": {"event_type": "post_create_terminal"},
        },
        {
            "id": "ev-2",
            "kind": "handoff",
            "terminal_id": "bbbb2222",
            "session_name": "cao-a",
            "timestamp": "2026-12-17T00:00:01+00:00",
            "detail": {"event_type": "post_send_message", "orchestration_type": "handoff"},
        },
        {
            "id": "ev-3",
            "kind": "completion",
            "terminal_id": "bbbb2222",
            "session_name": "cao-a",
            "timestamp": "2026-12-17T00:00:02+00:00",
            "detail": {"event_type": "post_kill_terminal"},
        },
    ]
    calls: List[Dict[str, Any]] = []
    with patch.object(app_tools.requests, "get", _fake_history_get(server_events, calls)):
        result = app_tools._cao_fetch_history_impl()

    assert len(calls) == 1
    assert calls[0]["url"].endswith("/events/history")
    assert calls[0]["params"] == {"limit": 500}
    assert [e["id"] for e in result["events"]] == ["ev-1", "ev-2", "ev-3"]
    assert [e["kind"] for e in result["events"]] == ["launch", "handoff", "completion"]
    assert get_event_log().history() == []


def test_cao_fetch_history_ignores_local_event_log() -> None:
    """Events appended only in the MCP process are ignored in favor of GET /events/history."""

    from cli_agent_orchestrator.services.event_log_service import get_event_log, reset_event_log

    reset_event_log()
    try:
        get_event_log().append(
            "launch", "local111", "cao-local", {"event_type": "post_create_terminal"}
        )
        server_events = [
            {
                "id": "srv-1",
                "kind": "completion",
                "terminal_id": "srv00001",
                "session_name": "cao-srv",
                "timestamp": "2026-12-17T00:00:05+00:00",
                "detail": {},
            }
        ]
        with patch.object(app_tools.requests, "get", _fake_history_get(server_events)):
            result = app_tools._cao_fetch_history_impl()
        assert [e["id"] for e in result["events"]] == ["srv-1"]
    finally:
        reset_event_log()


def test_cao_fetch_history_passes_limit_and_kinds_to_endpoint() -> None:
    """limit is clamped to [0, 500] and kinds is serialized as one comma-separated string."""

    from cli_agent_orchestrator.services.event_log_service import reset_event_log

    reset_event_log()
    calls: List[Dict[str, Any]] = []
    with patch.object(app_tools.requests, "get", _fake_history_get([], calls)):
        app_tools._cao_fetch_history_impl(limit=25, kinds=["launch", "completion"])
        app_tools._cao_fetch_history_impl(limit=10, kinds=None)
        app_tools._cao_fetch_history_impl(limit=999)
        app_tools._cao_fetch_history_impl(limit=-5)
        app_tools._cao_fetch_history_impl(limit=0)

    assert [c["params"] for c in calls] == [
        {"limit": 25, "kinds": "launch,completion"},
        {"limit": 10},
        {"limit": 500},
        {"limit": 0},
        {"limit": 0},
    ]
    assert all(c["url"].endswith("/events/history") for c in calls)


def test_cao_fetch_history_passes_the_incomplete_sign_through() -> None:
    """A journal the server could not read is not shown as a plain, shorter history."""

    def _fake_get(url: str, params=None, headers=None, timeout=None):
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = {"events": [], "incomplete": "journal_unreadable"}
        return resp

    with patch.object(app_tools.requests, "get", _fake_get):
        result = app_tools._cao_fetch_history_impl(limit=10)

    assert result == {"events": [], "incomplete": "journal_unreadable"}


def test_cao_fetch_history_empty_kinds_returns_no_events_and_no_http_call() -> None:
    """kinds=[] returns [] without calling the server (old EventLog.history([]) behavior)."""

    from cli_agent_orchestrator.services.event_log_service import reset_event_log

    reset_event_log()
    calls: List[Dict[str, Any]] = []
    with patch.object(app_tools.requests, "get", _fake_history_get([], calls)):
        result = app_tools._cao_fetch_history_impl(limit=10, kinds=[])

    assert result == {"events": []}
    assert len(calls) == 0


def test_cao_fetch_history_empty_strings_in_kinds_filtered_out() -> None:
    """kinds=[''] (empty string) is treated the same as kinds=[] -> return [] without HTTP."""

    from cli_agent_orchestrator.services.event_log_service import reset_event_log

    reset_event_log()
    calls: List[Dict[str, Any]] = []
    with patch.object(app_tools.requests, "get", _fake_history_get([], calls)):
        result = app_tools._cao_fetch_history_impl(limit=10, kinds=[""])

    assert result == {"events": []}
    assert len(calls) == 0


def test_cao_fetch_history_kinds_with_empty_strings_filtered_keeps_valid_ones() -> None:
    """kinds=['launch', '', 'completion'] -> after filtering empty strings -> ['launch', 'completion']."""

    from cli_agent_orchestrator.services.event_log_service import reset_event_log

    reset_event_log()
    calls: List[Dict[str, Any]] = []
    with patch.object(app_tools.requests, "get", _fake_history_get([], calls)):
        app_tools._cao_fetch_history_impl(limit=10, kinds=["launch", "", "completion"])

    assert len(calls) == 1
    assert calls[0]["params"] == {"limit": 10, "kinds": "launch,completion"}


def test_cao_fetch_history_forwards_bearer_header(monkeypatch: pytest.MonkeyPatch) -> None:
    """History reads go through _get_json and attach the local bearer when configured."""

    calls: List[Dict[str, Any]] = []
    monkeypatch.setattr(app_tools, "get_local_bearer", lambda: "history-token")
    with patch.object(app_tools.requests, "get", _fake_history_get([], calls)):
        app_tools._cao_fetch_history_impl(limit=5)

    assert len(calls) == 1
    assert calls[0]["headers"] == {"Authorization": "Bearer history-token"}


def test_cao_fetch_history_propagates_connection_error() -> None:
    """When cao-server is unreachable, RequestException propagates like other read tools."""

    from cli_agent_orchestrator.services.event_log_service import reset_event_log

    reset_event_log()

    def _unreachable(url: str, params=None, headers=None, timeout=None):
        raise app_tools.requests.ConnectionError("connection refused")

    with patch.object(app_tools.requests, "get", _unreachable):
        with pytest.raises(app_tools.requests.ConnectionError):
            app_tools._cao_fetch_history_impl()


@pytest.mark.parametrize(
    ("status_code", "kinds", "detail"),
    [
        (404, None, "Not Found"),
        (400, ["bogus"], "Invalid event kind(s): bogus"),
        (401, None, "missing bearer token"),
        (403, None, "insufficient scope"),
    ],
    ids=["mcp-apps-off-404", "unknown-kind-400", "not-signed-in-401", "forbidden-403"],
)
def test_cao_fetch_history_propagates_http_errors(
    status_code: int, kinds: List[str] | None, detail: str
) -> None:
    """404/400/401/403 from GET /events/history propagate as HTTPError (never empty list)."""

    from cli_agent_orchestrator.services.event_log_service import reset_event_log

    reset_event_log()
    calls: List[Dict[str, Any]] = []

    def _error_get(url: str, params=None, headers=None, timeout=None):
        calls.append({"url": url, "params": params})
        resp = MagicMock()
        resp.status_code = status_code
        resp.json.return_value = {"detail": detail}
        resp.raise_for_status.side_effect = app_tools.requests.HTTPError(
            f"{status_code} Client Error: {detail}", response=resp
        )
        return resp

    with patch.object(app_tools.requests, "get", _error_get):
        with pytest.raises(app_tools.requests.HTTPError) as exc_info:
            app_tools._cao_fetch_history_impl(kinds=kinds)

    assert exc_info.value.response.status_code == status_code
    assert len(calls) == 1
    assert calls[0]["url"].endswith("/events/history")
    if kinds:
        assert calls[0]["params"] == {"limit": 500, "kinds": ",".join(kinds)}


def test_cao_fetch_history_raises_on_non_dict_body() -> None:
    """When GET /events/history returns a list instead of a dict, raise ValueError."""

    from cli_agent_orchestrator.services.event_log_service import reset_event_log

    reset_event_log()

    def _list_response(url: str, params=None, headers=None, timeout=None):
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = []  # Wrong shape: a list, not a dict
        return resp

    with patch.object(app_tools.requests, "get", _list_response):
        with pytest.raises(ValueError) as exc_info:
            app_tools._cao_fetch_history_impl()

    assert "unexpected body" in str(exc_info.value)
    assert "expected an object with an 'events' list" in str(exc_info.value)


def test_cao_fetch_history_raises_on_missing_events_key() -> None:
    """When GET /events/history returns a dict without 'events', raise ValueError."""

    from cli_agent_orchestrator.services.event_log_service import reset_event_log

    reset_event_log()

    def _no_events_key(url: str, params=None, headers=None, timeout=None):
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = {"data": []}  # Missing 'events' key
        return resp

    with patch.object(app_tools.requests, "get", _no_events_key):
        with pytest.raises(ValueError) as exc_info:
            app_tools._cao_fetch_history_impl()

    assert "unexpected body" in str(exc_info.value)
    assert "expected an object with an 'events' list" in str(exc_info.value)


def test_cao_fetch_history_raises_on_non_list_events() -> None:
    """When GET /events/history returns dict with 'events' as non-list, raise ValueError."""

    from cli_agent_orchestrator.services.event_log_service import reset_event_log

    reset_event_log()

    def _string_events(url: str, params=None, headers=None, timeout=None):
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = {"events": "not a list"}
        return resp

    with patch.object(app_tools.requests, "get", _string_events):
        with pytest.raises(ValueError) as exc_info:
            app_tools._cao_fetch_history_impl()

    assert "unexpected body" in str(exc_info.value)
    assert "expected an object with an 'events' list" in str(exc_info.value)


def test_cao_fetch_history_accepts_empty_events_list() -> None:
    """{'events': []} is a valid response."""

    from cli_agent_orchestrator.services.event_log_service import reset_event_log

    reset_event_log()

    def _empty_events(url: str, params=None, headers=None, timeout=None):
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = {"events": []}
        return resp

    with patch.object(app_tools.requests, "get", _empty_events):
        result = app_tools._cao_fetch_history_impl()

    assert result == {"events": []}


def test_cao_fetch_history_round_trips_through_the_real_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The tool's request is served by the real ``/events/history`` route and ring."""

    from urllib.parse import urlsplit

    from fastapi.testclient import TestClient

    from cli_agent_orchestrator.api.main import app
    from cli_agent_orchestrator.plugins import PluginRegistry
    from cli_agent_orchestrator.services.event_log_service import get_event_log, reset_event_log

    monkeypatch.setenv("CAO_MCP_APPS_ENABLED", "true")
    app.state.plugin_registry = PluginRegistry()
    client = TestClient(app, base_url="http://localhost")

    def _route_get(url: str, params=None, headers=None, timeout=None):
        return client.get(urlsplit(url).path, params=params, headers=headers)

    reset_event_log()
    try:
        log = get_event_log()
        seeded = [
            log.append("launch", "aaaa1111", "cao-a", {"event_type": "post_create_terminal"}),
            log.append("handoff", "bbbb2222", "cao-a", {"event_type": "post_send_message"}),
            log.append("completion", "bbbb2222", "cao-a", {"event_type": "post_kill_terminal"}),
            log.append("launch", "cccc3333", "cao-b", {"event_type": "post_create_terminal"}),
        ]
        with patch.object(app_tools.requests, "get", _route_get):
            everything = app_tools._cao_fetch_history_impl()
            newest_two = app_tools._cao_fetch_history_impl(limit=2)
            launches = app_tools._cao_fetch_history_impl(kinds=["launch"])
            launches_and_completions = app_tools._cao_fetch_history_impl(
                limit=2, kinds=["launch", "completion"]
            )
    finally:
        reset_event_log()

    ids = [e["id"] for e in seeded]
    assert [e["id"] for e in everything["events"]] == ids
    assert [e["id"] for e in newest_two["events"]] == ids[2:]
    assert [e["id"] for e in launches["events"]] == [ids[0], ids[3]]
    assert [e["id"] for e in launches_and_completions["events"]] == [ids[2], ids[3]]


def test_subscribe_events_descriptor(monkeypatch: pytest.MonkeyPatch) -> None:
    """subscribe_events returns the SSE descriptor the iframe connects to."""

    # API_BASE_URL is fixed at import from CAO_API_HOST, so pin it here.
    monkeypatch.setattr(app_tools, "API_BASE_URL", "http://127.0.0.1:9889")
    desc = app_tools._subscribe_events_impl()
    assert desc["sse_url"] == "/events"
    assert desc["base_url"] == "http://127.0.0.1:9889"
    assert desc["history_tool"] == "cao_fetch_history"
    assert desc["ring_capacity"] == 500


def test_history_clamp_matches_the_servers_ring_capacity() -> None:
    """app_tools keeps its own copy of the ring size so it never imports the event log.

    The copy must equal the server's, or the clamp would reject or cut limits the
    endpoint accepts.
    """

    assert app_tools._HISTORY_RING_CAPACITY == event_log_service.RING_CAPACITY


@pytest.mark.parametrize(
    "api_base, expected",
    [
        ("http://127.0.0.1:9889", "http://127.0.0.1:9889"),
        ("http://0.0.0.0:9889", "http://127.0.0.1:9889"),
        ("http://0.0.0.0:9999", "http://127.0.0.1:9999"),
        ("http://cao.internal:9889", "http://cao.internal:9889"),
    ],
)
def test_subscribe_events_base_url_maps_the_ipv4_wildcard_to_loopback(
    monkeypatch, api_base, expected
) -> None:
    """A wildcard bind (``CAO_API_HOST=0.0.0.0``) is not a usable client address.

    The view would stream from ``http://0.0.0.0:<port>``, which the view's own CSP
    does not list, so the descriptor points it at loopback, as ``cao-server`` does
    for agents (api/main.py, utils/mcp_resolution.py).
    """
    from cli_agent_orchestrator.ext_apps.apps import DEFAULT_CSP

    monkeypatch.setattr(app_tools, "API_BASE_URL", api_base)
    desc = app_tools._subscribe_events_impl()
    assert desc["base_url"] == expected
    if expected.endswith(":9889") and "127.0.0.1" in expected:
        assert desc["base_url"] in DEFAULT_CSP["connectDomains"]


def test_submit_command_rejects_unknown_kind() -> None:
    """An unknown kind is rejected with success=False and a descriptive error."""

    result = app_tools._submit_command_impl("frobnicate", {})
    assert result["success"] is False
    assert "unknown command kind" in result["error"]


def test_submit_command_classifies_and_passes_default_off() -> None:
    """Known kinds pass the default-off scope pre-check (full scope set).

    With auth off the full scope set is granted, so classification + the scope
    pre-check pass and the command reaches routing. We assert on the classifier
    directly and confirm routing is reached (a missing-field validation error,
    not a scope rejection, for kinds whose payload is empty here).
    """

    assert app_tools._classify_kind("shutdown_session") == app_tools.SCOPE_ADMIN
    assert app_tools._classify_kind("assign") == app_tools.SCOPE_WRITE
    assert app_tools._classify_kind("interrupt") == app_tools.SCOPE_WRITE
    assert app_tools._classify_kind("create_session") == app_tools.SCOPE_WRITE
    assert app_tools._classify_kind("send_message") == app_tools.SCOPE_WRITE
    assert app_tools._classify_kind("pause") == app_tools.SCOPE_WRITE
    assert app_tools._classify_kind("resume") == app_tools.SCOPE_WRITE
    assert app_tools._classify_kind("bogus") is None

    # Default-off: every known kind passes the scope pre-check and reaches
    # routing. With empty payloads, routing returns a field-validation error
    # (proving the pre-check did NOT block on scope).
    for kind in ("shutdown_session", "assign", "interrupt"):
        result = app_tools._submit_command_impl(kind, {})
        assert result["success"] is False
        assert "missing required field" in result["error"]


# ---------------------------------------------------------------------------
# Task 7.2 — submit_command choke-point matrix (classification, unknown-kind
# rejection, scope pass/deny per kind, default-off passes all, and real routing).


def _capture_post(recorder: List[Dict[str, Any]]):
    """Build a fake ``requests.post`` recording (url, params) and returning {}."""

    def _fake_post(url: str, params=None, headers=None, timeout=None):
        recorder.append({"url": url, "params": params, "timeout": timeout})
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = {"success": True, "id": "newterm1", "session_name": "cao-x"}
        return resp

    return _fake_post


def _capture_delete(recorder: List[Dict[str, Any]]):
    def _fake_delete(url: str, headers=None, timeout=None):
        recorder.append({"url": url})
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = {"success": True}
        return resp

    return _fake_delete


def test_submit_command_routes_create_session() -> None:
    """create_session routes to POST /sessions with the agent_profile param."""

    calls: List[Dict[str, Any]] = []
    with patch.object(app_tools.requests, "post", _capture_post(calls)):
        result = app_tools._submit_command_impl(
            "create_session", {"agent_profile": "dev", "provider": "kiro_cli"}
        )
    assert result["success"] is True
    assert calls[0]["url"].endswith("/sessions")
    assert calls[0]["params"]["agent_profile"] == "dev"
    assert calls[0]["params"]["provider"] == "kiro_cli"
    assert result["terminal_id"] == "newterm1"


def test_create_session_gesture_allows_for_synchronous_provider_init() -> None:
    """Issue #710: ``POST /sessions`` here is answered only AFTER init.

    The gesture carries no ``initial_message``, and ``POST /sessions`` defers
    initialization only when one is present -- so cao-server holds the response
    until ``provider.initialize()`` returns. On ``_mcp_timeout()`` (30s by
    default, against a 60s-and-up init budget) a successful create came back as
    a transport timeout while the server went on to finish the session, so the
    operator was told a session that exists had failed to be created.

    The budget must be derived from ``provider_init_timeout`` and must widen only
    the READ half, so an unreachable cao-server still reports promptly.
    """

    calls: List[Dict[str, Any]] = []
    with (
        patch.object(app_tools.requests, "post", _capture_post(calls)),
        patch(
            "cli_agent_orchestrator.services.settings_service.get_server_settings",
            return_value={"provider_init_timeout": 60, "mcp_request_timeout": 30},
        ),
    ):
        result = app_tools._submit_command_impl("create_session", {"agent_profile": "dev"})

    assert result["success"] is True
    timeout = calls[0]["timeout"]
    assert isinstance(timeout, tuple), f"expected a (connect, read) tuple, got {timeout!r}"
    connect, read = timeout
    assert connect == 5.0
    assert read > 60


def test_create_session_gesture_timeout_follows_provider_init_timeout() -> None:
    """Raising ``provider_init_timeout`` moves this budget with it.

    The derivation issue #710 asked for, instead of a second constant that
    drifts away from the server's own init budget.
    """

    reads = []
    for init_timeout in (60, 240):
        calls: List[Dict[str, Any]] = []
        with (
            patch.object(app_tools.requests, "post", _capture_post(calls)),
            patch(
                "cli_agent_orchestrator.services.settings_service.get_server_settings",
                return_value={
                    "provider_init_timeout": init_timeout,
                    "mcp_request_timeout": 30,
                },
            ),
        ):
            app_tools._submit_command_impl("create_session", {"agent_profile": "dev"})
        reads.append(calls[0]["timeout"][1])

    assert reads[1] > reads[0]


def test_non_creating_gestures_stay_on_the_ordinary_mcp_timeout() -> None:
    """Only the create and send_message are widened (issue #710, F6).

    ``interrupt`` is answered immediately, so it keeps the flat
    ``mcp_request_timeout`` scalar -- widening it would only delay reporting a
    wedged server. ``send_message`` now waits for its delivery outcome; see
    ``test_operator_send_message_waits_past_the_outcome_bound``.
    """

    for kind, payload in (("interrupt", {"terminal_id": "abcd1234"}),):
        calls: List[Dict[str, Any]] = []
        with (
            patch.object(app_tools.requests, "post", _capture_post(calls)),
            patch(
                "cli_agent_orchestrator.utils.orchestration.get_server_settings",
                return_value={"provider_init_timeout": 60, "mcp_request_timeout": 30},
            ),
        ):
            app_tools._submit_command_impl(kind, payload)
        assert calls[0]["timeout"] == 30.0, f"{kind} should stay on mcp_request_timeout"


def test_submit_command_routes_send_message_to_inbox() -> None:
    """send_message routes to the inbox endpoint (matches existing semantics)."""

    calls: List[Dict[str, Any]] = []
    with patch.object(app_tools.requests, "post", _capture_post(calls)):
        result = app_tools._submit_command_impl(
            "send_message", {"terminal_id": "abcd1234", "message": "hi"}
        )
    assert result["success"] is True
    assert calls[0]["url"].endswith("/terminals/abcd1234/inbox/messages")
    assert calls[0]["params"]["message"] == "hi"
    assert calls[0]["params"]["sender_id"] == "operator"


def test_submit_command_routes_assign_to_input() -> None:
    """assign routes to /input with orchestration_type=assign (closest existing route)."""

    calls: List[Dict[str, Any]] = []
    with patch.object(app_tools.requests, "post", _capture_post(calls)):
        result = app_tools._submit_command_impl(
            "assign", {"terminal_id": "abcd1234", "message": "do work"}
        )
    assert result["success"] is True
    assert calls[0]["url"].endswith("/terminals/abcd1234/input")
    assert calls[0]["params"]["orchestration_type"] == "assign"


def test_submit_command_routes_interrupt_to_key() -> None:
    """interrupt routes to POST /key with C-c (SIGINT)."""

    calls: List[Dict[str, Any]] = []
    with patch.object(app_tools.requests, "post", _capture_post(calls)):
        result = app_tools._submit_command_impl("interrupt", {"terminal_id": "abcd1234"})
    assert result["success"] is True
    assert calls[0]["url"].endswith("/terminals/abcd1234/key")
    assert calls[0]["params"]["key"] == "C-c"


def test_submit_command_routes_shutdown_session_to_delete() -> None:
    """shutdown_session routes to DELETE /sessions/{name}."""

    calls: List[Dict[str, Any]] = []
    with patch.object(app_tools.requests, "delete", _capture_delete(calls)):
        result = app_tools._submit_command_impl("shutdown_session", {"session_name": "cao-x"})
    assert result["success"] is True
    assert calls[0]["url"].endswith("/sessions/cao-x")


def test_submit_command_pause_resume_unsupported() -> None:
    """pause/resume have no Backplane route -> structured unsupported result."""

    for kind in ("pause", "resume"):
        result = app_tools._submit_command_impl(kind, {"terminal_id": "abcd1234"})
        assert result["success"] is False
        assert result["error"] == "unsupported"


def test_submit_command_scope_deny_per_kind() -> None:
    """A granted set missing the required scope blocks the matching kind."""

    # read-only token: write kinds and admin kinds both blocked.
    with patch.object(app_tools, "get_scopes_for_local_token", return_value=["cao:read"]):
        assert app_tools._submit_command_impl("assign", {})["error"] == "scope cao:write required"
        assert (
            app_tools._submit_command_impl("shutdown_session", {})["error"]
            == "scope cao:admin required"
        )
    # write token: write kinds allowed (reach routing/validation) but admin denied.
    with patch.object(app_tools, "get_scopes_for_local_token", return_value=["cao:write"]):
        assert (
            app_tools._submit_command_impl("shutdown_session", {})["error"]
            == "scope cao:admin required"
        )
        assign_res = app_tools._submit_command_impl("assign", {})
        assert "missing required field" in assign_res["error"]  # passed scope, hit validation


def test_submit_command_denies_when_scope_missing() -> None:
    """A non-empty granted set missing the required scope blocks the command."""

    with patch.object(app_tools, "get_scopes_for_local_token", return_value=["cao:read"]):
        result = app_tools._submit_command_impl("shutdown_session", {})
    assert result["success"] is False
    assert "cao:admin" in result["error"]


def test_register_app_tools_disabled_returns_false(monkeypatch: pytest.MonkeyPatch) -> None:
    """With CAO_MCP_APPS_ENABLED unset, registration is a no-op returning False."""

    monkeypatch.delenv("CAO_MCP_APPS_ENABLED", raising=False)
    fake = _FakeMCP()
    assert app_tools.register_app_tools(fake) is False
    assert fake.registered == {}


def test_register_app_tools_enabled_sets_visibility(monkeypatch: pytest.MonkeyPatch) -> None:
    """When enabled, the five tools register with correct visibility annotations."""

    monkeypatch.setenv("CAO_MCP_APPS_ENABLED", "true")
    fake = _FakeMCP()
    assert app_tools.register_app_tools(fake) is True

    assert set(fake.registered) == {
        "render_dashboard",
        "render_agent_view",
        "cao_fetch_history",
        "subscribe_events",
        "render_graph_view",
        "submit_command",
    }
    assert fake.registered["render_dashboard"]["meta"]["ui"]["visibility"] == ["model", "app"]
    assert fake.registered["render_agent_view"]["meta"]["ui"]["visibility"] == ["model", "app"]
    assert fake.registered["cao_fetch_history"]["meta"]["ui"]["visibility"] == ["app"]
    assert fake.registered["subscribe_events"]["meta"]["ui"]["visibility"] == ["app"]
    assert fake.registered["submit_command"]["meta"]["ui"]["visibility"] == ["app"]
    # read tools carry a ui:// resource reference in their _meta.ui.resourceUri
    assert fake.registered["render_dashboard"]["meta"]["ui"]["resourceUri"] == "ui://cao/dashboard"
    # submit_command advertises its required scopes via _meta.ui
    assert fake.registered["submit_command"]["meta"]["ui"]["requiredScopes"] == [
        "cao:write",
        "cao:admin",
    ]


@pytest.mark.asyncio
async def test_real_server_hides_app_only_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    """A real FastMCP server does not list or run app-only tools, as on FastMCP 3."""

    from fastmcp import Client, FastMCP
    from fastmcp.exceptions import ToolError

    monkeypatch.setenv("CAO_MCP_APPS_ENABLED", "true")
    fake = _FakeMCP()
    assert app_tools.register_app_tools(fake) is True
    app_only = {
        name
        for name, entry in fake.registered.items()
        if "model" not in entry["meta"]["ui"]["visibility"]
    }
    assert app_only

    server = FastMCP("app-only-check")
    assert app_tools.register_app_tools(server) is True
    async with Client(server) as client:
        listed = {tool.name for tool in await client.list_tools()}
        assert set(fake.registered) - app_only <= listed
        assert listed.isdisjoint(app_only)
        for name in sorted(app_only):
            with pytest.raises(ToolError, match="Unknown tool"):
                await client.call_tool(name, {})


# ---------------------------------------------------------------------------
# Task 12.1 (Unit tier) — remaining choke-point matrix cells.
#
# Req 19.10: an empty agent name (create_session with a blank agent_profile) is
#            intercepted as a validation error before any Backplane call.
# Req 19.12: an oversized task payload is rejected at the choke point with a
#            structured warning rather than forwarded to the Backplane.


def test_submit_command_empty_agent_name_is_validation_error() -> None:
    """create_session with a blank agent_profile -> validation error (Req 19.10).

    The choke point must intercept the empty name and never reach routing/HTTP;
    we patch requests.post to fail loudly if it is called.
    """

    def _boom(*args: Any, **kwargs: Any):  # pragma: no cover - must not run
        raise AssertionError("routing should not be reached for an empty agent name")

    for blank in ("", "   "):
        with patch.object(app_tools.requests, "post", _boom):
            result = app_tools._submit_command_impl("create_session", {"agent_profile": blank})
        assert result["success"] is False
        assert "missing required field: agent_profile" in result["error"]


def test_submit_command_rejects_oversized_payload() -> None:
    """An oversized task payload is rejected before routing (Req 19.12).

    The size guard runs after the scope pre-check (default-off passes) and before
    routing, so an oversized message never reaches the Backplane.
    """

    def _boom(*args: Any, **kwargs: Any):  # pragma: no cover - must not run
        raise AssertionError("routing should not be reached for an oversized payload")

    huge = "x" * (app_tools.MAX_PAYLOAD_CHARS + 100)
    with patch.object(app_tools.requests, "post", _boom):
        result = app_tools._submit_command_impl(
            "send_message", {"terminal_id": "abcd1234", "message": huge}
        )
    assert result["success"] is False
    assert "payload too large" in result["error"]
    assert result["kind"] == "send_message"


def test_submit_command_accepts_payload_at_size_boundary() -> None:
    """A payload just under the cap passes the size guard and reaches routing."""

    calls: List[Dict[str, Any]] = []
    # Leave headroom for the JSON envelope (keys/quotes/braces) around the message.
    message = "y" * (app_tools.MAX_PAYLOAD_CHARS - 200)
    with patch.object(app_tools.requests, "post", _capture_post(calls)):
        result = app_tools._submit_command_impl(
            "send_message", {"terminal_id": "abcd1234", "message": message}
        )
    assert result["success"] is True
    assert calls[0]["url"].endswith("/terminals/abcd1234/inbox/messages")


def test_payload_too_large_helper_is_serialized_size_not_field_count() -> None:
    """The size cap is measured on the serialized payload, catching any big field."""

    assert app_tools._payload_too_large({"message": "ok"}) is None
    big_list = {"allowed_tools": ["t" * 100 for _ in range(400)]}
    assert app_tools._payload_too_large(big_list) is not None


# --- _extract_error_detail -------------------------------------------------


def test_extract_error_detail_non_json_returns_fallback() -> None:
    resp = MagicMock()
    resp.json.side_effect = ValueError("not json")
    assert app_tools._extract_error_detail(resp, "fallback") == "fallback"


def test_extract_error_detail_uses_detail_field() -> None:
    resp = MagicMock()
    resp.json.return_value = {"detail": "boom"}
    assert app_tools._extract_error_detail(resp, "fallback") == "boom"


def test_extract_error_detail_non_dict_or_empty_returns_fallback() -> None:
    resp = MagicMock()
    resp.json.return_value = ["not", "a", "dict"]
    assert app_tools._extract_error_detail(resp, "fallback") == "fallback"
    resp.json.return_value = {"detail": ""}
    assert app_tools._extract_error_detail(resp, "fallback") == "fallback"


# --- async tool wrappers delegate to their _impl functions -----------------


@pytest.mark.asyncio
async def test_async_tool_wrappers_delegate_to_impls(monkeypatch: pytest.MonkeyPatch) -> None:
    """The registered async tools are thin wrappers over the tested _impl funcs."""

    monkeypatch.setenv("CAO_MCP_APPS_ENABLED", "true")
    fake = _FakeMCP()
    assert app_tools.register_app_tools(fake) is True
    reg = {name: entry["fn"] for name, entry in fake.registered.items()}

    with patch.object(app_tools, "_render_dashboard_impl", return_value={"v": "dash"}):
        assert await reg["render_dashboard"]() == {"v": "dash"}
    with patch.object(app_tools, "_render_agent_view_impl", return_value={"v": "agent"}) as m:
        assert await reg["render_agent_view"]("t1") == {"v": "agent"}
        m.assert_called_once_with("t1")
    with patch.object(app_tools, "_cao_fetch_history_impl", return_value={"events": []}):
        assert await reg["cao_fetch_history"](limit=5) == {"events": []}
    with patch.object(app_tools, "_subscribe_events_impl", return_value={"sse_url": "/events"}):
        assert await reg["subscribe_events"]() == {"sse_url": "/events"}
    with patch.object(app_tools, "_submit_command_impl", return_value={"success": True}) as m:
        assert await reg["submit_command"]("send_message", {"x": 1}) == {"success": True}
        m.assert_called_once_with("send_message", {"x": 1})


@pytest.mark.asyncio
async def test_cao_fetch_history_http_call_runs_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The blocking GET /events/history must not run on the MCP event loop thread."""

    monkeypatch.setenv("CAO_MCP_APPS_ENABLED", "true")
    fake = _FakeMCP()
    assert app_tools.register_app_tools(fake) is True
    tool = fake.registered["cao_fetch_history"]["fn"]

    loop_thread = threading.get_ident()
    call_threads: List[int] = []

    def _record_thread(url: str, params=None, headers=None, timeout=None):
        call_threads.append(threading.get_ident())
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = {"events": []}
        return resp

    with patch.object(app_tools.requests, "get", _record_thread):
        assert await tool(limit=5) == {"events": []}

    assert len(call_threads) == 1
    assert call_threads[0] != loop_thread, "requests.get ran on the event loop thread"


# ---------------------------------------------------------------------------
# H3 — internal MCP->API auth: bearer forwarding + missing-token error.


def test_auth_headers_empty_when_no_local_bearer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default-off: no Authorization header is built for the internal hop."""

    monkeypatch.setattr(app_tools, "get_local_bearer", lambda: None)
    assert app_tools._auth_headers() == {}


def test_auth_headers_set_when_local_bearer_present(monkeypatch: pytest.MonkeyPatch) -> None:
    """With a local token, the internal hop carries a bearer Authorization header."""

    monkeypatch.setattr(app_tools, "get_local_bearer", lambda: "machine-token")
    assert app_tools._auth_headers() == {"Authorization": "Bearer machine-token"}


def test_post_json_forwards_bearer_header(monkeypatch: pytest.MonkeyPatch) -> None:
    """_post_json attaches the bearer header when a local token is configured."""

    captured: Dict[str, Any] = {}

    def _fake_post(url, params=None, headers=None, timeout=None):  # noqa: ANN001
        captured["headers"] = headers
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = {}
        return resp

    monkeypatch.setattr(app_tools, "get_local_bearer", lambda: "machine-token")
    monkeypatch.setattr(app_tools.requests, "post", _fake_post)
    app_tools._post_json("/sessions", {"agent_profile": "dev"})
    assert captured["headers"] == {"Authorization": "Bearer machine-token"}


def test_post_json_no_header_default_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default-off: _post_json sends headers=None (byte-for-byte unchanged)."""

    captured: Dict[str, Any] = {}

    def _fake_post(url, params=None, headers=None, timeout=None):  # noqa: ANN001
        captured["headers"] = headers
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = {}
        return resp

    monkeypatch.setattr(app_tools, "get_local_bearer", lambda: None)
    monkeypatch.setattr(app_tools.requests, "post", _fake_post)
    app_tools._post_json("/sessions", {"agent_profile": "dev"})
    assert captured["headers"] is None


def test_get_json_and_delete_json_forward_bearer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reads and deletes both carry the bearer when configured (consistent hop)."""

    seen: Dict[str, Any] = {}

    def _fake_get(url, params=None, headers=None, timeout=None):  # noqa: ANN001
        seen["get"] = headers
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = []
        return resp

    def _fake_delete(url, headers=None, timeout=None):  # noqa: ANN001
        seen["delete"] = headers
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = {}
        return resp

    monkeypatch.setattr(app_tools, "get_local_bearer", lambda: "tok")
    monkeypatch.setattr(app_tools.requests, "get", _fake_get)
    monkeypatch.setattr(app_tools.requests, "delete", _fake_delete)
    app_tools._get_json("/sessions")
    app_tools._delete_json("/sessions/cao-x")
    assert seen["get"] == {"Authorization": "Bearer tok"}
    assert seen["delete"] == {"Authorization": "Bearer tok"}


def test_submit_command_auth_enabled_without_local_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """Auth on + no local token -> structured misconfig error, never routed."""

    monkeypatch.setenv("AUTH0_DOMAIN", "example.auth0.com")
    monkeypatch.delenv("CAO_AUTH_LOCAL_TOKEN", raising=False)
    # The scope pre-check must PASS (full set) so the misconfig check is what
    # blocks; patch it explicitly to avoid touching a real JWKS.
    monkeypatch.setattr(
        app_tools, "get_scopes_for_local_token", lambda: ["cao:read", "cao:write", "cao:admin"]
    )

    def _boom(*args: Any, **kwargs: Any):  # pragma: no cover - must not run
        raise AssertionError("routing must not be reached when the token is missing")

    monkeypatch.setattr(app_tools.requests, "post", _boom)
    result = app_tools._submit_command_impl("create_session", {"agent_profile": "dev"})
    assert result["success"] is False
    assert result["kind"] == "create_session"
    assert "CAO_AUTH_LOCAL_TOKEN" in result["error"]


# ---------------------------------------------------------------------------
# render_graph_view — B4 graph renderer tool wrapping GET /graph/{provider}.


def test_render_graph_view_wraps_get_json_with_params() -> None:
    """render_graph_view calls _get_json with the provider path and scope/scope_id params."""

    captured: Dict[str, Any] = {}

    def _fake_get_json(path: str, **params: Any) -> Any:
        captured["path"] = path
        captured["params"] = params
        return {"nodes": [], "edges": [], "meta": {}}

    with patch.object(app_tools, "_get_json", _fake_get_json):
        result = app_tools._render_graph_view_impl("memory", scope="global", scope_id="s1")

    assert captured["path"] == "/graph/memory"
    assert captured["params"] == {"scope": "global", "scope_id": "s1"}
    assert result == {"nodes": [], "edges": [], "meta": {}}


def test_render_graph_view_propagates_http_error() -> None:
    """A requests.HTTPError from _get_json propagates out of render_graph_view (no swallow)."""

    def _boom(path: str, **params: Any) -> Any:
        raise app_tools.requests.HTTPError("boom")

    with patch.object(app_tools, "_get_json", _boom):
        with pytest.raises(app_tools.requests.HTTPError):
            app_tools._render_graph_view_impl("memory")


def test_register_app_tools_registers_render_graph_view(monkeypatch: pytest.MonkeyPatch) -> None:
    """render_graph_view registers with model+app visibility and the graph resource URI."""

    monkeypatch.setenv("CAO_MCP_APPS_ENABLED", "true")
    fake = _FakeMCP()
    assert app_tools.register_app_tools(fake) is True

    assert "render_graph_view" in fake.registered
    meta = fake.registered["render_graph_view"]["meta"]["ui"]
    assert meta["visibility"] == ["model", "app"]
    assert meta["resourceUri"] == "ui://cao/graph"
    assert meta["requiredScopes"] == []


@pytest.mark.asyncio
async def test_render_graph_view_tool_delegates_to_impl(monkeypatch: pytest.MonkeyPatch) -> None:
    """The registered async render_graph_view tool is a thin wrapper over the _impl."""

    monkeypatch.setenv("CAO_MCP_APPS_ENABLED", "true")
    fake = _FakeMCP()
    assert app_tools.register_app_tools(fake) is True
    reg = {name: entry["fn"] for name, entry in fake.registered.items()}

    with patch.object(app_tools, "_render_graph_view_impl", return_value={"nodes": []}) as mocked:
        assert await reg["render_graph_view"]("memory", scope="global") == {"nodes": []}
        mocked.assert_called_once_with("memory", scope="global", scope_id=None)


def test_submit_command_forwards_bearer_when_token_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Auth on + local token -> command routes and carries the bearer header."""

    monkeypatch.setenv("AUTH0_DOMAIN", "example.auth0.com")
    monkeypatch.setenv("CAO_AUTH_LOCAL_TOKEN", "local-machine-token")
    # Avoid a real JWKS round-trip during the UX scope pre-check.
    monkeypatch.setattr(
        app_tools, "get_scopes_for_local_token", lambda: ["cao:read", "cao:write", "cao:admin"]
    )

    captured: Dict[str, Any] = {}

    def _fake_post(url, params=None, headers=None, timeout=None):  # noqa: ANN001
        captured["headers"] = headers
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = {"id": "t1", "session_name": "cao-x"}
        return resp

    monkeypatch.setattr(app_tools.requests, "post", _fake_post)
    result = app_tools._submit_command_impl("create_session", {"agent_profile": "dev"})
    assert result["success"] is True
    assert captured["headers"] == {"Authorization": "Bearer local-machine-token"}


def _post_answering(body: Dict[str, Any], recorder: List[Dict[str, Any]]):
    def _fake_post(url: str, params=None, headers=None, timeout=None):
        recorder.append({"url": url, "params": params, "timeout": timeout})
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        resp.json.return_value = dict(body)
        return resp

    return _fake_post


@pytest.mark.parametrize("mcp_timeout", [30, 1000], ids=["mcp-shorter", "mcp-longer"])
def test_operator_send_message_waits_past_the_outcome_bound(mcp_timeout) -> None:
    """F6: the inbox POST can wait INBOX_DELIVERY_OUTCOME_WAIT for its outcome."""
    from cli_agent_orchestrator.constants import INBOX_DELIVERY_OUTCOME_WAIT

    calls: List[Dict[str, Any]] = []
    with (
        patch.object(
            app_tools.requests,
            "post",
            _post_answering({"success": True, "delivery": "delivered"}, calls),
        ),
        patch(
            "cli_agent_orchestrator.utils.orchestration.get_server_settings",
            return_value={"provider_init_timeout": 60, "mcp_request_timeout": mcp_timeout},
        ),
    ):
        app_tools._submit_command_impl("send_message", {"terminal_id": "abcd1234", "message": "hi"})
    timeout = calls[0]["timeout"]
    read_timeout = timeout[-1] if isinstance(timeout, tuple) else timeout
    assert read_timeout >= INBOX_DELIVERY_OUTCOME_WAIT + 10
    assert read_timeout >= mcp_timeout
    assert calls[0]["params"]["wait_for_outcome"] == "true", "the long timeout needs the long wait"


@pytest.mark.parametrize(
    "body",
    [
        {"success": True, "message_id": 7, "delivery": "delivered", "error": None},
        {"success": True, "message_id": 7, "delivery": "queued", "error": None},
        {"success": False, "message_id": 7, "delivery": "failed", "error": "lost read"},
        {"success": False, "message_id": 7, "delivery": "uncertain", "error": "lost send"},
    ],
    ids=["delivered", "queued", "failed", "uncertain"],
)
def test_operator_send_message_carries_the_post_outcome(body: Dict[str, Any]) -> None:
    """F6: the result says what the POST said, success false included."""
    calls: List[Dict[str, Any]] = []
    with patch.object(app_tools.requests, "post", _post_answering(body, calls)):
        result = app_tools._submit_command_impl(
            "send_message", {"terminal_id": "abcd1234", "message": "hi"}
        )
    assert result["success"] is body["success"]
    assert result["delivery"] == body["delivery"]
    assert result["error"] == body["error"]
    assert result["kind"] == "send_message"


# --- HTTP-backed tools must not block the MCP event loop (issue #1839) ------


def _registered_tool(name: str):
    """Register the app tools on a fake MCP (apps enabled) and return one tool."""

    fake = _FakeMCP()
    assert app_tools.register_app_tools(fake) is True
    return fake.registered[name]["fn"]


def _ok_response(payload: Any) -> MagicMock:
    resp = MagicMock()
    resp.raise_for_status.return_value = None
    resp.json.return_value = payload
    return resp


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_name, args, http_method",
    [
        ("render_dashboard", (), "get"),
        ("render_agent_view", ("t1",), "get"),
        ("render_graph_view", ("memory",), "get"),
        ("submit_command", ("interrupt", {"terminal_id": "t1"}), "post"),
    ],
)
async def test_app_tool_http_call_runs_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    args: tuple,
    http_method: str,
) -> None:
    """Each tool's blocking requests call must not run on the event-loop thread.

    Fails if a tool goes back to calling its ``_impl`` directly, because then
    ``requests.get`` / ``requests.post`` runs on the loop thread.
    """

    monkeypatch.setenv("CAO_MCP_APPS_ENABLED", "true")
    tool = _registered_tool(tool_name)

    loop_thread = threading.get_ident()
    call_threads: List[int] = []

    def _record_thread(url: str, params=None, headers=None, timeout=None):
        call_threads.append(threading.get_ident())
        # The /sessions routes return lists; every other route here returns a dict.
        return _ok_response([] if "/sessions" in url else {})

    monkeypatch.setattr(app_tools.requests, http_method, _record_thread)
    await tool(*args)

    assert call_threads, f"{tool_name} made no requests.{http_method} call"
    assert all(
        t != loop_thread for t in call_threads
    ), f"{tool_name}: requests.{http_method} ran on the event loop thread"


@pytest.mark.asyncio
async def test_two_app_tools_run_concurrently(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two tools under gather have their HTTP calls in flight at the same time.

    Each patched request waits on a shared ``Barrier(2)``. The barrier only
    opens when both calls are waiting at once, so it passes only if the tools
    do not block the event loop. Run one after another (or on the loop thread)
    the first call times out and raises ``BrokenBarrierError``.
    """

    monkeypatch.setenv("CAO_MCP_APPS_ENABLED", "true")
    graph = _registered_tool("render_graph_view")
    submit = _registered_tool("submit_command")

    barrier = threading.Barrier(2, timeout=5)

    def _meet(url: str, params=None, headers=None, timeout=None):
        barrier.wait()
        return _ok_response({})

    monkeypatch.setattr(app_tools.requests, "get", _meet)
    monkeypatch.setattr(app_tools.requests, "post", _meet)

    await asyncio.gather(
        graph("memory"),
        submit("interrupt", {"terminal_id": "t1"}),
    )
