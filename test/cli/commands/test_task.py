"""Host CLI task operations are explicit, gated, and never force done."""

import json
import sqlite3
from test.fixtures.database_file import use_database_file
from types import SimpleNamespace
from unittest.mock import Mock

import click
import pytest
from click.testing import CliRunner

from cli_agent_orchestrator import constants
from cli_agent_orchestrator.cli.main import cli
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction


@pytest.fixture
def cli_home(tmp_path, monkeypatch):
    from cli_agent_orchestrator.cli.commands import task as task_cli
    from cli_agent_orchestrator.services import task_service

    use_database_file(monkeypatch, tmp_path / "tasks.db")
    task_service.migrate()
    monkeypatch.setattr(task_cli, "is_tasks_enabled", lambda: True)
    monkeypatch.setattr(task_cli.pwd, "getpwuid", lambda uid: SimpleNamespace(pw_name="owner"))
    monkeypatch.delenv("CAO_TERMINAL_ID", raising=False)
    return tmp_path


def test_existing_cli_exposes_task_subcommand(cli_home, monkeypatch):
    monkeypatch.setenv("CAO_HOME_DIR", str(cli_home))
    (cli_home / "settings.json").write_text('{"tasks":{"enabled":true}}')
    assert "task" in cli.list_commands(click.Context(cli))


def test_disabled_tasks_refuse_cli_operations(cli_home, monkeypatch):
    from cli_agent_orchestrator.cli.commands import task as task_cli

    monkeypatch.setattr(task_cli, "is_tasks_enabled", lambda: False)
    result = CliRunner().invoke(task_cli.task, ["list"])
    assert result.exit_code != 0
    assert "tasks.enabled must be true" in result.output


def test_cli_list_show_approve_hold_and_cancel(cli_home):
    from cli_agent_orchestrator.cli.commands import task as task_cli
    from cli_agent_orchestrator.services import task_service

    created = task_service.create("work", "result", actor="owner", working_directory=str(cli_home))
    runner = CliRunner()
    listed = runner.invoke(task_cli.task, ["list"])
    assert listed.exit_code == 0, listed.output
    assert created["id"] in [task["id"] for task in json.loads(listed.output)]
    shown = runner.invoke(task_cli.task, ["show", created["id"]])
    assert shown.exit_code == 0, shown.output
    assert json.loads(shown.output)["state"] == "draft"
    checked = runner.invoke(
        task_cli.task,
        ["approve", created["id"], "--check", '{"kind":"artifact_present@1","path":"out"}'],
    )
    assert checked.exit_code == 0, checked.output
    assert json.loads(checked.output)["approved_by"] == "owner"
    held = runner.invoke(task_cli.task, ["hold", created["id"]])
    assert held.exit_code == 0, held.output
    assert json.loads(held.output)["state"] == "held"
    cancelled = runner.invoke(task_cli.task, ["cancel", created["id"]])
    assert cancelled.exit_code == 0, cancelled.output
    assert json.loads(cancelled.output)["state"] == "cancelled"


def test_cli_acceptance_is_advisory_and_not_available_over_other_channels(cli_home):
    from cli_agent_orchestrator.cli.commands import task as task_cli
    from cli_agent_orchestrator.services import task_service

    created = task_service.create("work", "result", actor="owner", working_directory=str(cli_home))
    task_service.approve(
        created["id"],
        actor="owner",
        check={"kind": "person_accepted@1", "who": "owner", "ask": "Accept result?"},
    )
    task_service.assign(created["id"], actor="owner", assignee="worker")
    task_service.report_status(created["id"], actor="worker", worker_status="reported_done")
    with pytest.raises(PermissionError):
        task_service.accept(created["id"], actor="owner", channel="api")
    with pytest.raises(PermissionError):
        task_service.accept(created["id"], actor="owner", channel="mcp")
    result = CliRunner().invoke(task_cli.task, ["accept", created["id"]])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["channel"] == "cli"
    assert json.loads(result.output)["trust"] == "advisory"
    assert json.loads(result.output)["check_result"] == "pass"
    assert task_service.get(created["id"])["state"] == "done"


def test_cli_has_no_direct_done_command(cli_home):
    from cli_agent_orchestrator.cli.commands import task as task_cli

    assert "done" not in task_cli.task.commands
    result = CliRunner().invoke(task_cli.task, ["done", "task-id"])
    assert result.exit_code != 0
    assert "No such command" in result.output


