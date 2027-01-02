"""Operator commands for the server's checked backlog."""

import json
import os
from difflib import get_close_matches
from functools import wraps
from time import sleep
from uuid import uuid4

import click
from pydantic import ValidationError
from requests import RequestException

from cli_agent_orchestrator.cli.main import (
    _attempts_visible,
    _backlog_mode,
    _messages_visible,
    _wakes_visible,
)
from cli_agent_orchestrator.constants import API_BASE_URL
from cli_agent_orchestrator.services.backlog.models import DIGEST_ADAPTER, SLUG_ADAPTER
from cli_agent_orchestrator.utils import api_http

# Client wait budget for a local call. Request receipts can be retried by idempotency key.
REQUEST_TIMEOUT_SECONDS = 30
# Give the background refresh (normally debounced by two seconds) a chance to record outcomes.
ANSWER_RECEIPT_DELAY_SECONDS = 3
ANSWER_RESTART_HINT = "restart cao-server after the update to use backlog answer"

workplace_option = click.option("--workplace", required=True, metavar="SLUG")
json_option = click.option("--json", "as_json", is_flag=True, help="Print JSON.")
SLICE1_STATES = ("waiting", "unknown", "queued", "ready", "done", "cancelled")
ATTEMPT_LEAVES = frozenset({"attempts", "close-attempt"})
# Slice 3 (3a-1, 3a-2): listed and found only while the CLI's settings show wakes active.
WAKE_LEAVES = frozenset({"wakes", "needs-you", "answer"})
weights = click.Choice(["light", "heavy"])


class _States(click.Choice):
    """Slice 1's states, plus `working` only while attempts are active."""

    def __init__(self):
        super().__init__(SLICE1_STATES)

    @property
    def choices(self):
        return SLICE1_STATES + (("working",) if _attempts_visible() else ())

    @choices.setter
    def choices(self, value):
        pass


accept_states = _States()


class _BacklogGroup(click.Group):
    def list_commands(self, ctx):
        if _backlog_mode() == "diagnostic":
            return ["status"]
        names = super().list_commands(ctx)
        if not _attempts_visible():
            names = [name for name in names if name not in ATTEMPT_LEAVES]
        if not _wakes_visible():
            names = [name for name in names if name not in WAKE_LEAVES]
        return names

    def get_command(self, ctx, cmd_name):
        if _backlog_mode() == "diagnostic" and cmd_name != "status":
            return None
        if cmd_name in ATTEMPT_LEAVES and not _attempts_visible():
            return None
        if cmd_name in WAKE_LEAVES and not _wakes_visible():
            return None
        return super().get_command(ctx, cmd_name)

    def resolve_command(self, ctx, args):
        try:
            return super().resolve_command(ctx, args)
        except click.UsageError as exc:
            # Click 8.4 suggests from every registered name, so it would name the hidden leaf. Only
            # its unknown-command error does; older versions have neither the class nor the hint.
            unknown = getattr(click.exceptions, "NoSuchCommand", ())
            if isinstance(exc, unknown) and not _wakes_visible():
                names = [name for name in self.commands if name not in {"needs-you", "answer"}]
                setattr(exc, "possibilities", get_close_matches(exc.command_name, names))
            raise


@click.group(cls=_BacklogGroup)
def backlog():
    """Inspect and manage the checked backlog."""


def _operator(command):
    @wraps(command)
    def guarded(*args, **kwargs):
        if "CAO_TERMINAL_ID" in os.environ:
            raise click.ClickException("backlog mutations are for operators outside CAO terminals")
        return command(*args, **kwargs)

    return guarded


def _mutation(command):
    return click.option("--request-key", help="Reuse a key to retry the same request.")(
        _operator(command)
    )


def _validated(adapter, value, label):
    try:
        return adapter.validate_python(value)
    except ValidationError:
        raise click.ClickException(f"invalid {label}") from None


def _path(workplace):
    return "/workplaces/" + _validated(SLUG_ADAPTER, workplace, "workplace slug")


_CLIENTS = {"GET": "get", "POST": "post", "PUT": "put", "DELETE": "delete"}


