"""A terminal whose stored row cannot be read is a 500, never a 404.

``JSONDecodeError`` and pydantic's ``ValidationError`` are both ``ValueError``,
which the terminal routes map to 404. So one damaged column made a live worker
look deleted, and ``cao launch``, which stops polling on a 4xx, gave up on it.
These tests damage a real row and read it back through the real routes.
"""

import json
import threading
import time

import click
import pytest
import uvicorn
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect

from cli_agent_orchestrator.api.main import _idempotent_create_failed_response, app
from cli_agent_orchestrator.backends.base import InputNotSentError
from cli_agent_orchestrator.clients import database as db
from cli_agent_orchestrator.plugins import PluginRegistry
from cli_agent_orchestrator.services import terminal_service
from cli_agent_orchestrator.utils import orchestration
from cli_agent_orchestrator.utils import terminal as terminal_utils
from cli_agent_orchestrator.utils.start_failure import (
    StartFailure,
    StartReason,
    provider_not_ready_error,
    start_failure_of,
)

_SESSION = "cao-damaged"
_ID = "aaaa0001"
_MISSING = "aaaa0002"
_HEALTHY = "aaaa0003"

# Not ``initial_delivery``: CAO reads and repairs a damaged one (#2125), so only the
# routes that return the record refuse it.
_JSON_COLUMNS = (
    "allowed_tools",
    "delegate_tools",
    "group",
    "metadata",
    "deferred_init_failure",
    "memory_briefing",
)


@pytest.fixture
def engine(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'damaged.db'}")
    db.Base.metadata.create_all(engine)
    monkeypatch.setattr(db, "SessionLocal", sessionmaker(bind=engine))
    db.create_terminal(_ID, _SESSION, "w1", "claude_code", "dev")
    yield engine
    engine.dispose()


def _store(engine, column, value, terminal_id=_ID):
    """Write ``value`` as it is, past the encoding CAO's own writers apply."""
    names = {c.key: c.name for c in db.TerminalModel.__table__.columns}
    if column not in names.values():
        column = db.TerminalModel.__mapper__.attrs[f"{column}_json"].columns[0].name
    with engine.begin() as conn:
        updated = conn.execute(
            text(f'UPDATE terminals SET "{column}" = :value WHERE id = :id'),
            {"value": value, "id": terminal_id},
        )
    assert updated.rowcount == 1


def _assert_unreadable(response, column):
    assert response.status_code == 500, response.text
    expected = f"Terminal '{_ID}' exists but its stored row cannot be read: {column}"
    assert expected in response.json()["detail"]


_TOO_DEEP = "[" * 100_000 + "]" * 100_000


@pytest.mark.parametrize("value", ["{not json", _TOO_DEEP], ids=["malformed", "too deep"])
@pytest.mark.parametrize("column", _JSON_COLUMNS)
def test_undecodable_json_is_500_and_names_the_column(client, engine, column, value):
    _store(engine, column, value)
    response = client.get(f"/terminals/{_ID}")
    _assert_unreadable(response, f"{column} is not valid JSON")


@pytest.mark.parametrize("value", ["not a date", 5])
def test_undecodable_timestamp_is_500(client, engine, value):
    _store(engine, "last_active", value)
    _assert_unreadable(client.get(f"/terminals/{_ID}"), "last_active is not a valid timestamp")


@pytest.mark.parametrize(
    "column, value",
    [
        ("initial_delivery", '["delivered"]'),
        ("initial_delivery", "{not json"),
        ("initial_delivery", _TOO_DEEP),
        ("initial_delivery", ""),
        ("initial_delivery", "null"),
        ("initial_delivery", b'{"state": "pending"}'),
        ("group", '{"tenant": 1}'),
        ("metadata", "[1]"),
        ("provider", "no_such_provider"),
        ("tmux_session", b"\xff"),
        ("tmux_window", b"\xff"),
    ],
    ids=lambda value: "too deep" if value == _TOO_DEEP else None,
)
def test_row_that_fails_the_model_is_500_and_names_the_column(client, engine, column, value):
    _store(engine, column, value)
    response = client.get(f"/terminals/{_ID}")
    _assert_unreadable(response, f"{column}: ")


_ROUTES = [
    ("GET", "", {}),
    ("GET", "/siblings", {}),
    ("GET", "/working-directory", {}),
    ("GET", "/output", {}),
    ("GET", "/answer-options", {}),
    ("POST", "/input", {"params": {"message": "hello"}}),
    ("POST", "/key", {"params": {"key": "Enter"}}),
    ("POST", "/exit", {}),
    ("POST", "/reattach", {}),
    ("PATCH", "/description", {"json": {"description": "new"}}),
    ("POST", "/inbox/messages/read", {"json": {"ids": [1]}}),
]


