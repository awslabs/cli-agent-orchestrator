"""Schedule commands for CLI Agent Orchestrator (scheduled agent flows)."""

import asyncio
import threading
from concurrent.futures import Future
from datetime import datetime, timezone
from typing import Callable, Optional

import click
from urllib3.exceptions import MaxRetryError, NewConnectionError

from cli_agent_orchestrator.clients.database import init_db
from cli_agent_orchestrator.constants import API_BASE_URL, MCP_REQUEST_TIMEOUT
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.services import flow_service
from cli_agent_orchestrator.services.session_service import list_current_session_terminals
from cli_agent_orchestrator.utils import api_http
from cli_agent_orchestrator.utils.init_allowance import init_allowance


@click.group()
def schedule():
    """Manage scheduled agent flows."""


@schedule.command()
@click.argument("file_path", type=click.Path(exists=True))
def add(file_path):
    """Add a flow from file."""
    init_db()
    try:
        added = flow_service.add_flow(file_path)
        click.echo(f"Flow '{added.name}' added successfully")
        click.echo(f"  Schedule: {added.schedule}")
        click.echo(f"  Agent: {added.agent_profile}")
        click.echo(f"  Next run: {added.next_run}")
    except Exception as e:
        raise click.ClickException(str(e))


@schedule.command()
def list():
    """List all flows."""
    init_db()
    try:
        flows = flow_service.list_flows()
        if not flows:
            click.echo("No flows found")
            return

        click.echo(
            f"{'Name':<20} {'Schedule':<15} {'Agent':<15} {'Last Run':<20} {'Next Run':<20} {'Enabled':<8}"
        )
        click.echo("-" * 110)

        for f in flows:
            last_run = f.last_run.strftime("%Y-%m-%d %H:%M") if f.last_run else "Never"
            next_run = f.next_run.strftime("%Y-%m-%d %H:%M") if f.next_run else "N/A"
            enabled = "Yes" if f.enabled else "No"

            click.echo(
                f"{f.name:<20} {f.schedule:<15} {f.agent_profile:<15} {last_run:<20} {next_run:<20} {enabled:<8}"
            )
    except Exception as e:
        raise click.ClickException(str(e))


@schedule.command()
@click.argument("name")
def remove(name):
    """Remove a flow.

    Acts immediately; there is no confirmation prompt.
    """
    init_db()
    try:
        flow_service.remove_flow(name)
        click.echo(f"Flow '{name}' removed successfully")
    except Exception as e:
        raise click.ClickException(str(e))


@schedule.command()
@click.argument("name")
def disable(name):
    """Disable a flow."""
    init_db()
    try:
        flow_service.disable_flow(name)
        click.echo(f"Flow '{name}' disabled")
    except Exception as e:
        raise click.ClickException(str(e))


@schedule.command()
@click.argument("name")
def enable(name):
    """Enable a flow."""
    init_db()
    try:
        flow_service.enable_flow(name)
        click.echo(f"Flow '{name}' enabled")
    except Exception as e:
        raise click.ClickException(str(e))


def _end_session_hint(flow_name: str) -> str:
    """How to end the flow's session when cao-server can't do it."""
    return (
        f"\"tmux kill-session -t '=cao-flow-{flow_name}'\", or close the workspace "
        f"cao-flow-{flow_name} on Herdr"
    )


def _get_within(url: str, seconds: float) -> api_http.Response:
    """GET ``url`` and raise ``Timeout`` if the whole answer takes longer than ``seconds``.

    The timeout of Requests limits only the wait for the next piece of an answer. The thread
    is a daemon, so an unfinished request ends with the command.
    """
    answer: Future[api_http.Response] = Future()

    def ask() -> None:
        try:
            # A refusal after a redirect says nothing about cao-server, so do not follow one.
            answer.set_result(api_http.get(url, timeout=seconds, allow_redirects=False))
        except Exception as e:
            answer.set_exception(e)

    threading.Thread(target=ask, daemon=True).start()
    try:
        return answer.result(timeout=seconds)
    except TimeoutError as e:
        raise api_http.exceptions.Timeout(f"no complete answer in {seconds} seconds") from e


