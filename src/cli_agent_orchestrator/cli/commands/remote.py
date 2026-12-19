"""Experimental Remote CAO registration, checks and consent-gated connect."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import click

from cli_agent_orchestrator.services.remote.checks import check_box, check_json
from cli_agent_orchestrator.services.remote.connect import (
    ConnectError,
    connect,
    has_ssh_artifacts,
    remove_ssh_artifacts,
)
from cli_agent_orchestrator.services.remote.registry import (
    RemoteBox,
    RemoteConfigError,
    invalid_box_names,
    list_boxes,
    load,
    remove,
    save,
)
from cli_agent_orchestrator.services.remote.runner import Runner


@click.group()
def remote() -> None:
    """Register, check and connect to experimental Remote CAO boxes."""


@remote.command("add")
@click.argument("box")
@click.option("--instance-id", required=True)
@click.option("--region", required=True)
@click.option("--profile", required=True)
@click.option("--mode", type=click.Choice(["herdr", "tmux"]), default="herdr", show_default=True)
@click.option("--user")
def add(box: str, instance_id: str, region: str, profile: str, mode: str, user: str | None) -> None:
    """Register a Remote CAO box locally."""
    try:
        remote_box = RemoteBox(box, instance_id, region, profile, mode, user or "")
        save(remote_box)
    except RemoteConfigError as exc:
        raise click.UsageError(str(exc)) from exc
    click.echo(f"Added remote box '{remote_box.name}'.")


@remote.command("list")
def list_cmd() -> None:
    """List locally registered Remote CAO boxes."""
    boxes = list_boxes()
    invalid = invalid_box_names()
    if not boxes and not invalid:
        click.echo("No remote boxes registered.")
        return
    for box in boxes:
        click.echo(
            f"{box.name}\t{box.instance_id}\t{box.region}\t{box.aws_profile}\t{box.mode}\t{box.user}"
        )
    for name in invalid:
        click.echo(f"{name}\tinvalid")
        click.echo(
            f"Warning: remote box '{name}' has invalid configuration; "
            f"fix its registration or run 'cao remote remove {name}'.",
            err=True,
        )


@remote.command("remove")
@click.argument("box")
@click.option("--yes", is_flag=True, help="Approve SSH artifact cleanup without prompting.")
def remove_cmd(box: str, yes: bool) -> None:
    """Remove a local Remote CAO box registration."""
    try:
        try:
            remote_box = load(box)
        except RemoteConfigError:
            remove(box)
            click.echo(
                f"Warning: could not clean managed SSH artifacts for cao-{box}; "
                f"inspect ~/.ssh/config and ~/.ssh/cao_known_hosts manually.",
                err=True,
            )
            click.echo(f"Removed remote box '{box}'.")
            return
        home = Path.home()
        try:
            artifacts_present = has_ssh_artifacts(remote_box, home)
        except OSError:
            click.echo(
                f"SSH config could not be checked; inspect {home / '.ssh' / 'config'} "
                f"and CAO SSH artifacts for cao-{remote_box.name} manually.",
                err=True,
            )
            artifacts_present = False
        if artifacts_present:
            action = f"Remove managed SSH entries for cao-{remote_box.name}"
            click.echo(action)
            if not (yes or click.confirm(f"{action}?", default=False)):
                raise click.exceptions.Exit(1)
            remove_ssh_artifacts(remote_box, home)
        remove(remote_box.name)
    except RemoteConfigError as exc:
        raise click.UsageError(str(exc)) from exc
    except (ConnectError, OSError, UnicodeError) as exc:
        click.echo(str(exc), err=True)
        raise click.exceptions.Exit(1) from exc
    click.echo(f"Removed remote box '{box}'.")


@remote.command("check")
@click.argument("box")
@click.option("--json", "as_json", is_flag=True, help="Print machine-readable check results.")
def check_cmd(box: str, as_json: bool) -> None:
    """Read-only prerequisite checks; never modifies the laptop or box."""
    try:
        checks = check_box(load(box))
    except RemoteConfigError as exc:
        raise click.UsageError(str(exc)) from exc
    if as_json:
        click.echo(json.dumps(check_json(checks), sort_keys=True))
    else:
        for result in checks:
            click.echo(result.rendered())
    if any(result.status == "FIX" for result in checks):
        raise click.exceptions.Exit(1)


def _stdin_is_terminal() -> bool:
    return sys.stdin is not None and sys.stdin.isatty()


@remote.command("connect")
@click.argument("box")
@click.option("--no-attach", is_flag=True, help="Print connection instructions without attaching.")
@click.option(
    "--yes",
    is_flag=True,
    help="Approve each setup action without prompting; never a host-key replacement.",
)
@click.option(
    "--rekey",
    is_flag=True,
    help=(
        "Replace a changed, invalid or duplicate pinned host key after confirmation in a "
        "terminal, even with --yes."
    ),
)
def connect_cmd(box: str, no_attach: bool, yes: bool, rekey: bool) -> None:
    """Set up an experimental Remote CAO connection after confirmation."""
    try:
        remote_box = load(box)

        def confirm_replacement(action: str) -> bool:
            # Replacing a pinned host key is a trust decision: --yes never approves it.
            if not _stdin_is_terminal():
                raise ConnectError(
                    f"{action}: this needs confirmation in a terminal, and --yes does not "
                    f"give it. Verify the box's host key, then rerun 'cao remote connect "
                    f"{remote_box.name} --rekey' in a terminal, or remove the "
                    f"cao-{remote_box.name} lines from ~/.ssh/cao_known_hosts and rerun connect"
                )
            return click.confirm(f"{action}?", default=False)

        status = connect(
            remote_box,
            runner=Runner(),
            home=Path.home(),
            ask=lambda action: yes or click.confirm(f"{action}?", default=False),
            tell=click.echo,
            no_attach=no_attach,
            rekey=rekey,
            confirm=confirm_replacement,
        )
        if status:
            raise click.exceptions.Exit(status)
    except RemoteConfigError as exc:
        raise click.UsageError(str(exc)) from exc
    except (ConnectError, OSError, UnicodeError) as exc:
        click.echo(str(exc), err=True)
        raise click.exceptions.Exit(1) from exc