_DAMAGE = [
    ("metadata", "{not json"),
    ("metadata", _TOO_DEEP),
    ("last_active", "not a date"),
    ("last_active", 5),
]


@pytest.mark.parametrize(
    "column, value", _DAMAGE, ids=["malformed", "too deep", "bad date", "number"]
)
@pytest.mark.parametrize("method, suffix, kwargs", _ROUTES)
def test_every_route_that_reads_the_row_tells_damaged_from_missing(
    client, engine, method, suffix, kwargs, column, value
):
    _store(engine, column, value)
    _assert_unreadable(client.request(method, f"/terminals/{_ID}{suffix}", **kwargs), column)
    assert db.terminal_exists(_ID)

    missing = client.request(method, f"/terminals/{_MISSING}{suffix}", **kwargs)
    assert missing.status_code == 404, missing.text


def test_delete_of_a_damaged_row_is_500_and_keeps_it(client, engine):
    """A missing row answers 409 here (cleanup deferred), so only the damaged one is compared."""
    _store(engine, "metadata", "{not json")
    _assert_unreadable(client.delete(f"/terminals/{_ID}"), "metadata")
    assert db.terminal_exists(_ID)


def test_a_damaged_first_task_record_fails_only_the_routes_that_return_it(client, engine):
    _store(engine, "initial_delivery", "{not json")
    _assert_unreadable(client.get(f"/terminals/{_ID}"), "initial_delivery: ")
    assert client.get(f"/terminals/{_ID}/siblings").status_code == 200
    # Read, then refused on its own merits: no tmux session exists in this test.
    reattach = client.post(f"/terminals/{_ID}/reattach")
    assert reattach.status_code == 409, reattach.text
    assert client.delete(f"/terminals/{_ID}").status_code == 200
    assert not db.terminal_exists(_ID)


@pytest.mark.parametrize("column, value", [("deferred_init_failure", "{"), ("last_active", "x")])
def test_reattach_ignores_damage_in_another_terminals_row(client, engine, column, value):
    db.create_terminal(_HEALTHY, _SESSION, "w2", "claude_code", "dev")
    _store(engine, column, value)
    response = client.post(f"/terminals/{_HEALTHY}/reattach")
    # Read, then refused on its own merits: no tmux session exists in this test.
    assert response.status_code == 409, response.text
    assert f"terminal {_HEALTHY} has no live window" in response.json()["detail"]


@pytest.mark.parametrize("column", [*_JSON_COLUMNS, "last_active"])
def test_reattach_refuses_damage_in_any_column(client, engine, column):
    """Even one it does not use: status detection after it reads the whole row.

    Re-attached anyway, the terminal answered 200 and stayed ``unknown``.
    """
    _store(engine, column, "{not json")
    _assert_unreadable(client.post(f"/terminals/{_ID}/reattach"), column)


def test_keyed_replay_of_a_damaged_row_keeps_the_mapping(client, engine, monkeypatch):
    """Read as missing, the key was released and a retry created a second worker."""
    monkeypatch.setattr(terminal_service, "_scoped_idempotency_key", lambda key, _print: key)
    with db.SessionLocal() as session:
        session.add(db.IdempotencyKeyModel(key="job-1", terminal_id=_ID, request_fingerprint="f"))
        session.commit()
    _store(engine, "metadata", "{not json")

    response = client.post(
        "/sessions",
        params={
            "provider": "claude_code",
            "agent_profile": "dev",
            "idempotency_key": "job-1",
            "lookup_only": "true",
        },
    )

    _assert_unreadable(response, "metadata")
    assert db.get_idempotency_record("job-1").terminal_id == _ID


def test_failed_replay_of_a_damaged_row_says_to_repair_it_not_to_delete_it(client, engine):
    _store(engine, "metadata", "{not json")
    error = terminal_service._failed_replay_error(_ID, "job-1", RuntimeError("init failed"))
    assert error.terminal_id == _ID
    assert "init failed" in error.detail
    assert "cannot be deleted until it is repaired" in error.detail
    assert "metadata is not valid JSON" in error.detail
    assert "delete it using this terminal_id" not in error.detail
    # The advice it replaces does not work.
    assert client.delete(f"/terminals/{_ID}").status_code == 500


