"""Hermes host for the CAO Shelf backend.

The engine tests live with the Kiro Crew app and import ``cao_shelf`` from that
tree. These tests cover only the FastAPI routes added for Hermes.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

DASHBOARD = Path(__file__).resolve().parents[1] / "dashboard"
sys.path.insert(0, str(DASHBOARD))

import plugin_api  # noqa: E402


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("CAO_SHELF_DATA_DIR", str(tmp_path))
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


def test_since_must_be_a_revision(client):
    response = client.get("/api/plugins/cao-shelf/shelf", params={"since": "no"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_request"
