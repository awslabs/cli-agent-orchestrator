"""Set CAO up to work through a list, and launch its conductor (#1648).

Help and `--dry-run` must create nothing, and importing CAO's constants creates its home. So this
module imports them only once a person has confirmed.
"""

import os
import re
import shlex
import sys
import termios
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

import click

from cli_agent_orchestrator.cli.main import _cli_home
from cli_agent_orchestrator.utils import stop_hook, workplace_plan
from cli_agent_orchestrator.utils.workplace_plan import WAKE, Plan, SettingsRefused

COMMAND = "cao workplace init"
NAME = re.compile(r"[a-z0-9-]{1,64}")  # The server's workplace rule.
WAIT_SECONDS = 180.0
POLL_SECONDS = 1.0
REQUEST_SECONDS = 5.0
FIRST_ITEM = """cao backlog add first:hello --workplace {0} --title "Write hello.txt" \
--check '{{"kind":"artifact_present@1","path":"hello.txt"}}'
     cao backlog approve first:hello --workplace {0}"""


def _interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _require_person(command: str) -> None:
    if "CAO_TERMINAL_ID" in os.environ:
        raise click.ClickException(f"{command} is for you, not for an agent's terminal.")
    if not _interactive():
        raise click.ClickException(f"{command} asks you to confirm. Run it in a terminal.")


def ask(question: str, default: bool = False) -> bool:
    """Ask the person. What was typed before the question doesn't answer it."""
    termios.tcflush(sys.stdin, termios.TCIFLUSH)
    return click.confirm(question, default=default)


def _require_name(name: str) -> None:
    if not NAME.fullmatch(name):
        raise click.ClickException("a workplace name has 1 to 64 of a-z, 0-9 and hyphens")


def plain(text: object) -> str:
    """Text for a terminal: control and invisible characters become `?`."""
    return "".join(char if char.isprintable() else "?" for char in str(text))


def _quoted(text: str) -> str:
    """One shell word. bash and zsh read the `$'...'` form, which holds control characters."""
    if text.isprintable():
        return shlex.quote(text)
    return "$'" + "".join(f"\\x{byte:02x}" for byte in os.fsencode(text)) + "'"


@dataclass(frozen=True)
class Folder:
    path: str
    identity: tuple[int, int]

    @classmethod
    def find(cls, root: str | None) -> "Folder":
        try:
            if root == "":
                raise ValueError("empty path")
            path = Path(root if root is not None else os.getcwd()).resolve(strict=True)
            info = path.stat()
            str(path).encode("utf-8")
            if not path.is_dir():
                raise NotADirectoryError
        except (OSError, RuntimeError, ValueError) as exc:
            raise click.ClickException(
                f"can't use the folder {plain(root or 'here')} ({type(exc).__name__})"
            ) from None
        return cls(str(path), (info.st_dev, info.st_ino))


def _address() -> str:
    host = os.environ.get("CAO_API_HOST", "127.0.0.1")
    port = os.environ.get("CAO_API_PORT", "9889")
    if host not in ("127.0.0.1", "localhost"):
        raise click.ClickException("setup needs this machine's CAO server. Unset CAO_API_HOST.")
    if not re.fullmatch(r"[0-9]{1,5}", port):
        raise click.ClickException("CAO_API_PORT isn't a port number")
    return f"http://{host}:{port}"


def _backlog(method: str, path: str, **kwargs: Any) -> Any:
    from cli_agent_orchestrator.cli.commands.backlog import _call

    return _call(method, path, **kwargs)


@click.group(name="workplace")
def workplace() -> None:
    """Set CAO up to work through a list."""