def _call(method, path, *, conflict_body=False, missing_route_hint=None, **kwargs):
    """Call the backlog server. With conflict_body, return (status, body) and pass a 409 back.

    Only the conductor commands pass conflict_body; every other leaf keeps its fixed messages.
    """
    client = getattr(api_http, _CLIENTS[method])
    try:
        response = client(
            API_BASE_URL.rstrip("/") + "/backlog" + path,
            timeout=REQUEST_TIMEOUT_SECONDS,
            allow_redirects=False,
            **kwargs,
        )
    except api_http.AuthNotConfiguredError as exc:
        raise click.ClickException(str(exc)) from None
    except RequestException:
        raise click.ClickException("could not reach the backlog server") from None
    if conflict_body and response.status_code == 409:
        try:
            body = response.json()
        except ValueError:
            body = None
        return 409, body if isinstance(body, dict) else {}
    if response.status_code >= 300:
        if response.status_code == 404 and missing_route_hint is not None:
            try:
                body = response.json()
            except ValueError:
                body = None
            if body != {"detail": "backlog record missing"}:
                raise click.ClickException(missing_route_hint)
        messages = {
            401: "backlog authentication required",
            403: "backlog access refused",
            404: "backlog record or route missing",
            409: "backlog conflict",
            413: "backlog request exceeds size limit",
            422: "invalid backlog input",
            503: "backlog storage unavailable",
        }
        error = click.ClickException(messages.get(response.status_code, "backlog request failed"))
        error.status_code = response.status_code
        raise error
    if conflict_body:
        try:
            value = response.json()
        except ValueError:
            raise click.ClickException("backlog request failed") from None
        return response.status_code, value
    return response.json()


def _show(value, as_json=False):
    if as_json:
        click.echo(json.dumps(value, ensure_ascii=True))
    elif "items" in value:
        for item in value["items"]:
            click.echo(f"{item['key']}  {item['state']}  {item['title']}")
        if value["next_cursor"]:
            click.echo(f"Next cursor: {value['next_cursor']}")
    else:
        click.echo(json.dumps(value, indent=2, ensure_ascii=True))


def _request(workplace, request_key, kind, **fields):
    return _call(
        "POST",
        _path(workplace) + "/requests",
        json={
            "kind": kind,
            **{key: value for key, value in fields.items() if value is not None},
        },
        headers={"Idempotency-Key": request_key or uuid4().hex},
    )


def _submit(workplace, request_key, kind, **fields):
    _show(_request(workplace, request_key, kind, **fields))


def _item_path(workplace, key):
    path = _path(workplace) + "/items"
    matches = _call("GET", path, params={"key": key})["items"]
    if not matches:
        raise click.ClickException("backlog item missing")
    return path + "/" + matches[0]["item_id"]


def _check(text):
    try:
        return json.loads(text) if text is not None else None
    except (ValueError, RecursionError):
        raise click.ClickException("check must be a JSON object") from None


@backlog.command()
@click.option("--workplace", metavar="SLUG")
@json_option
def status(workplace, as_json):
    """Show activation and refresh status."""
    params = {"workplace": workplace} if workplace is not None else {}
    _show(_call("GET", "/status", params=params), as_json)


@backlog.command("list")
@workplace_option
@click.option("--state", type=accept_states)
@click.option("--after")
@json_option
def list_items(workplace, state, after, as_json):
    """List the workplace's projected items."""
    params = {
        key: value for key, value in {"state": state, "after": after}.items() if value is not None
    }
    _show(_call("GET", _path(workplace) + "/items", params=params), as_json)


@backlog.command()
@workplace_option
@click.argument("key")
@json_option
def show(workplace, key, as_json):
    """Show an item, its blockers, and its check receipt."""
    _show(_call("GET", _item_path(workplace, key)), as_json)


@backlog.command()
@workplace_option
@click.argument("key")
@click.option("--after", type=click.IntRange(min=0), default=0)
@json_option
def history(workplace, key, after, as_json):
    """Read an item's metadata history."""
    _show(_call("GET", _item_path(workplace, key) + "/history", params={"after": after}), as_json)


