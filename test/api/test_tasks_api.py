"""Task HTTP routes cannot create done states or impersonate an assignee."""

import asyncio
import inspect
import json
import re
import sqlite3
import sys
from contextlib import closing
from test.fixtures.database_file import use_database_file
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient
from starlette.routing import Mount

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


def test_assign_route_uses_new_workers_launch_record(tmp_path, isolated_memory_db, monkeypatch):
    from cli_agent_orchestrator.clients import database
    from cli_agent_orchestrator.models.terminal import Terminal
    from cli_agent_orchestrator.services import event_store, task_events, task_service

    monkeypatch.setattr(constants, "DATABASE_FILE", tmp_path / "tasks.db")
    task_service.migrate()
    monkeypatch.setattr(task_events, "get_event_settings", lambda: {"enabled": True})
    monkeypatch.setattr(event_store, "get_event_settings", lambda: {"enabled": True})
    task = task_service.create("work", "result", actor="deadbeef", working_directory=str(tmp_path))
    task_service.approve(
        task["id"], actor="deadbeef", check={"kind": "artifact_present@1", "path": "out"}
    )
    worker = Terminal(id="feed1234", name="worker", provider="kiro_cli", session_name="s")
    edge = database.SpawnEdgeInput(
        "operator_launch", "root", None, None, "operator", None, "a" * 32, "b" * 16, None
    )
    older_id = database.create_launch_record(
        worker.id, "s", "kiro_cli", "dev", "installed", None, None, spawn_edge=edge
    )
    launch_id = database.create_launch_record(
        worker.id, "s", "kiro_cli", "dev", "installed", None, None, spawn_edge=edge
    )
    assert isinstance(launch_id, int)
    assert older_id != launch_id
    monkeypatch.setattr(main.terminal_service, "create_terminal", AsyncMock(return_value=worker))
    monkeypatch.setattr(main, "get_plugin_registry", lambda request: None)
    monkeypatch.setattr(settings_service, "is_tasks_enabled", lambda: True)
    response = TestClient(main.app, base_url="http://localhost").post(
        "/sessions/s/terminals",
        params={"caller_id": "deadbeef", "agent_profile": "developer", "provider": "kiro_cli"},
        json={"task_id": task["id"], "expect_callback": False},
    )
    assert response.status_code == 201, response.text
    with closing(sqlite3.connect(constants.DATABASE_FILE)) as conn:
        payload = json.loads(
            conn.execute("SELECT payload FROM cao_events WHERE kind='task.assigned'").fetchone()[0]
        )
    assert payload["worker_launch_id"] == launch_id
    assert [row["launch_id"] for row in database.list_spawn_edges(worker.id)] == [
        older_id,
        launch_id,
    ]


def test_assign_route_survives_launch_record_read_failure(
    tmp_path, isolated_memory_db, monkeypatch, caplog
):
    from cli_agent_orchestrator.models.terminal import Terminal
    from cli_agent_orchestrator.services import event_store, task_events, task_service

    monkeypatch.setattr(constants, "DATABASE_FILE", tmp_path / "tasks.db")
    task_service.migrate()
    monkeypatch.setattr(task_events, "get_event_settings", lambda: {"enabled": True})
    monkeypatch.setattr(event_store, "get_event_settings", lambda: {"enabled": True})
    task = task_service.create("work", "result", actor="deadbeef", working_directory=str(tmp_path))
    task_service.approve(
        task["id"], actor="deadbeef", check={"kind": "artifact_present@1", "path": "out"}
    )
    worker = Terminal(id="feed1234", name="worker", provider="kiro_cli", session_name="s")
    create = AsyncMock(return_value=worker)
    delete = AsyncMock()
    monkeypatch.setattr(main.terminal_service, "create_terminal", create)
    monkeypatch.setattr(main.terminal_service, "delete_terminal", delete)
    monkeypatch.setattr(main, "get_plugin_registry", lambda request: None)
    monkeypatch.setattr(settings_service, "is_tasks_enabled", lambda: True)

    def fail_launch_record(terminal_id):
        raise RuntimeError("private database detail")

    monkeypatch.setattr(main, "get_launch_record", fail_launch_record)
    response = TestClient(main.app, base_url="http://localhost").post(
        "/sessions/s/terminals",
        params={"caller_id": "deadbeef", "agent_profile": "developer", "provider": "kiro_cli"},
        json={"task_id": task["id"], "expect_callback": False},
    )
    assert response.status_code == 201, response.text
    assert task_service.get(task["id"])["assignee"] == worker.id
    with closing(sqlite3.connect(constants.DATABASE_FILE)) as connection:
        payload = json.loads(
            connection.execute(
                "SELECT payload FROM cao_events WHERE kind='task.assigned'"
            ).fetchone()[0]
        )
    assert payload["worker_launch_id"] is None
    delete.assert_not_awaited()
    assert "Task assignment launch record read failed" in caplog.text
    assert "private database detail" not in caplog.text


