"""Host-only task actions. Acceptance is advisory until authentication exists."""

import getpass
import json

import click

from cli_agent_orchestrator.services import task_service
from cli_agent_orchestrator.services.settings_service import is_tasks_enabled


@click.group()
def task() -> None:
    """Inspect tasks and perform host-CLI-only task actions."""
    if not is_tasks_enabled():
        raise click.ClickException("tasks.enabled must be true")


def _render(action):
    try:
        click.echo(json.dumps(action(), indent=2))
    except (KeyError, ValueError, PermissionError) as exc:
        raise click.ClickException(str(exc)) from exc


@task.command(name="list")
def list_cmd() -> None:
    """List recorded tasks."""
    _render(task_service.list_tasks)


@task.command()
@click.argument("task_id")
def show(task_id: str) -> None:
    """Show one task."""
    _render(lambda: task_service.get(task_id))


@task.command()
@click.argument("task_id")
@click.option("--check", required=True, help="JSON completion-check spec")
def approve(task_id: str, check: str) -> None:
    """Approve a valid check and freeze it; records approved_by."""
    try:
        spec = json.loads(check)
    except json.JSONDecodeError as exc:
        raise click.ClickException("invalid check JSON") from exc
    _render(
        lambda: task_service.approve(task_id, actor=getpass.getuser(), check=spec, channel="cli")
    )


@task.command()
@click.argument("task_id")
def accept(task_id: str) -> None:
    """Record this local account's advisory acceptance (never available via HTTP or MCP)."""
    _render(lambda: task_service.accept(task_id, actor=getpass.getuser(), channel="cli"))


@task.command()
@click.argument("task_id")
def hold(task_id: str) -> None:
    """Hold a non-final task."""
    _render(lambda: task_service.hold(task_id, actor=getpass.getuser(), channel="cli"))


@task.command()
@click.argument("task_id")
def cancel(task_id: str) -> None:
    """Cancel a non-final task."""
    _render(lambda: task_service.cancel(task_id, actor=getpass.getuser(), channel="cli"))