def test_failed_replay_of_a_damaged_row_keeps_the_first_tries_start_reason(engine):
    """The 424 for a damaged retained row still says why the original start failed."""
    _store(engine, "metadata", "{not json")
    cause = provider_not_ready_error(
        "Codex initialization timed out after 60s", provider="codex", follows_init_timeout=True
    )
    error = terminal_service._failed_replay_error(_ID, "job-1", cause)
    assert "cannot be deleted until it is repaired" in error.detail
    expected = StartFailure(
        StartReason.PROVIDER_NOT_READY, provider="codex", init_timeout_follows_setting=True
    )
    assert start_failure_of(error) == expected
    response = _idempotent_create_failed_response(error)
    assert response.status_code == 424
    for name, value in expected.as_headers().items():
        assert response.headers[name] == value
    assert response.headers["X-CAO-Start-Reason"] == "provider_not_ready"


def test_failed_replay_of_a_readable_retained_row_still_says_to_delete_it(engine):
    error = terminal_service._failed_replay_error(_ID, "job-1", RuntimeError("init failed"))
    assert error.terminal_id == _ID
    assert "delete it using this terminal_id" in error.detail


def test_input_to_a_damaged_row_can_be_retried(engine):
    """A damaged row is not a missing one, for which the inbox fails the message at once.

    It is retried instead, up to the inbox's limit of attempts, and then fails for good.
    """
    _store(engine, "metadata", "{not json")
    with pytest.raises(InputNotSentError, match="cannot be read") as caught:
        terminal_service.dispatch_input(_ID, "hello")
    assert not isinstance(caught.value, terminal_service.TerminalRowMissingError)


@pytest.fixture
def server_url(engine, monkeypatch):
    """The real app on a loopback port, so the CLI polls it over real HTTP."""
    monkeypatch.setattr(app.state, "plugin_registry", PluginRegistry(), raising=False)
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, lifespan="off", log_level="error")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "server did not start"
        time.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    for module in (terminal_utils, orchestration):
        monkeypatch.setattr(module, "API_BASE_URL", f"http://127.0.0.1:{port}")
    yield f"127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=10)
    assert not thread.is_alive()


@pytest.mark.parametrize("damage", ["{not json", '["pending"]'])
def test_launch_keeps_polling_a_damaged_row_until_it_reads_again(
    engine, server_url, monkeypatch, damage
):
    """``cao launch`` waits in ``wait_for_initial_delivery``: a 500 is retried, a 4xx is final."""
    _store(engine, "initial_delivery", damage)
    statuses = []
    real_get = terminal_utils.api_http.get

    def recording_get(*args, **kwargs):
        response = real_get(*args, **kwargs)
        statuses.append(response.status_code)
        if len(statuses) == 2:  # the delivery settles and heals the row
            _store(engine, "initial_delivery", '{"state": "delivered"}')
        return response

    monkeypatch.setattr(terminal_utils.api_http, "get", recording_get)
    payload = terminal_utils.wait_for_initial_delivery(_ID, timeout=30, polling_interval=0.01)

    assert payload["initial_delivery"] == {"state": "delivered"}
    assert statuses == [500, 500, 200]


def test_launch_still_stops_at_once_on_a_missing_row(server_url):
    with pytest.raises(click.ClickException, match="Failed to poll terminal delivery state: 404"):
        terminal_utils.wait_for_initial_delivery(_MISSING, timeout=30, polling_interval=0.01)


@pytest.mark.parametrize("damage", ["{not json", '["pending"]'])
def test_mcp_ownership_check_refuses_a_damaged_target(engine, server_url, monkeypatch, damage):
    """Who created the target cannot be read, so the check fails closed, as for a stranger."""
    monkeypatch.setenv("CAO_TERMINAL_ID", _HEALTHY)
    db.create_terminal(_HEALTHY, _SESSION, "w2", "claude_code", "dev")
    _store(engine, "caller_id", _HEALTHY)
    assert orchestration._target_binding_denial(_ID) is None

    _store(engine, "initial_delivery", damage)
    result = orchestration._delete_terminal_impl(_ID)

    assert result["success"] is False
    assert f"Could not verify that terminal {_HEALTHY} may act on terminal {_ID}" in str(result)
    assert "refusing" in str(result)
    assert db.terminal_exists(_ID)
    assert orchestration._target_binding_denial(_MISSING) is None