@pytest.mark.parametrize("command", ["show", "approve", "accept", "hold", "cancel"])
@pytest.mark.parametrize(
    "bad_id",
    ["../sessions", "%2e%2e%2f", "a/b", "", "x" * 10000, "123e4567-e89b-42d3-a456-426614174000\n"],
)
def test_cli_refuses_ids_that_are_not_task_ids(cli_home, monkeypatch, command, bad_id):
    from cli_agent_orchestrator.cli.commands import task as task_cli

    service_call = Mock()
    monkeypatch.setattr(
        task_cli.task_service, "get" if command == "show" else command, service_call
    )
    arguments = [command, bad_id]
    if command == "approve":
        arguments += ["--check", '{"kind":"artifact_present@1","path":"out"}']

    result = CliRunner().invoke(task_cli.task, arguments)

    assert result.exit_code != 0
    assert "task id" in result.output.lower()
    service_call.assert_not_called()


@pytest.mark.parametrize("command", ["approve", "accept", "hold", "cancel"])
def test_terminal_environment_refuses_cli_writes_without_history(cli_home, monkeypatch, command):
    from cli_agent_orchestrator.cli.commands import task as task_cli
    from cli_agent_orchestrator.services import task_service

    task = task_service.create("work", "result", actor="owner", working_directory=str(cli_home))
    if command != "approve":
        task_service.approve(
            task["id"], actor="owner", check={"kind": "artifact_present@1", "path": "out"}
        )
    before = task_service.get(task["id"])
    with closing_transaction(sqlite3.connect(constants.DATABASE_FILE)) as connection:
        count = connection.execute("SELECT count(*) FROM task_events").fetchone()[0]
    monkeypatch.setenv("CAO_TERMINAL_ID", "worker")
    args = [command, task["id"]]
    if command == "approve":
        args += ["--check", '{"kind":"artifact_present@1","path":"out"}']
    result = CliRunner().invoke(task_cli.task, args)
    assert result.exit_code != 0
    assert "not for agents inside CAO terminals" in result.output
    assert task_service.get(task["id"]) == before
    with closing_transaction(sqlite3.connect(constants.DATABASE_FILE)) as connection:
        assert connection.execute("SELECT count(*) FROM task_events").fetchone()[0] == count


def test_cli_uses_os_identity_and_marks_write_history_advisory(cli_home, monkeypatch):
    from cli_agent_orchestrator.cli.commands import task as task_cli
    from cli_agent_orchestrator.services import task_service

    monkeypatch.delenv("CAO_TERMINAL_ID", raising=False)
    monkeypatch.setenv("LOGNAME", "spoofed")
    monkeypatch.setenv("USER", "spoofed")
    monkeypatch.setattr(task_cli.os, "getuid", lambda: 123)
    monkeypatch.setattr(task_cli.pwd, "getpwuid", lambda uid: SimpleNamespace(pw_name="real-owner"))
    task = task_service.create(
        "work", "result", actor="real-owner", working_directory=str(cli_home)
    )
    runner = CliRunner()
    for args in (
        ["approve", task["id"], "--check", '{"kind":"artifact_present@1","path":"out"}'],
        ["hold", task["id"]],
        ["cancel", task["id"]],
    ):
        result = runner.invoke(task_cli.task, args)
        assert result.exit_code == 0, result.output
    assert task_service.get(task["id"])["approved_by"] == "real-owner"
    with closing_transaction(sqlite3.connect(constants.DATABASE_FILE)) as connection:
        entries = connection.execute(
            "SELECT actor,kind,payload FROM task_events WHERE kind IN ('task.approved','task.held','task.cancelled') ORDER BY rowid"
        ).fetchall()
    assert [kind for _, kind, _ in entries] == ["task.approved", "task.held", "task.cancelled"]
    assert all(actor == "real-owner" for actor, _, _ in entries)
    assert all(json.loads(payload)["channel"] == "cli" for _, _, payload in entries)
    assert all(json.loads(payload)["trust"] == "advisory" for _, _, payload in entries)


def test_task_not_in_root_help_with_setting_off(cli_home, monkeypatch):
    monkeypatch.setenv("CAO_HOME_DIR", str(cli_home))
    assert "task" not in cli.list_commands(click.Context(cli))
