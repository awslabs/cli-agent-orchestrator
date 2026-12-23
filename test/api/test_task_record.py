"""HTTP tasks preserve state-machine boundaries and CLI-only acceptance."""

from fastapi.testclient import TestClient

from cli_agent_orchestrator import constants
from cli_agent_orchestrator.api import main
from cli_agent_orchestrator.services import settings_service, task_service


def test_tasks_off_refuse_and_cannot_accept(tmp_path, monkeypatch):
    monkeypatch.setattr(settings_service, "is_tasks_enabled", lambda: False)
    client = TestClient(main.app, base_url="http://localhost")
    assert client.get("/tasks").status_code == 404
    assert client.post("/tasks/id/accept", json={"who": "person"}).status_code == 404
    assert client.post("/tasks/id/done", json={"state": "done"}).status_code == 404


def test_status_uses_terminal_identity_not_body(tmp_path, monkeypatch):
    monkeypatch.setattr(constants, "DATABASE_FILE", tmp_path / "tasks.db")
    task_service.migrate()
    monkeypatch.setattr(settings_service, "is_tasks_enabled", lambda: True)
    monkeypatch.setattr(
        main,
        "get_terminal_metadata",
        lambda terminal_id: {"id": terminal_id, "working_directory": str(tmp_path)},
    )
    client = TestClient(main.app, base_url="http://localhost")
    task = client.post(
        "/tasks?caller_id=owner",
        json={"title": "test", "expected_output": "file", "working_directory": str(tmp_path)},
    )
    assert task.status_code == 201
    task_id = task.json()["id"]
    approved = client.post(
        f"/tasks/{task_id}/approve?caller_id=owner",
        json={"check": {"kind": "artifact_present@1", "path": "out"}},
    )
    assert approved.status_code == 200
    task_service.assign(task_id, actor="owner", assignee="worker")
    assert (
        client.post(
            f"/tasks/{task_id}/status?caller_id=owner", json={"worker_status": "reported_done"}
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/tasks/{task_id}/status?caller_id=worker",
            json={"worker_status": "working", "state": "done"},
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"/tasks/{task_id}/status?caller_id=worker", json={"worker_status": "reported_done"}
        ).json()["state"]
        == "assigned"
    )
    assert (
        client.post(f"/tasks/{task_id}/accept?caller_id=worker", json={"who": "worker"}).status_code
        == 404
    )
