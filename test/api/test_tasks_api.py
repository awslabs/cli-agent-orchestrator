"""Task HTTP routes cannot create done states or impersonate an assignee."""

import json
import sqlite3
import sys
from contextlib import closing
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from cli_agent_orchestrator import constants
from cli_agent_orchestrator.api import main
from cli_agent_orchestrator.services import settings_service, terminal_service


def _task_history(task_id):
    with closing(sqlite3.connect(constants.DATABASE_FILE)) as connection:
        return connection.execute(
            "SELECT id, kind, actor, payload FROM task_events WHERE task_id=? ORDER BY rowid",
            (task_id,),
        ).fetchall()


def test_existing_terminal_create_body_carries_task_id():
    assert main.CreateTerminalBody(task_id="task-123").model_dump().get("task_id") == "task-123"


def test_existing_settings_default_is_off(monkeypatch):
    monkeypatch.setattr(settings_service, "_load", lambda: {})
    assert hasattr(settings_service, "is_tasks_enabled"), "tasks.enabled default must exist"
    assert settings_service.is_tasks_enabled() is False


def test_existing_terminal_end_calls_task_release_once(monkeypatch):
    from cli_agent_orchestrator.clients import database

    calls = []
    deletions = iter([True, False])

    def delete_row(terminal_id, **kwargs):
        deleted = next(deletions)
        if deleted:
            database._release_tasks_best_effort([terminal_id])
        return deleted

    monkeypatch.setattr(terminal_service, "db_delete_terminal", delete_row)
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


def test_terminal_release_failure_never_interrupts_teardown(monkeypatch, caplog):
    from cli_agent_orchestrator.clients import database

    def delete_row(terminal_id, **kwargs):
        database._release_tasks_best_effort([terminal_id])
        return True

    monkeypatch.setattr(terminal_service, "db_delete_terminal", delete_row)
    monkeypatch.setattr(terminal_service, "_delete_deferred_failure_fallback", lambda *args: None)
    monkeypatch.setattr(
        terminal_service, "_delete_deferred_init_complete_fallback", lambda *args: None
    )
    monkeypatch.setattr(terminal_service, "close_open_edges_for_terminal", lambda *args: [])
    monkeypatch.setattr(terminal_service, "_refresh_waiting_labels_of", lambda *args: None)
    monkeypatch.setattr(terminal_service.ephemeral_service, "release", lambda *args: None)
    monkeypatch.setattr(settings_service, "is_tasks_enabled", lambda: True)
    from cli_agent_orchestrator.services import task_service

    def fail_release(terminal_id):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(task_service, "terminal_ended", fail_release)
    assert terminal_service.delete_terminal_row("worker", None, end_reason="deleted") is True
    assert "Task release failed for terminal worker: RuntimeError" in caplog.text
    assert "database unavailable" not in caplog.text


def test_startup_sweep_releases_orphaned_assignee_once(tmp_path, monkeypatch):
    import sqlite3

    from cli_agent_orchestrator.services import task_service
    from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

    monkeypatch.setattr(constants, "DATABASE_FILE", tmp_path / "tasks.db")
    task_service.migrate()
    with closing_transaction(sqlite3.connect(constants.DATABASE_FILE)) as connection:
        connection.execute("CREATE TABLE terminals (id TEXT PRIMARY KEY)")
    task = task_service.create("work", "result", actor="owner", working_directory=str(tmp_path))
    task_service.approve(
        task["id"], actor="owner", check={"kind": "artifact_present@1", "path": "out"}
    )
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


@pytest.mark.parametrize("route", ["approve", "dependencies", "check-change", "hold", "cancel"])
def test_http_owner_routes_reject_other_live_terminal_without_history(tmp_path, monkeypatch, route):
    from cli_agent_orchestrator.services import task_service

    monkeypatch.setattr(constants, "DATABASE_FILE", tmp_path / "tasks.db")
    task_service.migrate()
    task = task_service.create("work", "result", actor="owner", working_directory=str(tmp_path))
    check = {"kind": "artifact_present@1", "path": "out"}
    if route in {"check-change", "hold", "cancel"}:
        task_service.approve(task["id"], actor="owner", check=check)
    before = task_service.get(task["id"])
    history = _task_history(task["id"])
    monkeypatch.setattr(settings_service, "is_tasks_enabled", lambda: True)
    monkeypatch.setattr(main, "get_terminal_metadata", lambda terminal_id: {"id": terminal_id})
    payload = (
        {"check": check}
        if route in {"approve", "check-change"}
        else {"depends_on": []} if route == "dependencies" else {}
    )
    response = TestClient(main.app, base_url="http://localhost").post(
        f"/tasks/{task['id']}/{route}?caller_id=other", json=payload
    )
    assert response.status_code == 403
    assert task_service.get(task["id"]) == before
    assert _task_history(task["id"]) == history


