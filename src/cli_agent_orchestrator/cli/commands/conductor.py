"""Bind CAO features to your conductor: `cao conductor backlog` (#1648 slice 2b)."""

import json
import re
import sys
from uuid import uuid4

import click

from cli_agent_orchestrator.cli.commands.backlog import _call, _mutation, _path, _show

TERMINAL_ID = re.compile(r"^[0-9a-f]{8}$")
# A script can branch on these exit codes; it should never parse the text.
EXIT_CODES = {"no_root_terminal": 3, "several_root_terminals": 4, "no_live_launch": 5}


def _interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


@click.group(name="conductor", invoke_without_command=True)
@click.pass_context
def conductor(ctx: click.Context) -> None:
    """Manage how CAO features find your conductor."""
    if ctx.invoked_subcommand is None:
        click.echo(ctx.get_help())


@conductor.group(name="backlog", invoke_without_command=True)
@click.option("--workplace", required=False, default=None, metavar="SLUG")
@click.option("--json", "as_json", is_flag=True, help="Print JSON.")
@click.pass_context
def backlog(ctx: click.Context, workplace: str | None, as_json: bool) -> None:
    """Show, set or clear the backlog's conductor.

    With no subcommand, show the workplace's binding: terminal, launch, and whether it is
    live, ended or missing. Run set and clear from your own shell; inside a CAO terminal
    they are refused.
    """
    if ctx.invoked_subcommand is not None:
        # One place for the slug: a request only goes to the workplace typed next to the verb.
        if workplace is not None:
            raise click.UsageError("--workplace goes after set or clear")
        if as_json:
            raise click.UsageError("--json goes after set")
        return
    if workplace is None:
        raise click.UsageError("Missing option '--workplace'.")
    value = _call("GET", _path(workplace) + "/conductor")
    if as_json:
        _show(value, True)
        return
    binding = value.get("binding")
    click.echo(f"conductor: {value.get('conductor')}")
    if binding:
        click.echo(
            f"terminal {binding.get('terminal_id')}, launch {binding.get('launch_id')}, "
            f"session {binding.get('session_name') or '-'}, "
            f"started {binding.get('started_at') or '-'}"
        )
    untagged = value.get("untagged_workers") or {}
    if untagged.get("total"):
        click.echo(f"untagged workers: {untagged['total']}")
        for worker in untagged.get("workers", []):
            click.echo(
                f"  launch {worker.get('launch_id')}  {worker.get('target_name') or '-'}"
                f"  {worker.get('primitive') or '-'}"
            )
    if value.get("orphan_tasks"):
        click.echo(f"orphan tasks: {value['orphan_tasks']}")


def _terminal_lines(terminals: list[dict]) -> None:
    for entry in terminals:
        click.echo(
            f"  {entry.get('terminal_id')}  {entry.get('agent_profile') or '-'}"
            f"  started {entry.get('started_at') or '-'}"
            f"  {entry.get('working_directory') or '-'}  {entry.get('reason')}"
        )


def _refused(body: dict) -> None:
    reason = body.get("reason")
    session = body.get("session")
    terminals = body.get("terminals") or []
    if reason == "several_root_terminals":
        roots = [entry for entry in terminals if entry.get("reason") == "root"]
        click.echo(f"session {session} has {len(roots)} root terminals:")
        _terminal_lines(terminals)
        click.echo("Run set with one terminal id.")
    elif reason == "no_root_terminal":
        click.echo(f"session {session} has no live root terminal")
        _terminal_lines(terminals)
        click.echo("Start the conductor first, or pass a terminal id.")
    else:
        click.echo(f"terminal {body.get('terminal_id')} has no live launch")
        click.echo("Start the conductor first, or pass a session name.")


def _pick(workplace: str) -> dict:
    """List the live operator-root terminals and send only the chosen terminal id."""
    listed = _call("GET", _path(workplace) + "/conductor/candidates")
    rows = listed.get("candidates") or []
    if not rows:
        click.echo("No live root terminal to bind. Start the conductor first.")
        raise SystemExit(1)
    for number, row in enumerate(rows, 1):
        mark = "*" if row.get("under_workplace_root") else " "
        click.echo(
            f"{number:>3}{mark} {row['session']}  {row['terminal_id']}"
            f"  {row.get('agent_profile') or '-'}  started {row.get('started_at') or '-'}"
            f"  {row.get('working_directory') or '-'}"
        )
    if any(row.get("under_workplace_root") for row in rows):
        click.echo("* under this workplace's root")
    total = listed.get("total", len(rows))
    if total > len(rows):
        click.echo(f"showing {len(rows)} of {total}; pass a session name or terminal id")
    choice = click.prompt(f"Bind which one? [1-{len(rows)}]", type=click.IntRange(1, len(rows)))
    # The server resolves the launch at PUT time; nothing else from the list is sent.
    return {"terminal_id": rows[choice - 1]["terminal_id"]}


@backlog.command("set")
@click.argument("target", required=False)
@click.option("--workplace", required=True, metavar="SLUG")
@click.option("--json", "as_json", is_flag=True, help="Print JSON.")
@_mutation
def set_conductor(workplace, request_key, target, as_json):
    """Bind the backlog's conductor to a session or terminal.

    TARGET is a session name (CAO picks that session's root terminal: the one no agent
    started) or an 8-hex terminal id. With no TARGET in an interactive terminal, choose from
    a numbered list. CAO resolves the current launch, and refuses when it finds none or more
    than one.
    """
    if target is None:
        if not _interactive():
            raise click.UsageError("TARGET is required when not run interactively")
        body = _pick(workplace)
    elif TERMINAL_ID.match(target):
        body = {"terminal_id": target}
    else:
        body = {"session": target}
    status, value = _call(
        "PUT",
        _path(workplace) + "/conductor",
        conflict_body=True,
        json=body,
        headers={"Idempotency-Key": request_key or uuid4().hex},
    )
    if as_json:
        click.echo(json.dumps(value, ensure_ascii=True))
    if status == 409:
        code = EXIT_CODES.get(value.get("reason"))
        if code is None:
            raise click.ClickException("backlog conflict")
        if not as_json:
            _refused(value)
        raise SystemExit(code)
    if as_json:
        return
    resolved = value.get("resolved") or {}
    verb = "requested" if value.get("status") == "pending" else value.get("status")
    click.echo(
        f"Bind {verb} (request {str(value.get('request_id'))[:12]}...): "
        f"terminal {resolved.get('terminal_id')}, {resolved.get('agent_profile') or '-'}, "
        f"session {resolved.get('session')}, launch started {resolved.get('started_at') or '-'}, "
        f"in {resolved.get('working_directory') or '-'}."
    )
    if value.get("status") == "pending":
        click.echo(
            "It applies at the next refresh; run "
            f"`cao backlog refresh --workplace {workplace}` to apply it now."
        )


@backlog.command("clear")
@click.option("--workplace", required=True, metavar="SLUG")
@_mutation
def clear_conductor(workplace, request_key):
    """Unbind the backlog's conductor."""
    _show(
        _call(
            "DELETE",
            _path(workplace) + "/conductor",
            headers={"Idempotency-Key": request_key or uuid4().hex},
        )
    )
