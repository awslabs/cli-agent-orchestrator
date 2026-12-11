"""Journal read surface remains independent of the AG-UI ring."""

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


def test_journal_requires_scope_when_auth_enabled(client, monkeypatch):
    monkeypatch.setenv("CAO_AUTH_LOCAL_TOKEN", "local-test-token")
    assert client.get("/journal").status_code == 401
    response = client.get("/journal", headers={"Authorization": "Bearer local-test-token"})
    assert response.status_code == 200