def test_task_routes_precede_web_mount():
    source = inspect.getsource(main)
    last_task_route = max(
        match.start()
        for match in re.finditer(r'@app\.(?:get|post|put|patch|delete)\("/tasks', source)
    )
    assert last_task_route < source.index('app.mount("/", StaticFiles(')
    web_mounts = [
        index
        for index, route in enumerate(main.app.routes)
        if isinstance(route, Mount) and route.name == "web"
    ]
    assert (
        not web_mounts
        or max(index for index, route in enumerate(main.app.routes) if route.path == "/tasks")
        < web_mounts[0]
    )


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
    live_task = task_service.create(
        "live", "result", actor="owner", working_directory=str(tmp_path)
    )
    task_service.approve(
        live_task["id"], actor="owner", check={"kind": "artifact_present@1", "path": "out"}
    )
    task_service.assign(live_task["id"], actor="owner", assignee="live-worker")
    with closing_transaction(sqlite3.connect(constants.DATABASE_FILE)) as connection:
        connection.execute("INSERT INTO terminals (id) VALUES (?)", ("live-worker",))
    monkeypatch.setattr(settings_service, "is_tasks_enabled", lambda: True)
    main._sweep_tasks_at_startup()
    ready = task_service.get(task["id"])
    assert ready["state"] == "ready"
    assert ready["assignee"] is None
    main._sweep_tasks_at_startup()
    assert task_service.get(task["id"]) == ready
    assert task_service.get(live_task["id"])["state"] == "assigned"
    assert task_service.get(live_task["id"])["assignee"] == "live-worker"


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


@pytest.mark.parametrize(
    "scenario",
    [
        "replay",
        "failed-link",
        "runtime-link",
        "sqlite-link",
        "offloaded-db",
        "disabled-before-create",
        "non-owner",
    ],
)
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
    lookups = []

    async def create_or_lookup(**kwargs):
        if kwargs.get("lookup_only"):
            lookups.append(kwargs)
            return worker
        return await create(**kwargs)

    monkeypatch.setattr(main.terminal_service, "create_terminal", create_or_lookup)
    monkeypatch.setattr(main.terminal_service, "delete_terminal", delete)
    monkeypatch.setattr(
        main.terminal_service, "last_create_was_replay", lambda: scenario == "replay"
    )
    monkeypatch.setattr(main, "get_plugin_registry", lambda request: None)
    monkeypatch.setattr(settings_service, "is_tasks_enabled", lambda: True)
    if scenario == "replay":
        task_service.assign(task["id"], actor=owner, assignee=worker.id)
    elif scenario == "failed-link":

        def cancel_after_create(**kwargs):
            task_service.cancel(task["id"], actor=owner)
            return worker

        create.side_effect = cancel_after_create
    elif scenario == "runtime-link":

        def fail_link(*args, **kwargs):
            raise RuntimeError("link unavailable")

        monkeypatch.setattr(task_service, "assign", fail_link)
    elif scenario == "sqlite-link":
        monkeypatch.setattr(
            task_service, "assign", Mock(side_effect=sqlite3.OperationalError("database busy"))
        )
    elif scenario == "offloaded-db":
        original_get = task_service.get
        original_assign = task_service.assign

        def require_worker_thread(operation):
            def guarded(*args, **kwargs):
                try:
                    asyncio.get_running_loop()
                except RuntimeError:
                    return operation(*args, **kwargs)
                raise AssertionError("synchronous task DB work ran on the event loop")

            return guarded

        monkeypatch.setattr(task_service, "get", require_worker_thread(original_get))
        monkeypatch.setattr(task_service, "assign", require_worker_thread(original_assign))
    elif scenario == "disabled-before-create":
        enabled_checks = iter([True, False])
        monkeypatch.setattr(settings_service, "is_tasks_enabled", lambda: next(enabled_checks))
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
        assert create.await_count == 0
        assert lookups[0]["caller_id"] == owner
        delete.assert_not_called()
    elif scenario == "failed-link":
        assert response.status_code == 409, response.text
        delete.assert_called_once()
    elif scenario in {"runtime-link", "sqlite-link"}:
        assert response.status_code == 500, response.text
        create.assert_awaited_once()
        delete.assert_called_once()
    elif scenario == "disabled-before-create":
        assert response.status_code == 404, response.text
        create.assert_not_awaited()
        delete.assert_not_called()
    elif scenario == "offloaded-db":
        assert response.status_code == 201, response.text
        create.assert_awaited_once()
        delete.assert_not_called()
    else:
        assert response.status_code == 403, response.text
        create.assert_not_called()