def test_http_evaluate_rejects_third_terminal_without_history(tmp_path, monkeypatch):
    from cli_agent_orchestrator.services import task_service

    monkeypatch.setattr(constants, "DATABASE_FILE", tmp_path / "tasks.db")
    task_service.migrate()
    task = task_service.create("work", "result", actor="owner", working_directory=str(tmp_path))
    task_service.approve(
        task["id"], actor="owner", check={"kind": "artifact_present@1", "path": "out"}
    )
    task_service.assign(task["id"], actor="owner", assignee="worker")
    before = task_service.get(task["id"])
    history = _task_history(task["id"])
    monkeypatch.setattr(settings_service, "is_tasks_enabled", lambda: True)
    monkeypatch.setattr(main, "get_terminal_metadata", lambda terminal_id: {"id": terminal_id})
    response = TestClient(main.app, base_url="http://localhost").post(
        f"/tasks/{task['id']}/evaluate?caller_id=other", json={}
    )
    assert response.status_code == 403
    assert task_service.get(task["id"]) == before
    assert _task_history(task["id"]) == history


@pytest.mark.parametrize("scenario", ["replay", "failed-link", "non-owner"])
def test_real_assign_route_replays_and_reclaims_failed_keyed_create(
    tmp_path, monkeypatch, scenario
):
    from cli_agent_orchestrator.models.terminal import Terminal
    from cli_agent_orchestrator.services import task_service

    monkeypatch.setattr(constants, "DATABASE_FILE", tmp_path / "tasks.db")
    task_service.migrate()
    owner = "abcd" + "1234"
    task = task_service.create("work", "result", actor=owner, working_directory=str(tmp_path))
    task_service.approve(
        task["id"], actor=owner, check={"kind": "artifact_present@1", "path": "out"}
    )
    worker = Terminal(id="feed" + "1234", name="worker", provider="kiro_cli", session_name="s")
    create = AsyncMock(return_value=worker)
    delete = Mock()
    monkeypatch.setattr(main.terminal_service, "create_terminal", create)
    monkeypatch.setattr(main.terminal_service, "delete_terminal", delete)
    monkeypatch.setattr(main, "get_plugin_registry", lambda request: None)
    monkeypatch.setattr(settings_service, "is_tasks_enabled", lambda: True)
    if scenario == "replay":
        task_service.assign(task["id"], actor=owner, assignee=worker.id)
    elif scenario == "failed-link":

        def cancel_after_create(**kwargs):
            task_service.cancel(task["id"], actor=owner)
            return worker

        create.side_effect = cancel_after_create
    caller = "dead" + "beef" if scenario == "non-owner" else owner
    response = TestClient(main.app, base_url="http://localhost").post(
        "/sessions/s/terminals",
        params={
            "caller_id": caller,
            "agent_profile": "developer",
            "provider": "kiro_cli",
            "idempotency_key": "retry",
        },
        json={"task_id": task["id"]},
    )
    if scenario == "replay":
        assert response.status_code == 201, response.text
        assert response.json()["id"] == worker.id
        delete.assert_not_called()
    elif scenario == "failed-link":
        assert response.status_code == 409, response.text
        delete.assert_called_once()
    else:
        assert response.status_code == 403, response.text
        create.assert_not_called()


@pytest.mark.parametrize("invalid_root", ["filesystem-root", "home", "outside"])
def test_http_task_create_rejects_unbounded_workdir(tmp_path, monkeypatch, invalid_root):
    worker_root = tmp_path / "worker"
    worker_root.mkdir()
    if invalid_root == "filesystem-root":
        directory = "/"
    elif invalid_root == "home":
        from pathlib import Path

        directory = str(Path.home())
    else:
        directory = str(tmp_path)
    monkeypatch.setattr(settings_service, "is_tasks_enabled", lambda: True)
    monkeypatch.setattr(
        main,
        "get_terminal_metadata",
        lambda terminal_id: {"id": terminal_id, "working_directory": str(worker_root)},
    )
    response = TestClient(main.app, base_url="http://localhost").post(
        "/tasks?caller_id=owner",
        json={"title": "work", "expected_output": "result", "working_directory": directory},
    )
    assert response.status_code == 400, response.text


def test_http_task_create_accepts_a_directory_within_caller_root(tmp_path, monkeypatch):
    from cli_agent_orchestrator.services import task_service

    monkeypatch.setattr(constants, "DATABASE_FILE", tmp_path / "tasks.db")
    task_service.migrate()
    worker_root = tmp_path / "worker"
    child = worker_root / "project"
    child.mkdir(parents=True)
    monkeypatch.setattr(settings_service, "is_tasks_enabled", lambda: True)
    monkeypatch.setattr(
        main,
        "get_terminal_metadata",
        lambda terminal_id: {"id": terminal_id, "working_directory": str(worker_root)},
    )
    response = TestClient(main.app, base_url="http://localhost").post(
        "/tasks?caller_id=owner",
        json={"title": "work", "expected_output": "result", "working_directory": str(child)},
    )
    assert response.status_code == 201, response.text
    assert response.json()["working_directory"] == str(child)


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
    monkeypatch.setattr(task_cli.pwd, "getpwuid", lambda uid: SimpleNamespace(pw_name="owner"))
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
