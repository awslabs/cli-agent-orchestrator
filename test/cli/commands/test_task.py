"""Host CLI task operations are explicit, gated, and never force done."""

import json

import click
import pytest
from click.testing import CliRunner

from cli_agent_orchestrator import constants
from cli_agent_orchestrator.cli.main import cli


@pytest.fixture
def cli_home(tmp_path, monkeypatch):
    from cli_agent_orchestrator.cli.commands import task as task_cli
    from cli_agent_orchestrator.services import task_service

    monkeypatch.setattr(constants, "DATABASE_FILE", tmp_path / "tasks.db")
    task_service.migrate()
    monkeypatch.setattr(task_cli, "is_tasks_enabled", lambda: True)
    monkeypatch.setattr(task_cli.getpass, "getuser", lambda: "owner")
    return tmp_path


def test_existing_cli_exposes_task_subcommand():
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
    with pytest.raises(PermissionError):
        task_service.accept(created["id"], actor="owner", channel="api")
    with pytest.raises(PermissionError):
        task_service.accept(created["id"], actor="owner", channel="mcp")
    result = CliRunner().invoke(task_cli.task, ["accept", created["id"]])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["channel"] == "cli"
    assert json.loads(result.output)["trust"] == "advisory"


def test_cli_has_no_direct_done_command(cli_home):
    from cli_agent_orchestrator.cli.commands import task as task_cli

    assert "done" not in task_cli.task.commands
    result = CliRunner().invoke(task_cli.task, ["done", "task-id"])
    assert result.exit_code != 0
    assert "No such command" in result.output