def test_plain_assign_edge_failure_keeps_worker(tmp_path, monkeypatch):
    from cli_agent_orchestrator.models.terminal import Terminal

    worker = Terminal(id="feed1234", name="worker", provider="kiro_cli", session_name="s")
    created = AsyncMock(return_value=worker)
    deleted = Mock()
    monkeypatch.setattr(main.terminal_service, "create_terminal", created)
    monkeypatch.setattr(main.terminal_service, "delete_terminal", deleted)
    monkeypatch.setattr(main.terminal_service, "last_create_was_replay", lambda: False)
    monkeypatch.setattr(main, "get_plugin_registry", lambda request: None)
    monkeypatch.setattr(main, "find_any_edge", lambda *args: None)
    monkeypatch.setattr(
        main, "create_delegation_edge", Mock(side_effect=RuntimeError("edge failed"))
    )
    response = TestClient(main.app, base_url="http://localhost").post(
        "/sessions/s/terminals",
        params={
            "caller_id": "abcd1234",
            "agent_profile": "developer",
            "provider": "kiro_cli",
            "expect_callback": "true",
        },
        json={},
    )
    assert response.status_code == 500, response.text
    created.assert_awaited_once()
    deleted.assert_not_called()


def test_assigned_task_lookup_only_with_unknown_key_returns_404(tmp_path, monkeypatch):
    from cli_agent_orchestrator.services import task_service
    from cli_agent_orchestrator.services.terminal_service import IdempotencyKeyNotFound

    monkeypatch.setattr(constants, "DATABASE_FILE", tmp_path / "tasks.db")
    task_service.migrate()
    owner = "abcd" + "1234"
    task = task_service.create("work", "result", actor=owner, working_directory=str(tmp_path))
    task_service.approve(
        task["id"], actor=owner, check={"kind": "artifact_present@1", "path": "out"}
    )
    task_service.assign(task["id"], actor=owner, assignee="other-worker")
    lookup = AsyncMock(side_effect=IdempotencyKeyNotFound("never-used"))
    monkeypatch.setattr(main.terminal_service, "create_terminal", lookup)
    monkeypatch.setattr(settings_service, "is_tasks_enabled", lambda: True)
    monkeypatch.setattr(main, "get_plugin_registry", lambda request: None)

    response = TestClient(main.app, base_url="http://localhost").post(
        "/sessions/s/terminals",
        params={
            "caller_id": owner,
            "agent_profile": "developer",
            "provider": "kiro_cli",
            "idempotency_key": "never-used",
            "lookup_only": "true",
        },
        json={"task_id": task["id"]},
    )
    assert response.status_code == 404, response.text
    lookup.assert_awaited_once()
    assert lookup.await_args.kwargs["lookup_only"] is True


