"""Journal read surface remains independent of the AG-UI ring."""

import asyncio

import pytest

from cli_agent_orchestrator.services import event_store


def test_journal_cursor_and_prefix(client):
    start = event_store.append(
        "session.created", payload={}, subject_type="session", subject_id="test"
    )
    assert start is not None
    response = client.get("/journal", params={"after": start - 1, "kind": "session.*"})
    assert response.status_code == 200
    assert any(event["seq"] == start for event in response.json()["events"])
    assert response.json()["next_after"] >= start


def test_journal_rejects_invalid_cursor(client):
    assert client.get("/journal", params={"after": -1}).status_code == 422
    assert client.get("/journal", params={"after": 2**63}).status_code == 422


def test_journal_rejects_invalid_time(client):
    assert client.get("/journal", params={"since": "not-a-timestamp"}).status_code == 422


@pytest.mark.parametrize(
    ("field", "timestamp"),
    [
        ("since", "0001-01-01T00:00:00+01:00"),
        ("until", "9999-12-31T23:59:59-01:00"),
    ],
)
def test_journal_rejects_out_of_range_time(client, field, timestamp):
    assert client.get("/journal", params={field: timestamp}).status_code == 422


@pytest.mark.asyncio
async def test_daily_event_sweep_continues_after_failure(monkeypatch):
    from cli_agent_orchestrator.api import main

    attempts = 0

    def failing_sweep(**kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            raise asyncio.CancelledError()
        raise RuntimeError("failed sweep")

    async def next_iteration(_seconds):
        assert attempts == 1

    async def run_sweep(func, **kwargs):
        func(**kwargs)

    monkeypatch.setattr(event_store, "sweep", failing_sweep)
    monkeypatch.setattr(
        main.settings_service,
        "get_event_settings",
        lambda: {"retention_days": 30, "retention_max_rows": 100},
    )
    monkeypatch.setattr(main.asyncio, "to_thread", run_sweep)
    monkeypatch.setattr(main.asyncio, "sleep", next_iteration)
    with pytest.raises(asyncio.CancelledError):
        await main.sweep_events_daily()
    assert attempts == 2


def test_journal_requires_scope_when_auth_enabled(client, monkeypatch):
    token = "local-test-token"
    monkeypatch.setenv("CAO_AUTH_LOCAL_TOKEN", token)
    assert client.get("/journal").status_code == 401
    response = client.get("/journal", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
