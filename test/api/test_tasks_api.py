"""Task HTTP routes cannot create done states or impersonate an assignee."""

import json
import sys
from types import ModuleType

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from cli_agent_orchestrator import constants
from cli_agent_orchestrator.api import main
from cli_agent_orchestrator.services import settings_service, terminal_service


def test_existing_terminal_create_body_carries_task_id():
    assert main.CreateTerminalBody(task_id="task-123").model_dump().get("task_id") == "task-123"


def test_existing_settings_default_is_off(monkeypatch):
    monkeypatch.setattr(settings_service, "_load", lambda: {})
    assert hasattr(settings_service, "is_tasks_enabled"), "tasks.enabled default must exist"
    assert settings_service.is_tasks_enabled() is False


def test_existing_terminal_end_calls_task_release_once(monkeypatch):
    calls = []
    deletions = iter([True, False])
    monkeypatch.setattr(
        terminal_service, "db_delete_terminal", lambda *args, **kwargs: next(deletions)
    )
    monkeypatch.setattr(terminal_service, "_delete_deferred_failure_fallback", lambda *args: None)
    monkeypatch.setattr(
        terminal_service, "_delete_deferred_init_complete_fallback", lambda *args: None
    )
    monkeypatch.setattr(terminal_service, "close_open_edges_for_terminal", lambda *args: [])
    monkeypatch.setattr(terminal_service, "_refresh_waiting_labels_of", lambda *args: None)
    monkeypatch.setattr(terminal_service.ephemeral_service, "release", lambda *args: None)
    monkeypatch.setattr(settings_service, "_load", lambda: {"tasks": {"enabled": True}})
    fake_task_service = ModuleType("cli_agent_orchestrator.services.task_service")
    fake_task_service.terminal_ended = lambda terminal_id: calls.append(terminal_id)
    monkeypatch.setitem(sys.modules, fake_task_service.__name__, fake_task_service)
    assert terminal_service.delete_terminal_row("worker", None, end_reason="deleted")
    assert not terminal_service.delete_terminal_row("worker", None, end_reason="deleted")
    assert calls == ["worker"]


def test_terminal_release_failure_never_interrupts_teardown(monkeypatch):
    monkeypatch.setattr(terminal_service, "db_delete_terminal", lambda *args, **kwargs: True)
    monkeypatch.setattr(terminal_service, "_delete_deferred_failure_fallback", lambda *args: None)
    monkeypatch.setattr(terminal_service, "_delete_deferred_init_complete_fallback", lambda *args: None)
    monkeypatch.setattr(terminal_service, "close_open_edges_for_terminal", lambda *args: [])
    monkeypatch.setattr(terminal_service, "_refresh_waiting_labels_of", lambda *args: None)
    monkeypatch.setattr(terminal_service.ephemeral_service, "release", lambda *args: None)
    monkeypatch.setattr(settings_service, "is_tasks_enabled", lambda: True)
    from cli_agent_orchestrator.services import task_service

    def fail_release(terminal_id):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(task_service, "terminal_ended", fail_release)
    assert terminal_service.delete_terminal_row("worker", None, end_reason="deleted") is True


def test_startup_sweep_releases_orphaned_assignee_once(tmp_path, monkeypatch):
    import sqlite3

    from cli_agent_orchestrator.services import task_service
    from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

    monkeypatch.setattr(constants, "DATABASE_FILE", tmp_path / "tasks.db")
    task_service.migrate()
    with closing_transaction(sqlite3.connect(constants.DATABASE_FILE)) as connection:
        connection.execute("CREATE TABLE terminals (id TEXT PRIMARY KEY)")
    task = task_service.create("work", "result", actor="owner", working_directory=str(tmp_path))
    task_service.approve(task["id"], actor="owner", check={"kind": "artifact_present@1", "path": "out"})
    task_service.assign(task["id"], actor="owner", assignee="missing-worker")
    monkeypatch.setattr(settings_service, "is_tasks_enabled", lambda: True)
    main._sweep_tasks_at_startup()
    ready = task_service.get(task["id"])
    assert ready["state"] == "ready"
    assert ready["assignee"] is None
    main._sweep_tasks_at_startup()
    assert task_service.get(task["id"]) == ready


def test_done_and_person_acceptance_are_not_http_routes(tmp_path, monkeypatch):
    monkeypatch.setattr(settings_service, "is_tasks_enabled", lambda: True)
    client = TestClient(main.app, base_url="http://localhost")
    for endpoint in ("done", "accept"):
        for method in (client.post, client.put, client.patch):
            assert method(f"/tasks/absent/{endpoint}", json={"state": "done"}).status_code == 404
    assert client.post("/tasks/absent/approve", json={"state": "done"}).status_code == 422
    assert client.post("/tasks/absent/status", json={"state": "done"}).status_code == 422
    assert client.post("/tasks/absent/dependencies", json={"state": "done"}).status_code == 422
    assert client.post("/tasks/absent/check-change", json={"state": "done"}).status_code == 422
    assert client.post("/tasks", json={"state": "done"}).status_code == 422