@pytest.mark.parametrize("other_state", ["ready", "assigned"])
def test_keyed_assign_cannot_reuse_worker_across_tasks(tmp_path, monkeypatch, other_state):
    from cli_agent_orchestrator.models.terminal import Terminal
    from cli_agent_orchestrator.services import task_service

    monkeypatch.setattr(constants, "DATABASE_FILE", tmp_path / "tasks.db")
    task_service.migrate()
    owner = "abcd" + "1234"

    def ready_task(title):
        task = task_service.create(title, "result", actor=owner, working_directory=str(tmp_path))
        task_service.approve(
            task["id"], actor=owner, check={"kind": "artifact_present@1", "path": "out"}
        )
        return task

    first = ready_task("first")
    other = ready_task("other")
    if other_state == "assigned":
        task_service.assign(other["id"], actor=owner, assignee="someone-else")
    existing = Terminal(
        id="existing-worker", name="existing", provider="kiro_cli", session_name="s"
    )
    fresh = Terminal(id="fresh-worker", name="fresh", provider="kiro_cli", session_name="s")
    by_key = {}
    created = []

    async def create_terminal(**kwargs):
        key = kwargs["idempotency_key"]
        if kwargs.get("lookup_only"):
            from cli_agent_orchestrator.services.terminal_service import IdempotencyKeyNotFound

            if key not in by_key:
                raise IdempotencyKeyNotFound(key)
            return by_key[key]
        if key not in by_key:
            by_key[key] = existing if not by_key else fresh
            created.append(by_key[key].id)
        return by_key[key]

    delete = Mock()
    monkeypatch.setattr(main.terminal_service, "create_terminal", create_terminal)
    monkeypatch.setattr(main.terminal_service, "delete_terminal", delete)
    monkeypatch.setattr(main, "get_plugin_registry", lambda request: None)
    monkeypatch.setattr(settings_service, "is_tasks_enabled", lambda: True)
    client = TestClient(main.app, base_url="http://localhost")

    def assign(task_id):
        return client.post(
            "/sessions/s/terminals",
            params={
                "caller_id": owner,
                "agent_profile": "developer",
                "provider": "kiro_cli",
                "idempotency_key": "same-key",
            },
            json={"task_id": task_id, "expect_callback": False},
        )

    first_response = assign(first["id"])
    assert first_response.status_code == 201, first_response.text
    second_response = assign(other["id"])
    if other_state == "ready":
        assert second_response.status_code == 201, second_response.text
        assert task_service.get(other["id"])["assignee"] == fresh.id
        assert created == [existing.id, fresh.id]
        delete.assert_not_called()
    else:
        assert second_response.status_code == 409, second_response.text
        assert task_service.get(other["id"])["assignee"] == "someone-else"
        assert created == [existing.id]
        assert delete.call_count == 0
        assert existing.id not in [call.args[0] for call in delete.call_args_list]
    assert task_service.get(first["id"])["assignee"] == existing.id


def test_keyed_assign_mismatched_replay_keeps_existing_worker(tmp_path, monkeypatch):
    from cli_agent_orchestrator.models.terminal import Terminal
    from cli_agent_orchestrator.services import task_service

    monkeypatch.setattr(constants, "DATABASE_FILE", tmp_path / "tasks.db")
    task_service.migrate()
    owner = "abcd" + "1234"
    task = task_service.create("work", "result", actor=owner, working_directory=str(tmp_path))
    task_service.approve(
        task["id"], actor=owner, check={"kind": "artifact_present@1", "path": "out"}
    )
    task_service.assign(task["id"], actor=owner, assignee="different-worker")
    replayed = Terminal(
        id="existing-worker", name="existing", provider="kiro_cli", session_name="s"
    )
    delete = Mock()
    lookup = AsyncMock(return_value=replayed)
    monkeypatch.setattr(main.terminal_service, "create_terminal", lookup)
    monkeypatch.setattr(main.terminal_service, "last_create_was_replay", lambda: True)
    monkeypatch.setattr(main.terminal_service, "delete_terminal", delete)
    monkeypatch.setattr(main, "get_plugin_registry", lambda request: None)
    monkeypatch.setattr(settings_service, "is_tasks_enabled", lambda: True)
    response = TestClient(main.app, base_url="http://localhost").post(
        "/sessions/s/terminals",
        params={
            "caller_id": owner,
            "agent_profile": "developer",
            "provider": "kiro_cli",
            "idempotency_key": "retry",
        },
        json={"task_id": task["id"], "expect_callback": False},
    )
    assert response.status_code == 409, response.text
    lookup.assert_awaited_once()
    assert lookup.await_args.kwargs["lookup_only"] is True
    delete.assert_not_called()
    assert task_service.get(task["id"])["assignee"] == "different-worker"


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