@backlog.command()
@workplace_option
@click.argument("request_id")
@json_option
def request(workplace, request_id, as_json):
    """Look up the durable outcome of a request."""
    digest = _validated(DIGEST_ADAPTER, request_id, "request ID")
    _show(_call("GET", _path(workplace) + "/requests/" + digest), as_json)


def _addition(command):
    for decorator in (
        click.argument("key"),
        click.option("--title", required=True),
        click.option("--group"),
        click.option("--priority", type=click.IntRange(-100, 100), default=0),
        click.option("--weight", type=weights, default="light"),
        click.option("--check"),
        workplace_option,
        _mutation,
    ):
        command = decorator(command)
    return command


@backlog.command()
@_addition
def add(workplace, request_key, key, title, group, priority, weight, check):
    """Append a request to add a draft item."""
    _submit(
        workplace,
        request_key,
        "add",
        key=key,
        title=title,
        group=group,
        priority=priority,
        weight=weight,
        check=_check(check),
    )


@backlog.command()
@_addition
def propose(workplace, request_key, key, title, group, priority, weight, check):
    """Append a proposal for a draft item."""
    _submit(
        workplace,
        request_key,
        "propose",
        key=key,
        title=title,
        group=group,
        priority=priority,
        weight=weight,
        check=_check(check),
    )


@backlog.command()
@workplace_option
@click.argument("key", required=False)
@click.option("--group")
@_mutation
def approve(workplace, request_key, key, group):
    """Approve and freeze the check of an item or current group."""
    if (key is None) == (group is None):
        raise click.ClickException("supply one item key or --group")
    _submit(workplace, request_key, "approve", key=key, group=group)


@backlog.command()
@workplace_option
@click.argument("key")
@_mutation
def accept(workplace, request_key, key):
    """Record advisory acceptance of the current frozen check."""
    path = _item_path(workplace, key)
    check_hash = _call("GET", path)["check_hash"]
    if check_hash is None:
        raise click.ClickException("approval is required before acceptance")
    _show(
        _call(
            "POST",
            path + "/accept",
            json={"check_hash": check_hash},
            headers={"Idempotency-Key": request_key or uuid4().hex},
        )
    )


@backlog.command()
@workplace_option
@click.argument("key")
@click.option("--waiting-on", required=True)
@click.option("--on", required=True)
@click.option("--ask", required=True)
@click.option("--return-days", type=click.IntRange(1, 365))
@_mutation
def hold(workplace, request_key, key, waiting_on, on, ask, return_days):
    """File a structured hold on an item."""
    _submit(
        workplace,
        request_key,
        "hold",
        key=key,
        who=waiting_on,
        on=on,
        ask=ask,
        return_days=return_days,
    )


@backlog.command()
@workplace_option
@click.argument("key")
@click.argument("hold_id")
@_mutation
def release(workplace, request_key, key, hold_id):
    """Release an item's hold by its request ID."""
    _submit(workplace, request_key, "release", key=key, hold_id=hold_id)


@backlog.command()
@workplace_option
@click.argument("key")
@_mutation
def cancel(workplace, request_key, key):
    """Cancel an open item."""
    _submit(workplace, request_key, "cancel", key=key)


@backlog.command()
@workplace_option
@click.argument("key")
@click.option("--reason", required=True)
@_mutation
def park(workplace, request_key, key, reason):
    """Park an item with a short reason."""
    _submit(workplace, request_key, "park", key=key, reason=reason)


@backlog.command()
@workplace_option
@click.argument("key")
@_mutation
def unpark(workplace, request_key, key):
    """Return a parked item to the normal eligibility rules."""
    _submit(workplace, request_key, "unpark", key=key)


@backlog.command()
@workplace_option
@click.argument("key")
@click.argument("dependency_key")
@_mutation
def depend(workplace, request_key, key, dependency_key):
    """Require another workplace item to finish first."""
    _submit(workplace, request_key, "depend", key=key, dependency_key=dependency_key)