@pytest.mark.parametrize("endpoint", ["hold", "cancel", "evaluate"])
def test_no_body_on_state_routes_can_force_done(tmp_path, monkeypatch, endpoint):
    from cli_agent_orchestrator.services import task_service

    monkeypatch.setattr(constants, "DATABASE_FILE", tmp_path / "tasks.db")
    task_service.migrate()
    task = task_service.create("work", "result", actor="owner", working_directory=str(tmp_path))
    task_service.approve(
        task["id"], actor="owner", check={"kind": "artifact_present@1", "path": "absent.txt"}
    )
    task_service.assign(task["id"], actor="owner", assignee="worker")
    monkeypatch.setattr(settings_service, "is_tasks_enabled", lambda: True)
    monkeypatch.setattr(main, "get_terminal_metadata", lambda terminal_id: {"id": terminal_id})
    client = TestClient(main.app, base_url="http://localhost")
    result = client.post(f"/tasks/{task['id']}/{endpoint}?caller_id=owner", json={"state": "done"})
    assert result.status_code == 422
    assert task_service.get(task["id"])["state"] == "assigned"


@pytest.mark.parametrize(
    "route",
    [
        "/tasks",
        "/tasks/id/approve",
        "/tasks/id/dependencies",
        "/tasks/id/status",
        "/tasks/id/check-change",
        "/tasks/id/evaluate",
        "/tasks/id/hold",
        "/tasks/id/cancel",
    ],
)
def test_every_task_write_route_refuses_explicit_done(tmp_path, monkeypatch, route):
    monkeypatch.setattr(settings_service, "is_tasks_enabled", lambda: True, raising=False)
    client = TestClient(main.app, base_url="http://localhost")
    assert client.post(route, json={"state": "done"}).status_code == 422


def test_plain_http_caller_cannot_accept_person_check(tmp_path, monkeypatch):
    from cli_agent_orchestrator.services import task_service

    monkeypatch.setattr(constants, "DATABASE_FILE", tmp_path / "tasks.db")
    task_service.migrate()
    task = task_service.create("work", "result", actor="owner", working_directory=str(tmp_path))
    task_service.approve(
        task["id"],
        actor="owner",
        check={"kind": "person_accepted@1", "who": "owner", "ask": "Accept?"},
    )
    monkeypatch.setattr(settings_service, "is_tasks_enabled", lambda: True)
    client = TestClient(main.app, base_url="http://localhost")
    assert (
        client.post(
            f"/tasks/{task['id']}/accept?caller_id=owner", json={"who": "owner"}
        ).status_code
        == 404
    )
    with pytest.raises(PermissionError):
        task_service.accept(task["id"], actor="owner", channel="api")


def test_http_status_rejects_non_assignee_without_mutation(tmp_path, monkeypatch):
    from cli_agent_orchestrator.services import task_service

    monkeypatch.setattr(constants, "DATABASE_FILE", tmp_path / "tasks.db")
    task_service.migrate()
    task = task_service.create("work", "result", actor="owner", working_directory=str(tmp_path))
    task_service.approve(
        task["id"], actor="owner", check={"kind": "artifact_present@1", "path": "result.txt"}
    )
    task_service.assign(task["id"], actor="owner", assignee="worker")
    before = task_service.get(task["id"])
    monkeypatch.setattr(settings_service, "is_tasks_enabled", lambda: True)
    monkeypatch.setattr(main, "get_terminal_metadata", lambda terminal_id: {"id": terminal_id})
    client = TestClient(main.app, base_url="http://localhost")
    response = client.post(
        f"/tasks/{task['id']}/status?caller_id=impostor", json={"worker_status": "reported_done"}
    )
    assert response.status_code == 403
    assert task_service.get(task["id"]) == before


def test_host_cli_acceptance_is_advisory_without_auth(tmp_path, monkeypatch):
    from cli_agent_orchestrator.cli.commands import task as task_cli
    from cli_agent_orchestrator.services import task_service

    monkeypatch.setattr(constants, "DATABASE_FILE", tmp_path / "tasks.db")
    task_service.migrate()
    task = task_service.create("work", "result", actor="owner", working_directory=str(tmp_path))
    task_service.approve(
        task["id"],
        actor="owner",
        check={"kind": "person_accepted@1", "who": "owner", "ask": "Accept?"},
    )
    monkeypatch.setattr(task_cli, "is_tasks_enabled", lambda: True)
    monkeypatch.setattr(task_cli.getpass, "getuser", lambda: "owner")
    result = CliRunner().invoke(task_cli.task, ["accept", task["id"]])
    assert result.exit_code == 0, result.output
    accepted = json.loads(result.output)
    assert accepted["channel"] == "cli"
    assert accepted["trust"] == "advisory"


def test_off_setting_refuses_all_task_routes(tmp_path, monkeypatch):
    monkeypatch.setattr(settings_service, "is_tasks_enabled", lambda: False)
    client = TestClient(main.app, base_url="http://localhost")
    assert client.get("/tasks").status_code == 404
    assert client.post("/tasks", json={"title": "work"}).status_code == 404
    assert client.post("/tasks/absent/evaluate").status_code == 404