@pytest.mark.parametrize("root", ["/", "home"])
def test_http_task_create_refuses_unbounded_caller_root(tmp_path, monkeypatch, root):
    from pathlib import Path

    from cli_agent_orchestrator.services import task_service

    monkeypatch.setattr(constants, "DATABASE_FILE", tmp_path / "tasks.db")
    task_service.migrate()
    directory = str(Path.home()) if root == "home" else root
    monkeypatch.setattr(settings_service, "is_tasks_enabled", lambda: True)
    monkeypatch.setattr(
        main,
        "get_terminal_metadata",
        lambda terminal_id: {"id": terminal_id, "working_directory": directory},
    )
    response = TestClient(main.app, base_url="http://localhost").post(
        "/tasks?caller_id=owner",
        json={"title": "work", "expected_output": "result", "working_directory": directory},
    )
    assert response.status_code == 400, response.text
    assert response.json() == {
        "detail": "task working_directory must be inside the caller terminal's directory"
    }


def test_http_task_create_unknown_dependency_is_conflict(tmp_path, monkeypatch):
    from cli_agent_orchestrator.services import task_service

    monkeypatch.setattr(constants, "DATABASE_FILE", tmp_path / "tasks.db")
    task_service.migrate()
    monkeypatch.setattr(settings_service, "is_tasks_enabled", lambda: True)
    monkeypatch.setattr(
        main,
        "get_terminal_metadata",
        lambda terminal_id: {"id": terminal_id, "working_directory": str(tmp_path)},
    )
    response = TestClient(main.app, base_url="http://localhost").post(
        "/tasks?caller_id=owner",
        json={
            "title": "work",
            "expected_output": "result",
            "working_directory": str(tmp_path),
            "depends_on": ["missing"],
        },
    )
    assert response.status_code == 409, response.text
    assert response.json() == {"detail": "unknown dependency"}
    draft = task_service.create("other", "result", actor="owner", working_directory=str(tmp_path))
    response = TestClient(main.app, base_url="http://localhost").post(
        f"/tasks/{draft['id']}/dependencies?caller_id=owner",
        json={"depends_on": ["missing"]},
    )
    assert response.status_code == 409, response.text
    assert response.json() == {"detail": "unknown dependency"}


@pytest.mark.parametrize(
    "directory_kind",
    ["outside-existing", "outside-missing", "parent-segment", "outside-symlink", "inside-missing"],
)
def test_http_task_create_refuses_unchecked_directories_consistently(
    tmp_path, monkeypatch, directory_kind
):
    from cli_agent_orchestrator.services import task_service

    monkeypatch.setattr(constants, "DATABASE_FILE", tmp_path / "tasks.db")
    task_service.migrate()
    worker_root = tmp_path / "worker"
    worker_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    if directory_kind == "outside-existing":
        directory = outside
    elif directory_kind == "outside-missing":
        directory = tmp_path / "absent"
    elif directory_kind == "parent-segment":
        directory = worker_root / ".." / "outside"
    elif directory_kind == "outside-symlink":
        directory = worker_root / "link"
        directory.symlink_to(outside, target_is_directory=True)
    else:
        directory = worker_root / "absent"
    monkeypatch.setattr(settings_service, "is_tasks_enabled", lambda: True)
    monkeypatch.setattr(
        main,
        "get_terminal_metadata",
        lambda terminal_id: {"id": terminal_id, "working_directory": str(worker_root)},
    )

    response = TestClient(main.app, base_url="http://localhost").post(
        "/tasks?caller_id=owner",
        json={"title": "work", "expected_output": "result", "working_directory": str(directory)},
    )
    assert response.status_code == 400, response.text
    assert response.json() == {
        "detail": "task working_directory must be inside the caller terminal's directory"
    }