@workplace.command("init")
@click.argument("name")
@click.option("--root", metavar="DIR", help="The project folder (default: the current folder).")
@click.option("--dry-run", is_flag=True, help="Show the plan and change nothing.")
def init(name: str, root: str | None, dry_run: bool) -> None:
    """Set up workplace NAME for a project folder.

    Shows which settings change and asks before it writes them. Then it waits up to 3 minutes for
    you to start or restart cao-server, and registers the folder.
    """
    if not dry_run:
        _require_person(COMMAND)
    _require_name(name)
    folder = Folder.find(root)
    _address()
    settings_file = _cli_home() / "settings.json"
    try:
        settings = workplace_plan.read_settings(settings_file)
        plan = workplace_plan.build_plan(settings, os.environ.get("CAO_EVENTS_ENABLED", ""))
    except SettingsRefused as exc:
        raise click.ClickException(f"{exc}. Fix {plain(settings_file)} first.") from None

    offer = plan.wake == "dry_run" and stop_hook.find_stop_hook() is not None
    _show_plan(name, folder, settings_file, plan, offer)
    if dry_run:
        click.echo("Dry run: nothing was changed.")
        return
    if not ask("Apply these settings?" if plan.changes else "Register this folder?"):
        click.echo("Nothing was changed.")
        return
    if offer and ask("Also let CAO hand ready work to the conductor by itself?"):
        plan.changes[WAKE] = plan.wake = "on"

    from cli_agent_orchestrator.services.config_service import apply_plan

    try:
        apply_plan(plan.before, plan.changes)
    except (OSError, ValueError) as exc:
        raise click.ClickException(f"nothing was changed: {plain(exc)}. Run {COMMAND} again.")
    expected = workplace_plan.with_changes(settings, plan.changes)
    try:
        _wait_for_server(plan)
        now = workplace_plan.read_settings(settings_file)
        if workplace_plan.values(now) != workplace_plan.values(expected):
            raise click.ClickException("the settings changed while setup was waiting")
        if Folder.find(folder.path) != folder:
            raise click.ClickException("the folder was replaced while setup was waiting")
        body = {"slug": name, "root": folder.path}
        code, _ = _backlog("POST", "/workplaces", conflict_body=True, json=body)
    except (click.ClickException, SettingsRefused, KeyboardInterrupt) as exc:
        reason = getattr(exc, "message", None) or str(exc) or "Stopped"
        raise click.ClickException(
            f"{reason}.\nYour settings are saved, but the folder may not be registered. "
            f"To finish, run:\n  {COMMAND} {name} --root {_quoted(folder.path)}"
        ) from None
    if code == 409:
        raise click.ClickException(
            f"your settings are saved, but workplace {name} already belongs to another folder. "
            "Run setup again with another name."
        )
    _show_next_steps(name, folder, plan.wake)


def _show_plan(name: str, folder: Folder, settings_file: Path, plan: Plan, offer: bool) -> None:
    source = " (from CAO_HOME_DIR)" if os.environ.get("CAO_HOME_DIR", "").strip() else ""
    click.echo(f"Settings file: {plain(settings_file)}{source}")
    named = [key for key in ("CAO_API_HOST", "CAO_API_PORT") if key in os.environ]
    click.echo(f"CAO server:    {_address()}" + (f" (from {', '.join(named)})" if named else ""))
    click.echo("\nThese settings count for everything in this CAO home:")
    planned = workplace_plan.values(workplace_plan.with_changes({}, plan.changes))
    for key, before in plan.before.items():
        after = f"-> {planned[key]}" if planned[key] else "(stays)"
        click.echo(f"  {key}: {plain(before or 'not set')} {after}")
    for note in plan.notes:
        click.echo(f"  Note: {note}")
    click.echo(f"\nWorkplace {name} is then registered for this folder and all that is in it:")
    click.echo(f"  {plain(folder.path)}")
    if Path.home().resolve().is_relative_to(folder.path):
        click.echo("  WARNING: it holds your home folder. CAO's checks may read any file there.")
    click.echo(
        "\nLater you start its conductor with cao launch, which asks you again.\n"
        "\nReal wakes: when the conductor ends a turn, CAO hands it ready work by itself."
    )
    if plan.wake == "on":
        click.echo("  They are on already.")
    elif offer:
        click.echo(
            f'  A second question. Yes sets {WAKE} to "on" for this whole CAO home.\n'
            "  This works only with a Claude Code conductor."
        )
    elif plan.wake == "dry_run":
        click.echo("  Not available: this CAO install has no cao-stop-hook program.")
    else:
        click.echo("  Not available until backlog.wake is fixed.")
    click.echo()


