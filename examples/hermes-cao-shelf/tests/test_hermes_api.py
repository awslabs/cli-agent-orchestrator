"""Hermes host for the CAO Shelf backend.

The engine tests live with the Kiro Crew app and import ``cao_shelf`` from that
tree. These tests cover only the FastAPI routes added for Hermes.
"""

from __future__ import annotations

import asyncio
import socket
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

DASHBOARD = Path(__file__).resolve().parents[1] / "dashboard"
sys.path.insert(0, str(DASHBOARD))

import plugin_api  # noqa: E402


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

    def start(self, body):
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
    "path",
    [
        "/sessions/payments-fix/ask",
        "/terminals/t1/answer",
        "/sessions",
        "/stop/plan",
        "/stop/execute",
    ],
)
def test_write_routes_call_cao_off_the_event_loop(client, fake_actions, path):
    response = client.post(f"/api/plugins/cao-shelf{path}", json={"k": "v"})
    assert response.status_code in (200, 201)
    [(_name, body, on_loop)] = fake_actions.calls
    assert body == {"k": "v"}
    assert on_loop is False


def test_an_empty_body_is_an_empty_object(client, fake_actions):
    response = client.post("/api/plugins/cao-shelf/stop/plan")
    assert response.status_code == 200
    assert fake_actions.calls[0][1] == {}


def test_an_unexpected_error_keeps_the_envelope(client, monkeypatch):
    class Broken(_FakeActions):
        def ask(self, session, body):
            raise KeyError("boom")

    monkeypatch.setattr(plugin_api, "runtime", lambda: (None, None, None, Broken()))
    response = client.post("/api/plugins/cao-shelf/sessions/payments-fix/ask", json={})
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "internal"