def test_http_task_create_accepts_a_directory_within_caller_root(tmp_path, monkeypatch):
    from cli_agent_orchestrator.services import task_service

    monkeypatch.setattr(constants, "DATABASE_FILE", tmp_path / "tasks.db")
    task_service.migrate()
    worker_root = tmp_path / "worker"
    child = worker_root / "project"
    child.mkdir(parents=True)
    create = task_service.create

    def checked_create(*args, **kwargs):
        assert kwargs["working_directory"] == str(child)
        return create(*args, **kwargs)

    monkeypatch.setattr(task_service, "create", checked_create)
    monkeypatch.setattr(settings_service, "is_tasks_enabled", lambda: True)
    monkeypatch.setattr(
        main,
        "get_terminal_metadata",
        lambda terminal_id: {"id": terminal_id, "working_directory": str(worker_root)},
    )
    response = TestClient(main.app, base_url="http://localhost").post(
        "/tasks?caller_id=owner",
        json={
            "title": "work",
            "expected_output": "result",
            "working_directory": str(child / ".." / "project"),
        },
    )
    assert response.status_code == 201, response.text
    assert response.json()["working_directory"] == str(child)
    assert task_service.get(response.json()["id"])["working_directory"] == str(child)


def test_http_task_create_accepts_caller_root_and_stores_normalised_path(tmp_path, monkeypatch):
    from cli_agent_orchestrator.services import task_service

    monkeypatch.setattr(constants, "DATABASE_FILE", tmp_path / "tasks.db")
    task_service.migrate()
    worker_root = tmp_path / "worker"
    worker_root.mkdir()
    monkeypatch.setattr(settings_service, "is_tasks_enabled", lambda: True)
    monkeypatch.setattr(
        main,
        "get_terminal_metadata",
        lambda terminal_id: {"id": terminal_id, "working_directory": str(worker_root)},
    )

    response = TestClient(main.app, base_url="http://localhost").post(
        "/tasks?caller_id=owner",
        json={
            "title": "work",
            "expected_output": "result",
            "working_directory": str(worker_root) + "/.",
        },
    )
    assert response.status_code == 201, response.text
    assert response.json()["working_directory"] == str(worker_root)
    assert task_service.get(response.json()["id"])["working_directory"] == str(worker_root)


def test_host_cli_acceptance_is_advisory_without_auth(tmp_path, monkeypatch):
    from cli_agent_orchestrator.cli.commands import task as task_cli
    from cli_agent_orchestrator.services import task_service

    use_database_file(monkeypatch, tmp_path / "tasks.db")
    task_service.migrate()
    task = task_service.create("work", "result", actor="owner", working_directory=str(tmp_path))
    task_service.approve(
        task["id"],
        actor="owner",
        check={"kind": "person_accepted@1", "who": "owner", "ask": "Accept?"},
    )
    task_service.assign(task["id"], actor="owner", assignee="worker")
    task_service.report_status(task["id"], actor="worker", worker_status="reported_done")
    monkeypatch.setattr(task_cli, "is_tasks_enabled", lambda: True)
    monkeypatch.setattr(task_cli.pwd, "getpwuid", lambda uid: SimpleNamespace(pw_name="owner"))
    result = CliRunner().invoke(task_cli.task, ["accept", task["id"]])
    assert result.exit_code == 0, result.output
    accepted = json.loads(result.output)
    assert accepted["channel"] == "cli"
    assert accepted["trust"] == "advisory"
    assert accepted["state"] == "done"


def test_off_setting_refuses_all_task_routes(tmp_path, monkeypatch):
    monkeypatch.setattr(settings_service, "is_tasks_enabled", lambda: False)
    client = TestClient(main.app, base_url="http://localhost")
    assert client.get("/tasks").status_code == 404
    assert client.post("/tasks", json={"title": "work"}).status_code == 404
    assert client.post("/tasks/absent/evaluate").status_code == 404