def _wait_for_server(plan: Plan) -> None:
    address, start = _address(), "cao-server"
    for key in ("CAO_API_PORT", "CAO_API_HOST", "CAO_HOME_DIR"):
        if os.environ.get(key, "").strip():
            value = os.environ[key] if key != "CAO_HOME_DIR" else str(_cli_home().resolve())
            start = f"{key}={_quoted(value)} {start}"
    say = {
        "missing": f"Waiting for the CAO server at {address}. In a second terminal, run:\n  {start}",
        "stale": f"The CAO server at {address} runs without these settings. Restart it.",
    }
    said = ""
    deadline = time.monotonic() + WAIT_SECONDS
    while (left := deadline - time.monotonic()) > 0:
        state = _server_state(plan, min(REQUEST_SECONDS, left / 2))
        if state == "ready":
            return
        if state != said:
            click.echo(f"{say[state]}\nSetup goes on by itself. Your settings are saved.")
            said = state
        time.sleep(max(min(POLL_SECONDS, deadline - time.monotonic()), 0))
    raise click.ClickException("the CAO server wasn't ready within 3 minutes")


def _server_state(plan: Plan, seconds: float) -> str:
    from cli_agent_orchestrator.constants import API_BASE_URL
    from cli_agent_orchestrator.utils import api_http

    try:
        reply = api_http.get(
            f"{API_BASE_URL}/backlog/status", timeout=(seconds, seconds), allow_redirects=False
        )
    except api_http.AuthNotConfiguredError as exc:
        raise click.ClickException(str(exc).rstrip(".")) from None
    except api_http.exceptions.RequestException:
        return "missing"
    if reply.status_code in (401, 403):
        raise click.ClickException(f"the CAO server refused access (HTTP {reply.status_code})")
    try:
        status = reply.json() if reply.status_code == 200 else {}
    except ValueError:
        status = {}
    if not isinstance(status, dict):
        return "stale"
    if status.get("attempts") == "read_only":
        raise click.ClickException(
            "this CAO server uses an identity provider, and there a conductor can't start work"
        )
    wanted = dict.fromkeys(("mode", "attempts", "agents"), "effective")
    if WAKE in plan.changes:  # Trouble with an older wake value doesn't hold up setup.
        wanted["wake"] = plan.changes[WAKE]
    return "ready" if wanted.items() <= status.items() else "stale"


def _installed_providers() -> list[str]:
    """The providers whose program the server finds. It only looks; it starts none."""
    from cli_agent_orchestrator.constants import API_BASE_URL
    from cli_agent_orchestrator.utils import api_http

    try:
        rows = api_http.get(f"{API_BASE_URL}/agents/providers", timeout=REQUEST_SECONDS).json()
        return [row["name"] for row in rows if row["installed"]]
    except (api_http.exceptions.RequestException, KeyError, TypeError, ValueError):
        return []