@backlog.command()
@workplace_option
@click.argument("key")
@click.argument("dependency_key")
@_mutation
def undepend(workplace, request_key, key, dependency_key):
    """Remove an item's dependency."""
    _submit(workplace, request_key, "undepend", key=key, dependency_key=dependency_key)


@backlog.command()
@workplace_option
@click.argument("key")
@click.argument("priority", type=click.IntRange(-100, 100))
@_mutation
def prioritise(workplace, request_key, key, priority):
    """Set an item's priority."""
    _submit(workplace, request_key, "prioritise", key=key, priority=priority)


@backlog.command()
@workplace_option
@click.argument("key")
@click.argument("weight", type=weights)
@_mutation
def weight(workplace, request_key, key, weight):
    """Set an item's weight."""
    _submit(workplace, request_key, "set_weight", key=key, weight=weight)


@backlog.command()
@workplace_option
@click.argument("key")
@click.option("--check", required=True)
@_mutation
def set_check(workplace, request_key, key, check):
    """Set a draft item's completion check."""
    _submit(workplace, request_key, "set_check", key=key, check=_check(check))


@backlog.command()
@workplace_option
@json_option
@_operator
def refresh(workplace, as_json):
    """Run a server-side workspace refresh."""
    _show(_call("POST", _path(workplace) + "/refresh"), as_json)


@backlog.command()
@workplace_option
@click.argument("key")
@click.option("--after", metavar="ATTEMPT_ID")
@json_option
def attempts(workplace, key, after, as_json):
    """List an item's attempts, newest first."""
    params = {"after": after} if after is not None else {}
    value = _call("GET", _item_path(workplace, key) + "/attempts", params=params)
    if as_json:
        _show(value, True)
        return
    for attempt in value["attempts"]:
        click.echo(
            f"{attempt['attempt_id']}  {attempt['kind']}  {attempt['status']}"
            f"  {attempt['close_reason'] or attempt['status_reason'] or ''}".rstrip()
        )
    if value["next_cursor"]:
        click.echo(f"Next cursor: {value['next_cursor']}")


@backlog.command("close-attempt")
@workplace_option
@click.argument("key")
@click.argument("attempt_id")
@_mutation
def close_attempt(workplace, request_key, key, attempt_id):
    """Close a stale, unverified or external attempt on an item."""
    digest = _validated(DIGEST_ADAPTER, attempt_id, "attempt ID")
    _submit(workplace, request_key, "close_attempt", key=key, attempt_id=digest)


class _Wakes(click.Command):
    """``--withdraw`` exists only while the CLI's settings switch messages on."""

    def get_params(self, ctx):
        found = super().get_params(ctx)
        return found if _messages_visible() else [p for p in found if p.name != "withdraw"]


@_operator
def _withdraw(workplace, as_json):
    value = _call("POST", _path(workplace) + "/wakes/withdraw")
    if as_json:
        _show(value, True)
    elif value["withdrawn"]:
        click.echo("The waiting message was taken back.")
    else:
        click.echo("No message is waiting to be typed.")


@backlog.command(cls=_Wakes)
@workplace_option
@click.option("--preview", is_flag=True, help="Show what a wake pass would do now; writes nothing.")
@click.option("--withdraw", is_flag=True, help="Take back a message that waits to be typed.")
@click.option("--after", type=click.IntRange(min=0), metavar="CREATED_AT")
@json_option
def wakes(workplace, preview, after, as_json, withdraw=False):
    """Show the wake ledger, or preview the next wake pass."""
    if withdraw:
        if preview or after is not None:
            raise click.ClickException("--preview and --after can't be used with --withdraw")
        _withdraw(workplace, as_json)
        return
    if preview and after is not None:
        raise click.ClickException("--after pages the ledger; it can't be used with --preview")
    if preview:
        value = _call("GET", _path(workplace) + "/wakes/preview")
        if as_json:
            _show(value, True)
            return
        click.echo(
            f"mode {value['mode']}  conductor {value['conductor_gate']}"
            f"  workplace gate {value['workplace_gate'] or 'open'}"
        )
        sending = set(value["would_send"])
        for item in value["items"]:
            mark = "  (would send)" if item["item_id"] in sending else ""
            click.echo(f"{item['key']}  {item['decision']}  wakes {item['wake_count']}{mark}")
        return
    params = {"after": after} if after is not None else {}
    value = _call("GET", _path(workplace) + "/wakes", params=params)
    if as_json:
        _show(value, True)
        return
    for wake in value["wakes"]:
        keys = ", ".join(item["key"] for item in wake["items"])
        click.echo(f"{wake['wake_id'][:12]}  {wake['path']}  {wake['status']}  {keys}")
    if value["next_cursor"] is not None:
        click.echo(f"Next cursor: {value['next_cursor']}")