def _server_status(flow_name: str, terminal_id: str) -> Optional[TerminalStatus]:
    """Ask cao-server for the status of ``terminal_id``, ``None`` without a server or a row.

    This process never watched that terminal. On tmux its own status monitor reads
    ``unknown``, and on Herdr it can't know that the server still waits for the last output.
    A refused connection or the server's own not-found reply permits a local run. Other
    failed reads stop the run, a 404 for an unreadable row or from a proxy included.
    """
    try:
        response = _get_within(f"{API_BASE_URL}/terminals/{terminal_id}", MCP_REQUEST_TIMEOUT)
        if 300 <= response.status_code < 400:
            raise ValueError(f"the answer was a redirect (HTTP {response.status_code})")
        not_found = {"detail": f"Terminal '{terminal_id}' not found"}
        if response.status_code == 404 and response.json() == not_found:
            return None
        response.raise_for_status()
        return TerminalStatus(response.json()["status"])
    except (api_http.exceptions.RequestException, ValueError, KeyError, TypeError) as e:
        # Requests wraps urllib3's connection attempt error in the first argument.
        retry = e.args[0] if isinstance(e, api_http.exceptions.ConnectionError) and e.args else None
        if isinstance(retry, MaxRetryError):
            reason = retry.reason
            if isinstance(reason, NewConnectionError) and isinstance(
                reason.__cause__ or reason.__context__, ConnectionRefusedError
            ):
                return None
        raise click.ClickException(
            f"Could not ask cao-server if the flow's last agent (terminal {terminal_id}) is still "
            f"working: {e}. Its session was not replaced. Try again when cao-server answers, or end "
            f"that session without it: {_end_session_hint(flow_name)}."
        ) from e


async def _run_flow_with_pipeline(
    name: str, is_busy_elsewhere: Callable[[Optional[str]], bool], on_busy: Callable[[], None]
) -> bool:
    """Run a flow with the in-process event pipeline bootstrapped.

    ``execute_flow`` -> ``create_terminal`` -> ``provider.initialize`` relies on
    the StatusMonitor buffer being populated by the FIFO reader -> EventBus ->
    StatusMonitor pipeline. Outside the server that pipeline isn't running, so
    the event loop must be registered with the bus and the StatusMonitor/LogWriter
    consumers started here; otherwise ``wait_for_shell``/``wait_until_status``
    never see output and initialization hangs until timeout.
    """
    from cli_agent_orchestrator.services.event_bus import bus
    from cli_agent_orchestrator.services.log_writer import log_writer
    from cli_agent_orchestrator.services.status_monitor import status_monitor

    bus.set_loop(asyncio.get_running_loop())
    status_task = asyncio.create_task(status_monitor.run())
    log_task = asyncio.create_task(log_writer.run())
    try:
        return await flow_service.execute_flow(
            name, is_busy_elsewhere=is_busy_elsewhere, on_busy=on_busy
        )
    finally:
        status_task.cancel()
        log_task.cancel()
        await asyncio.gather(status_task, log_task, return_exceptions=True)


@schedule.command()
@click.argument("name")
def run(name: str) -> None:
    """Manually run a flow.

    Skipped if the previous flow session is busy.
    """
    init_db()
    busy = False
    session_name = f"cao-flow-{name}"

    def mark_busy() -> None:
        nonlocal busy
        busy = True

    def session_is_busy(terminal_id: Optional[str]) -> bool:
        if terminal_id is None:
            # A session is created before its terminal row, so another run can be starting it.
            raise click.ClickException(
                f"Session {session_name} has no terminal record, so another run may be starting "
                f"it. It was not replaced. Try again, or if it stays like this, end that "
                f"session: {_end_session_hint(name)}."
            )
        status = _server_status(name, terminal_id)
        busy = status == TerminalStatus.PROCESSING
        if not busy:
            current = list_current_session_terminals(session_name)
            busy = bool(not current or current[0]["id"] != terminal_id)
        if not busy and status == TerminalStatus.UNKNOWN:
            # The row is written before the agent starts, and until then it has no status.
            age = (datetime.now(timezone.utc) - current[0]["last_active"]).total_seconds()
            wait = init_allowance(current[0]["agent_profile"]) - int(age)
            if wait > 0:
                raise click.ClickException(
                    f"cao-server has no status for the agent in session {session_name}, so it may "
                    f"still be starting. It was not replaced. Try again in {wait} seconds, or "
                    f"first run 'cao shutdown --session {session_name}'."
                )
        return busy

    try:
        # execute_flow is async in the event-driven architecture (it awaits the
        # async create_terminal); drive it to completion from this sync command
        # with the event pipeline bootstrapped (see _run_flow_with_pipeline).
        executed = asyncio.run(_run_flow_with_pipeline(name, session_is_busy, mark_busy))
        if executed:
            click.echo(f"Flow '{name}' executed successfully")
        elif busy:
            click.echo(f"Flow '{name}' skipped (session {session_name} is busy)")
        else:
            click.echo(f"Flow '{name}' skipped (execute=false)")
    except Exception as e:
        raise click.ClickException(str(e))


@click.group(name="flow", hidden=True)
def flow():
    """[Deprecated] Alias for 'cao schedule'."""
    click.secho(
        "Warning: 'cao flow' is deprecated; use 'cao schedule' instead.",
        fg="yellow",
        err=True,
    )


# Share the same subcommand objects so alias behavior is identical (issue #378).
for _cmd in schedule.commands.values():
    flow.add_command(_cmd)