def _show_next_steps(name: str, folder: Folder, wake: str) -> None:
    launch = "cao launch --agents code_supervisor --working-directory "
    launch += f"{_quoted(folder.path)} --workplace {name}"
    found = ["claude_code"] if wake == "on" else _installed_providers()
    if len(found) == 1:
        launch += f" --provider {found[0]}\n   {found[0]} must be installed and signed in."
    else:
        launch += "\n   `--provider NAME` picks the program that runs it. Found here: "
        launch += f"{', '.join(found) or 'none'}. Without it: the profile's, or kiro_cli."
    click.echo(
        f"\nWorkplace {name} is ready.\n"
        "\n1. Put a first item on the list and approve it. This one is done when the folder has a "
        f"file hello.txt:\n     {FIRST_ITEM.format(name)}\n"
        "\n2. Copy this. You say it to the conductor once it runs:\n"
        f"     For workplace {name}, use `backlog_list` to find the next approved item, start it "
        "with `backlog_start`, and tell me what needs my approval.\n"
        f"\n3. Start the conductor:\n     {launch}\n"
        f"\nTo see how it is going:\n     cao backlog status --workplace {name}\n"
        "\nTo turn it off, run this and restart the CAO server. Your list stays saved:\n"
        "     cao config set backlog.enabled false"
    )


# ------------------------------------------------------------------ cao launch --workplace


def open_workplace(name: str) -> tuple[str, str]:
    """The workplace's folder, and the bound conductor if only its session can't be found."""
    _require_person("cao launch --workplace")
    _require_name(name)
    try:
        root = _backlog("GET", f"/workplaces/{name}")["root"]
    except click.ClickException as exc:
        raise click.ClickException(
            f"can't open workplace {name}: {exc.message}. If cao-server isn't running, start it. "
            f"To set the workplace up, run: {COMMAND} {name}"
        ) from None
    if os.path.realpath(root) != root:
        raise click.ClickException(f"the folder of workplace {name} is a link now: {plain(root)}")
    return str(root), refuse_live_conductor(name)


def refuse_live_conductor(name: str, told: str | None = None) -> str:
    """Stop for a live conductor, but return a lost one if the person knows or will be `told`."""
    other, session, lost = _live_conductor(name)
    if lost and told in (None, other):
        return other
    if other:
        shutdown = f"To replace it, first run: cao shutdown --session {_quoted(session)}\n"
        raise click.ClickException(
            f"nothing was started: workplace {name} already has a live conductor, {other}.\n"
            f"{shutdown if session else ''}If it is gone already, first run: "
            f"cao conductor backlog clear --workplace {name}"
        )
    return ""


def _attempts_inactive(name: str) -> str:
    """Why the server has no conductor route, or "" if its status doesn't clearly say so."""
    try:
        status = _backlog("GET", "/status")
    except (click.ClickException, ValueError):
        return ""
    if not isinstance(status, dict) or status.get("mode") != "effective":
        return ""
    if status.get("attempts", "off") == "off":
        return (
            f"backlog attempts are off on this CAO server, so workplace {name} can't have a "
            f"conductor. To turn them on, run this in the workplace's folder: {COMMAND} {name}"
        )
    if status["attempts"] == "invalid_settings":
        return (
            f"backlog attempts are not active on this CAO server, so workplace {name} can't have "
            "a conductor. One of these settings has an invalid value: "
            "backlog.attempts.external_ttl_seconds, backlog.attempts.reservation_seconds or "
            "backlog.max_heavy. Correct it in settings.json and restart cao-server"
        )
    return ""


def _live_conductor(name: str, own: str | None = None) -> tuple[str, str, bool]:
    """The live conductor in words, its session, and whether only the session can't be found."""
    from cli_agent_orchestrator.constants import API_BASE_URL
    from cli_agent_orchestrator.utils import api_http

    try:
        value = _backlog("GET", f"/workplaces/{name}/conductor")
    except click.ClickException as exc:
        inactive = getattr(exc, "status_code", None) == 404 and _attempts_inactive(name)
        if not inactive:
            raise
        raise click.ClickException(inactive) from None
    binding = value.get("binding") or {}
    terminal, session = binding.get("terminal_id"), binding.get("session_name") or ""
    if value.get("conductor") != "live" or terminal == own:
        return "", "", False

    def missing(path: str) -> bool:
        reply = api_http.get(f"{API_BASE_URL}/{path}", timeout=REQUEST_SECONDS)
        return bool(reply.status_code == 404)

    # The stored state can lag, and a restart of the machine leaves the terminal's record behind.
    # A session also reads as missing when the server can't ask tmux, so that alone proves nothing.
    if missing(f"terminals/{terminal}"):
        return "", "", False
    lost = session != "" and missing(f"sessions/{session}")
    return f"terminal {plain(terminal)}, session {plain(session or 'unknown')}", session, lost


