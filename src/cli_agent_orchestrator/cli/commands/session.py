"""Session commands for CLI Agent Orchestrator."""

import json
import sys
import time
from urllib.parse import quote

import click

from cli_agent_orchestrator.constants import API_BASE_URL
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.utils import api_http
from cli_agent_orchestrator.utils.terminal import poll_until_done

# Default poll timeout for sync send (seconds). Pass --timeout to override.
_DEFAULT_SEND_TIMEOUT = 300


def _get_sessions():
    response = api_http.get(f"{API_BASE_URL}/sessions")
    response.raise_for_status()
    return response.json()


def _get_terminals(session_name):
    response = api_http.get(f"{API_BASE_URL}/sessions/{quote(session_name, safe='')}/terminals")
    response.raise_for_status()
    return response.json()


def _get_terminal(terminal_id):
    response = api_http.get(f"{API_BASE_URL}/terminals/{terminal_id}")
    response.raise_for_status()
    return response.json()


def _get_terminal_output(terminal_id):
    response = api_http.get(
        f"{API_BASE_URL}/terminals/{terminal_id}/output", params={"mode": "last"}
    )
    response.raise_for_status()
    return response.json()


def _resolve_conductor(session_name):
    """Return (conductor, all_terminals) for a session.

    Index 0 is the session's oldest surviving terminal — normally its conductor
    — per the order guaranteed by ``GET /sessions/{name}/terminals``; see that
    endpoint's description, including why it is best-effort rather than an
    identity.
    """
    terminals = _get_terminals(session_name)
    if not terminals:
        raise click.ClickException(f"No terminals found for session '{session_name}'")
    return terminals[0], terminals


def _format_agent_label(terminal):
    """Human instance label first, with the role/profile retained as context."""
    display_name = terminal.get("display_name")
    profile = terminal.get("agent_profile") or "N/A"
    return f"{display_name} ({profile})" if display_name else profile


def _format_launch_model(terminal):
    """Return operator text for the stored launch-model state."""
    honored = terminal.get("model_honored")
    if honored is None:
        return "unknown", "unknown"
    return terminal.get("model") or "provider default", "yes" if honored else "no"


def _format_kept_until(value) -> str:
    """A kept worker's window end (an ISO time from the API) as ``YYYY-MM-DD HH:MM``."""
    if not value:
        return "-"
    text = str(value).replace("T", " ")
    return text[:16] + (" UTC" if text.endswith(("Z", "+00:00")) else "")


@click.group()
def session():
    """Manage CAO sessions.

    Requires a running cao-server.

    \b
    Examples:
      cao session list
      cao session status cao-1a2b3c4d --workers
      cao session send cao-1a2b3c4d "Summarize your progress" --timeout 600
    """


@session.command("list")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON")
def list_sessions(as_json):
    """List all active CAO sessions.

    Requires a running cao-server.
    """
    try:
        sessions = _get_sessions()
    except api_http.exceptions.RequestException as e:
        raise click.ClickException(f"Failed to connect to cao-server: {e}")

    if not sessions:
        if as_json:
            click.echo("[]")
        else:
            click.echo("No active sessions")
        return

    rows = []
    for s in sessions:
        try:
            terminals = _get_terminals(s["name"])
            # Index 0 is the conductor — see _resolve_conductor.
            conductor = terminals[0] if terminals else None
            if conductor:
                conductor = _get_terminal(conductor["id"])
            rows.append((s["name"], conductor, len(terminals)))
        except api_http.exceptions.RequestException:
            # A failed lookup is not evidence the session is gone: reading a
            # terminal's live status can fail while the session is still alive
            # (the session-read handler surfaces such failures as a 500).
            # Dropping the row here would make the session vanish from the
            # listing — indistinguishable, to the script/CI consumers --json
            # exists for, from the session having been shut down. Keep the
            # session and mark it unavailable instead. ``terminal_count=None``
            # is the marker; a healthy session with zero terminals has 0.
            rows.append((s["name"], None, None))

    if as_json:
        result = []
        for name, conductor, terminal_count in rows:
            record = {
                "session": name,
                "conductor": (
                    {
                        "id": conductor["id"],
                        "agent_profile": conductor.get("agent_profile"),
                        **(
                            {"display_name": conductor.get("display_name")}
                            if conductor.get("display_name")
                            else {}
                        ),
                        "provider": conductor.get("provider"),
                        "status": conductor.get("status"),
                    }
                    if conductor
                    else None
                ),
                "terminal_count": terminal_count,
            }
            if terminal_count is None:
                # The fixed marker, not the exception text: a monitoring
                # script diffs this value, and a transient error message is
                # not a contract.
                record["error"] = "unavailable"
            result.append(record)
        click.echo(json.dumps(result, indent=2))
    else:
        click.echo(f"{'SESSION':<25} {'CONDUCTOR':<12} {'STATUS':<15} {'TERMINALS':<10}")
        click.echo("-" * 65)
        for name, conductor, terminal_count in rows:
            if terminal_count is None:
                click.echo(f"{name:<25} {'N/A':<12} {'UNAVAILABLE':<15} {'N/A':<10}")
                continue
            conductor_id = (
                (conductor.get("display_name") or conductor["id"]) if conductor else "N/A"
            )
            status = conductor.get("status", "N/A") if conductor else "N/A"
            click.echo(f"{name:<25} {conductor_id:<12} {status:<15} {terminal_count:<10}")