def _send_by_id(receiver):
    """Send to ``receiver`` by id; the result, and the senders found in its inbox."""
    result = orchestration._send_message_impl(receiver, "done")
    with db.SessionLocal() as session:
        stored = session.query(db.InboxModel).filter_by(receiver_id=receiver).all()
        return result, [row.sender_id for row in stored]


@pytest.mark.parametrize("column, damage", [("metadata", "{no"), ("initial_delivery", '["x"]')])
def test_worker_can_reply_by_id_to_a_supervisor_whose_row_is_damaged(
    engine, server_url, monkeypatch, column, damage
):
    """The worker's own row names its supervisor, so the supervisor's row is not needed."""
    db.create_terminal(_HEALTHY, _SESSION, "w2", "claude_code", "dev", caller_id=_ID)
    monkeypatch.setenv("CAO_TERMINAL_ID", _HEALTHY)
    _store(engine, column, damage)

    result, senders = _send_by_id(_ID)

    assert result["success"] is True, result
    assert senders == [_HEALTHY]


def test_reply_to_a_supervisor_with_a_damaged_last_active_is_not_stored(
    engine, server_url, client, monkeypatch
):
    """The ownership check passes, but the inbox route reads ``last_active`` and answers 404.

    Pinned as it is (docs/api.md, "Sessions and terminals"), not as it should be.
    """
    db.create_terminal(_HEALTHY, _SESSION, "w2", "claude_code", "dev", caller_id=_ID)
    monkeypatch.setenv("CAO_TERMINAL_ID", _HEALTHY)
    _store(engine, "last_active", "not a date")

    assert orchestration._target_binding_denial(_ID, allow_parent=True) is None
    result, senders = _send_by_id(_ID)

    assert result["success"] is False
    assert f"Failed to deliver to terminal {_ID}: Invalid isoformat string" in result["error"]
    assert senders == []
    response = client.post(
        f"/terminals/{_ID}/inbox/messages", params={"sender_id": _HEALTHY, "message": "done"}
    )
    assert response.status_code == 404, response.text


@pytest.mark.parametrize("own_row", ["names another supervisor", "is damaged too"])
def test_reply_to_a_damaged_row_is_refused_when_the_relation_is_not_proven(
    engine, server_url, monkeypatch, own_row
):
    caller_id = _ID if own_row == "is damaged too" else "aaaa0009"
    db.create_terminal(_HEALTHY, _SESSION, "w2", "claude_code", "dev", caller_id=caller_id)
    monkeypatch.setenv("CAO_TERMINAL_ID", _HEALTHY)
    _store(engine, "metadata", "{no")
    if own_row == "is damaged too":
        _store(engine, "metadata", "{no", terminal_id=_HEALTHY)

    result, senders = _send_by_id(_ID)

    assert result["success"] is False
    assert "Could not verify" in result["error"] and "refusing" in result["error"]
    assert senders == []


def test_message_to_an_own_worker_does_not_need_the_supervisors_row(
    engine, server_url, monkeypatch
):
    """The worker's row proves this one, so damage in the caller's own row does not refuse it."""
    db.create_terminal(_HEALTHY, _SESSION, "w2", "claude_code", "dev", caller_id=_ID)
    monkeypatch.setenv("CAO_TERMINAL_ID", _ID)
    _store(engine, "metadata", "{no")

    result, senders = _send_by_id(_HEALTHY)

    assert result["success"] is True, result
    assert senders == [_ID]


@pytest.mark.parametrize("column, damage", [("metadata", "{no"), ("last_active", "nope")])
def test_websocket_attach_to_a_damaged_row_is_rejected_and_logged(
    engine, server_url, caplog, column, damage
):
    """The handler also gets WebSocket connections, which have no ``method``."""
    _store(engine, column, damage)

    with pytest.raises(InvalidStatus) as rejected:
        with connect(f"ws://{server_url}/terminals/{_ID}/ws"):
            pass

    response = rejected.value.response
    assert response.status_code == 500
    expected = f"Terminal '{_ID}' exists but its stored row cannot be read: {column}"
    assert expected in json.loads(response.body)["detail"]
    assert f"WebSocket /terminals/{_ID}/ws failed: {expected}" in caplog.text
    assert "AttributeError" not in caplog.text


def test_http_request_for_a_damaged_row_is_logged_with_its_method(client, engine, caplog):
    _store(engine, "metadata", "{no")
    _assert_unreadable(client.get(f"/terminals/{_ID}/siblings"), "metadata")
    assert f"GET /terminals/{_ID}/siblings failed: Terminal '{_ID}' exists" in caplog.text