def waking(provider: str, name: str, remote: bool = False) -> tuple[bool, str]:
    """Whether this launch gets the Stop hook, and what to tell the person about waking.

    ``remote``: the server runs its terminals on cao-runners (#745). The hook
    runs beside the agent and claims work only over loopback, so it can't
    reach that server, which refuses it. A typed wake message still arrives.
    """
    wake = _backlog("GET", "/status", params={"workplace": name}).get("wake")
    # The status of one workplace has the details, unless wakes are off or unavailable.
    detail = wake if isinstance(wake, dict) else {"mode": wake}
    messages = detail.get("message_path", "off") != "off"
    told = "CAO types a message to this agent when it is idle and work is ready."
    if provider != "claude_code":
        reason = f"{provider} can't be woken by CAO yet."
    elif remote:
        reason = "This cao-server runs its agents on cao-runners, where CAO's Stop hook can't claim work."
    elif detail["mode"] != "on":
        reason = "Real wakes are not on."
    elif stop_hook.find_stop_hook() is None:
        reason = "This CAO install has no cao-stop-hook program."
    elif stop_hook.blocked_by_policy():
        reason = "Your managed Claude Code settings block this hook."
    else:
        hook = "CAO passes its Stop hook to this agent only, to hand it ready work."
        return True, f"{hook} {told}" if messages else hook
    if messages:
        # A Claude Code conductor still loses the hook, so the reason stays.
        return False, f"{reason} {told}" if provider == "claude_code" else told
    return False, f"{reason} Ask the agent to check `backlog_list`."


def no_answer(name: str) -> str:
    return (
        "\nIf the agent started anyway, pick it from this list to bind it:\n"
        f"  cao conductor backlog set --workplace {name}"
    )


def bind_conductor(name: str, terminal: dict, hook: bool, told: str) -> str:
    """Bind the new agent. Returns what a later error must add while the bind isn't applied."""
    from cli_agent_orchestrator.utils import api_http

    own, how = terminal["id"], "To bind it in place of any other, run:"
    try:
        other, _, lost = _live_conductor(name, own)
        if other and not (lost and other == told):
            how = "Inspect that one first. This command replaces it:"
            raise click.ClickException(f"another live conductor was bound meanwhile: {other}")
        code, value = _backlog(
            "PUT",
            f"/workplaces/{name}/conductor",
            conflict_body=True,
            json={"terminal_id": own},
            headers={"Idempotency-Key": uuid4().hex},
        )
        if code == 409:
            raise click.ClickException(plain(value.get("detail") or "backlog conflict"))
    except (click.ClickException, api_http.exceptions.RequestException, KeyboardInterrupt) as exc:
        reason = getattr(exc, "message", None) or type(exc).__name__
        raise click.ClickException(
            f"the agent is running in terminal {own} (session {terminal['session_name']}), but "
            f"may not be the conductor of {name}: {reason}.\n{how}\n"
            f"  cao conductor backlog set {own} --workplace {name}"
        ) from None
    state = plain(value.get("status"))
    check = f"To check: cao conductor backlog --workplace {name}"
    click.echo(f"Terminal {own} becomes the conductor of {name} (now: {state}). {check}")
    if hook:
        click.echo(
            f"To see whether the hook runs: cao backlog status --workplace {name} (wake.hook)"
        )
    if state == "applied":
        return ""
    return f"\nThe agent was started in terminal {own}. Its binding was {state}. {check}"
