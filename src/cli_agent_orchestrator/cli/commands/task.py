"""Local task actions; same-user callers, including agents, can invoke this CLI."""

import json
import os
import pwd

import click

from cli_agent_orchestrator.models.task import validate_task_id
from cli_agent_orchestrator.services import task_service
from cli_agent_orchestrator.services.settings_service import is_tasks_enabled


class TaskId(click.ParamType):
    name = "task id"

    def convert(self, value: str, param: click.Parameter | None, ctx: click.Context | None) -> str:
        try:
            validate_task_id(value)
        except ValueError as exc:
            self.fail(str(exc), param, ctx)
        return value


TASK_ID = TaskId()


@click.group()
def task() -> None:
    """Inspect tasks and perform advisory CLI actions (same-user agents can invoke them)."""
    if not is_tasks_enabled():
        raise click.ClickException("tasks.enabled must be true")
    from cli_agent_orchestrator.clients.database import init_db
    from cli_agent_orchestrator.clients.schema_migrations import SchemaError

    try:
        init_db()
    except SchemaError as error:
        raise click.ClickException(str(error)) from error


def _user_actor() -> str:
    if "CAO_TERMINAL_ID" in os.environ:
        raise click.ClickException(
            "cao task write commands are for the user, not for agents inside CAO terminals"
        )
    return pwd.getpwuid(os.getuid()).pw_name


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
@click.argument("task_id", type=TASK_ID)
def show(task_id: str) -> None:
    """Show one task."""
    _render(lambda: task_service.get(task_id))


@task.command()
@click.argument("task_id", type=TASK_ID)
@click.option("--check", required=True, help="JSON completion-check spec")
def approve(task_id: str, check: str) -> None:
    """Approve a valid check and freeze it; records approved_by."""
    try:
        spec = json.loads(check)
    except json.JSONDecodeError as exc:
        raise click.ClickException("invalid check JSON") from exc
    _render(lambda: task_service.approve(task_id, actor=_user_actor(), check=spec, channel="cli"))


@task.command()
@click.argument("task_id", type=TASK_ID)
def accept(task_id: str) -> None:
    """Accept the current worker's reported_done (advisory) and run the check.

    Only an assigned task whose worker reported reported_done can be accepted, and the
    acceptance counts for that report only: a new reported_done needs a new acceptance.
    Same-user agents may invoke this CLI.
    """
    _render(lambda: task_service.accept(task_id, actor=_user_actor(), channel="cli"))


@task.command()
@click.argument("task_id", type=TASK_ID)
def hold(task_id: str) -> None:
    """Hold a non-final task."""
    _render(lambda: task_service.hold(task_id, actor=_user_actor(), channel="cli"))


@task.command()
@click.argument("task_id", type=TASK_ID)
def cancel(task_id: str) -> None:
    """Cancel a non-final task."""
    _render(lambda: task_service.cancel(task_id, actor=_user_actor(), channel="cli"))