@session.command()
@click.argument("session_name")
@click.option("--terminal", "terminal_id", help="Target a specific terminal ID")
@click.option(
    "--workers",
    is_flag=True,
    help="Show all non-conductor terminals (ignored when --terminal is set)",
)
@click.option("--json", "as_json", is_flag=True, help="Output as JSON")
def status(session_name, terminal_id, workers, as_json):
    """Show status of a session's conductor (or specific terminal).

    Requires a running cao-server.
    """
    try:
        if terminal_id:
            target = _get_terminal(terminal_id)
            all_terminals = []
        else:
            conductor_raw, all_terminals = _resolve_conductor(session_name)
            target = _get_terminal(conductor_raw["id"])
            if workers:
                # The session list contains stored metadata, not live status.
                # Read workers through the same detail endpoint as the conductor.
                all_terminals[1:] = [_get_terminal(t["id"]) for t in all_terminals[1:]]
    except api_http.exceptions.RequestException as e:
        raise click.ClickException(f"Failed to connect to cao-server: {e}")

    try:
        output_data = _get_terminal_output(target["id"])
        last_output = output_data.get("output")
    except api_http.exceptions.RequestException:
        last_output = None

    if as_json:
        # A --terminal target is not the session's conductor; keying it as
        # "conductor" misreports an arbitrary worker as the conductor to the
        # script/CI consumers --json exists for. The default view targets the
        # conductor, where the key is accurate.
        target_key = "terminal" if terminal_id else "conductor"
        result = {
            "session": session_name,
            target_key: {
                "id": target["id"],
                "agent_profile": target.get("agent_profile"),
                **(
                    {"display_name": target.get("display_name")}
                    if target.get("display_name")
                    else {}
                ),
                "provider": target.get("provider"),
                "model": target.get("model"),
                "model_honored": target.get("model_honored"),
                "status": target.get("status"),
                "ephemeral": target.get("ephemeral") is True,
                "last_output": last_output,
            },
        }
        if workers and not terminal_id:
            result["workers"] = [
                {
                    "id": t["id"],
                    "agent_profile": t.get("agent_profile"),
                    **({"display_name": t.get("display_name")} if t.get("display_name") else {}),
                    "provider": t.get("provider"),
                    "model": t.get("model"),
                    "model_honored": t.get("model_honored"),
                    "status": t.get("status"),
                    "ephemeral": t.get("ephemeral") is True,
                    # #1225: only for a kept worker, so the output is unchanged otherwise.
                    **({"kept_until": t.get("kept_until")} if t.get("kept_until") else {}),
                }
                for t in all_terminals[1:]
            ]
        click.echo(json.dumps(result, indent=2))
        return

    click.echo(f"Session:  {session_name}")
    click.echo(f"Terminal: {target['id']}")
    click.echo(f"Agent:    {_format_agent_label(target)}")
    click.echo(f"Provider: {target.get('provider', 'N/A')}")
    target_model, target_honored = _format_launch_model(target)
    click.echo(f"Model:    {target_model}")
    click.echo(f"Honored:  {target_honored}")
    click.echo(f"Status:   {target.get('status', 'N/A')}")
    if target.get("ephemeral") is True:
        click.echo("Ephemeral: yes")

    if last_output:
        lines = last_output.splitlines()
        truncated = lines[:20]
        click.echo("\nLast response:")
        click.echo("\n".join(truncated))
        if len(lines) > 20:
            click.echo(f"... ({len(lines) - 20} more lines)")
    else:
        click.echo("\nNo last response available")

    if workers and not terminal_id:
        worker_terminals = all_terminals[1:]
        if worker_terminals:
            # #1225: a KEPT UNTIL column, only when some worker is kept, so the
            # table is unchanged while keeping finished agents is off.
            any_kept = any(t.get("kept_until") for t in worker_terminals)
            any_ephemeral = any(t.get("ephemeral") is True for t in worker_terminals)
            ephemeral_header = f" {'EPHEMERAL':<9}" if any_ephemeral else ""
            kept_header = f" {'KEPT UNTIL':<20}" if any_kept else ""
            click.echo(
                f"\n{'ID':<12} {'AGENT':<20} {'PROVIDER':<15} "
                f"{'MODEL':<20} {'HONORED':<8} {'STATUS':<15}{ephemeral_header}{kept_header}"
            )
            click.echo("-" * ((116 if any_kept else 95) + (10 if any_ephemeral else 0)))
            for t in worker_terminals:
                worker_model, worker_honored = _format_launch_model(t)
                ephemeral_cell = (
                    f" {'yes' if t.get('ephemeral') is True else '':<9}" if any_ephemeral else ""
                )
                kept_cell = f" {_format_kept_until(t.get('kept_until')):<20}" if any_kept else ""
                click.echo(
                    f"{t['id']:<12} {_format_agent_label(t):<20} "
                    f"{t.get('provider', 'N/A'):<15} "
                    f"{worker_model:<20} "
                    f"{worker_honored:<8} {t.get('status', 'N/A'):<15}{ephemeral_cell}{kept_cell}"
                )
        else:
            click.echo("\nNo worker terminals")