@backlog.command("needs-you")
@workplace_option
@json_option
def needs_you(workplace, as_json):
    """List what in the workplace is waiting for you, and how to act on it."""
    value = _call("GET", _path(workplace) + "/needs-you")
    if as_json:
        _show(value, True)
        return
    for row in value["items"]:
        mark = "  (simulated)" if row.get("simulated") else ""
        action = row.get(
            "action", "no command: approve its items by key, the group name can't be pasted"
        )
        click.echo(
            f"{row['reason']}  {row.get('key', row['workplace'])}  since {row['waiting_since']}"
            f"  {action}{mark}"
        )
        for name in ("group", "ask", "cancelled_prerequisite"):
            if name in row:
                # Free text, apart from the command: print no control character to the terminal.
                click.echo(f"    {name}: {_printable(row[name])}")


def _printable(text):
    return "".join(char if char.isprintable() else "?" for char in text)


def _release_result(receipt):
    if receipt["status"] == "applied":
        return "hold released"
    if receipt["status"] == "pending":
        return "release queued, awaiting confirmation"
    if receipt.get("reason") == "unknown_hold":
        return "hold already gone"
    return f"release refused ({_printable(receipt.get('reason') or receipt['status'])})"


@backlog.command("answer")
@workplace_option
@_operator
def answer(workplace):
    """Review and release holds that are waiting for you."""
    path = _path(workplace)
    value = _call(
        "GET",
        path + "/needs-you",
        params={"user_holds": "true"},
        missing_route_hint=ANSWER_RESTART_HINT,
    )
    if not isinstance(value, dict) or value.get("user_holds") is not True:
        raise click.ClickException(ANSWER_RESTART_HINT)
    if not value["items"]:
        click.echo("No holds wait for you.")
        return
    submitted = []
    try:
        for hold in value["items"]:
            step = f"{hold['key']}  {_printable(hold['title'])}"
            question = _printable(hold["ask"])
            click.echo(f"{step}\n  {question}")
            if click.confirm("Let this step go on?", default=False):
                receipt = _request(
                    workplace, None, "release", key=hold["key"], hold_id=hold["hold_id"]
                )
                submitted.append((step, question, receipt))
        if any(receipt["status"] == "pending" for _, _, receipt in submitted):
            sleep(ANSWER_RECEIPT_DELAY_SECONDS)
        for _, _, receipt in submitted:
            if receipt["status"] == "pending":
                try:
                    receipt.update(_call("GET", path + "/requests/" + receipt["request_id"]))
                except click.ClickException:
                    # The release was queued. Keep its last confirmed status if the read failed.
                    continue
    finally:
        if submitted:
            click.echo("Hold releases")
            for step, question, receipt in submitted:
                click.echo(f"{step}  {_release_result(receipt)}\n  {question}")
            click.echo("CAO doesn't store your answer; tell the conductor what you decided.")
    if not submitted:
        click.echo("No hold releases requested.")


@backlog.group()
def workplace():
    """Register and inspect workplaces."""


@workplace.command("add")
@click.argument("slug")
@click.option("--root", required=True)
@_operator
def workplace_add(slug, root):
    """Register a trusted directory for a workplace."""
    _show(_call("POST", "/workplaces", json={"slug": slug, "root": root}))


@workplace.command("show")
@click.argument("slug")
@json_option
def workplace_show(slug, as_json):
    """Show a registered workplace."""
    _show(_call("GET", _path(slug)), as_json)