@session.command()
@click.argument("session_name")
@click.argument("message")
@click.option("--terminal", "terminal_id", help="Send to a specific terminal ID")
@click.option(
    "--async", "is_async", is_flag=True, help="Send and return immediately without waiting"
)
@click.option(
    "--timeout",
    "timeout",
    type=int,
    default=None,
    help=f"Timeout in seconds (default: {_DEFAULT_SEND_TIMEOUT}s; ignored with --async)",
)
def send(session_name, message, terminal_id, is_async, timeout):
    """Send a message to a session's conductor (or specific terminal).

    Requires a running cao-server.
    """
    try:
        if terminal_id:
            target_id = terminal_id
        else:
            conductor, _ = _resolve_conductor(session_name)
            target_id = conductor["id"]

        status_resp = api_http.get(f"{API_BASE_URL}/terminals/{target_id}")
        status_resp.raise_for_status()
        status_payload = status_resp.json()
        status_payload = status_payload if isinstance(status_payload, dict) else {}
        current_status = status_payload.get("status")
        # "completed" is a valid pre-send state: the terminal has finished its
        # previous task and is ready to accept a new message.
        if current_status not in (TerminalStatus.IDLE, TerminalStatus.COMPLETED):
            raise click.ClickException(
                f"Terminal {target_id} is currently {current_status}. Wait for it to finish before sending."
            )

        response = api_http.post(
            f"{API_BASE_URL}/terminals/{target_id}/input",
            params={"message": message},
        )
        response.raise_for_status()
        # The dispatch boundary names the turn we just started, so the wait below
        # can refuse a status earned before it — otherwise the previous turn's
        # COMPLETED, still on screen, ends the wait at once and we print its
        # answer or a half-drawn frame (#735). An older cao-server omits it; then
        # we fall back to the flat sleep and the frame-based wait.
        input_payload = response.json()
        input_payload = input_payload if isinstance(input_payload, dict) else {}
        boundary = input_payload.get("dispatch_boundary")
        boundary = boundary if isinstance(boundary, int) else None
    except (api_http.exceptions.RequestException, ValueError) as e:
        raise click.ClickException(f"Failed to connect to cao-server: {e}")

    if is_async:
        click.echo(f"Message sent to terminal {target_id}")
        return

    if boundary is None:
        time.sleep(3)
    effective_timeout = timeout if timeout is not None else _DEFAULT_SEND_TIMEOUT
    interrupted = False
    try:
        poll_until_done(target_id, effective_timeout, min_generation=boundary)
    except KeyboardInterrupt:
        interrupted = True

    try:
        output_resp = api_http.get(
            f"{API_BASE_URL}/terminals/{target_id}/output",
            params={"mode": "last"},
        )
        output_resp.raise_for_status()
        output = output_resp.json().get("output", "")
        if output:
            click.echo(output)
    except api_http.exceptions.RequestException as exc:
        if not interrupted:
            raise click.ClickException(f"Failed to retrieve the agent response: {exc}") from exc

    if interrupted:
        sys.exit(130)
