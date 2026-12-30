"""cao-server's side of the local telemetry (#2197): agents that CAO launches, and the receiver.

The receiver is a process of its own, so a restart of cao-server loses no records. The two talk
through files: CAO writes ``launches/<terminal>.json``, the receiver ``launches/<terminal>.seen.json``.
Nothing here may stop or delay a launch: a problem turns into a coverage reason. With telemetry off,
a launch, a status and a teardown read no launch record.
"""

import hashlib
import importlib.util
import json
import logging
import os
import plistlib
import re
import secrets
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Container, Iterator, Mapping, Optional

import psutil

from cli_agent_orchestrator.telemetry import coverage, intake
from cli_agent_orchestrator.utils.stop_hook import MANAGED_SETTINGS

logger = logging.getLogger(__name__)

LOOK_AFTER_SECONDS = 60.0
# A launch is on file a moment before its terminal is in the database.
NEW_LAUNCH_SECONDS = 120
MAX_SETTINGS_BYTES = 4 << 20
MAX_LOG_BYTES = 256 << 10
# A name that decides whether, where or how Claude Code exports telemetry.
_ROUTE_NAME = re.compile(
    r"(OTEL_|CLAUDE_CODE_OTEL_|(CLAUDE_CODE_)?(ENABLE|ENHANCED)_\w*TELEMETRY|\w*BETA_TRACING)\w*"
)
_ROUTE_KEYS = ("otelHeadersHelper", "policyHelper")
_child: Optional["subprocess.Popen[bytes]"] = None
_problem: Optional[str] = None  # Why the receiver can't be started, said once.


# ------------------------------------------------------------------ the receiver, in the background


def start_receiver() -> Optional[str]:
    """Start the receiver detached unless one runs. Returns why it can't, or None. Never waits.

    Two starts at once are fine: the lock lets one process live and the other one exits.
    """
    global _child
    if intake.receiver_port() or (_child is not None and _child.poll() is None):
        return None
    try:
        found = importlib.util.find_spec("opentelemetry.proto.collector.logs.v1")
    except ImportError:
        found = None
    if found is None:
        return intake.NO_EXTRA
    intake.prepare()
    log = intake.TELEMETRY_DIR / "receiver.log"
    names = ("HOME", "PATH", "PYTHONPATH", "LANG", "LC_ALL", "TZ")
    environment = {name: os.environ[name] for name in names if name in os.environ}
    environment["CAO_HOME_DIR"] = str(intake.TELEMETRY_DIR.parent)
    fd = intake.open_private(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND)
    try:
        if os.fstat(fd).st_size > MAX_LOG_BYTES:
            os.ftruncate(fd, 0)
        _child = subprocess.Popen(
            [sys.executable, "-m", "cli_agent_orchestrator.telemetry.receiver"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=fd,
            cwd=intake.TELEMETRY_DIR,
            env=environment,
            start_new_session=True,
        )
    finally:
        os.close(fd)
    return None


def look_after(live_terminals: Callable[[], Container[str]]) -> None:
    """One round, at the start of cao-server and then about every minute.

    While telemetry is on, a receiver runs. Launches whose terminal is gone end, also when telemetry
    was turned off in between. Afterwards the folder of the launches goes, and nothing is read.
    """
    global _problem
    on = intake.enabled()
    if not on and not intake.launches_dir().is_dir():
        return
    try:
        problem = start_receiver() if on else None
    except (OSError, ValueError) as exc:
        problem = str(exc) if isinstance(exc, intake.NotPrivate) else type(exc).__name__
    if problem and problem != _problem:
        logger.warning("Telemetry is on, but nothing is recorded: %s", problem)
    _problem = problem
    old = time.time() - NEW_LAUNCH_SECONDS
    known = [name for name, launch in intake.launches() if launch.get("started", old) < old]
    live = live_terminals() if known else ()
    for terminal_id in known:
        if terminal_id not in live:
            _end(terminal_id)
    if not on and intake.receiver_port() is None:
        intake.clean_up()
        try:
            intake.launches_dir().rmdir()
        except OSError:
            pass  # A key still works.


# ------------------------------------------------------------------ one launch


def _register(terminal_id: str, provider: str, **facts: Any) -> None:
    intake.prepare()
    launch = {"provider": provider, "started": time.time(), **facts}
    intake.write_json(intake.launches_dir() / f"{terminal_id}.json", launch)


def note_unsupported(terminal_id: str, provider: str, agent_profile: Optional[str]) -> None:
    """Record that CAO can't take this CLI's own telemetry yet."""
    try:
        if intake.enabled():
            reason = f"CAO does not take telemetry from {provider} yet"
            facts = {"agent_profile": agent_profile, "state": "unsupported", "reason": reason}
            _register(terminal_id, provider, **facts)
    except Exception as exc:
        logger.warning("Telemetry: no record for terminal %s (%s)", terminal_id, type(exc).__name__)


def _settings_files(cwd: str) -> Iterator[tuple[str, Path]]:
    for path in MANAGED_SETTINGS:
        yield "the managed policy", path
        for part in sorted(path.with_suffix(".d").glob("[!.]*.json")):
            yield "the managed policy", part
    for folder in (Path("/Library/Managed Preferences"), Path("/Library/Preferences")):
        yield "the managed policy", folder / "com.anthropic.claudecode.plist"
    user = Path.home() / ".claude"
    yield "the managed policy", user / "remote-settings.json"
    yield "the user settings", user / "settings.json"
    for folder in (Path(cwd), *Path(cwd).parents):
        if folder != Path.home():
            yield "the project settings", folder / ".claude" / "settings.json"
        yield "the local settings", folder / ".claude" / "settings.local.json"


def pane_environment(terminal_id: str) -> dict[str, str]:
    """The environment with which the terminal's shell was started, in every backend."""
    for pid in reversed(psutil.pids()):  # The shell is one of the newest.
        try:
            environment = psutil.Process(pid).environ()
        except (psutil.Error, OSError):
            continue
        if environment.get("CAO_TERMINAL_ID") == terminal_id:
            return environment
    return {}


def existing_route(cwd: Optional[str], *environments: Mapping[str, str]) -> Optional[str]:
    """Why CAO must leave Claude Code's telemetry as it is, or None.

    Any telemetry name in a settings file counts, whatever its value: CAO replaces the whole log
    route or nothing. A file that can't be read counts too, because its content is unknown. A name
    that is only in the environment doesn't count: the launch line removes the switch, and without
    the switch Claude Code exports nothing.
    """
    if not cwd:
        return "the working directory is unknown"
    added: dict[str, str] = {}
    for label, path in _settings_files(cwd):
        try:
            info = path.stat()
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_SETTINGS_BYTES:
                raise ValueError("not a settings file")
            raw = path.read_bytes()
            data = plistlib.loads(raw) if path.suffix == ".plist" else json.loads(raw)
            variables = data.get("env", {})
            names = [name for name in variables.keys() if _ROUTE_NAME.fullmatch(name)]
        except (FileNotFoundError, NotADirectoryError):
            continue
        except Exception:
            return f"{label} can't be read"
        names += [name for name in _ROUTE_KEYS if name in data]
        if names:
            return f"{label} set {sorted(names)[0][:64]}"
        added.update({k: v for k, v in variables.items() if isinstance(v, str)})
    for environment in environments:
        if found := intake.proxies_in_the_way({**environment, **added}):
            return f"a proxy is set ({', '.join(found)}) and NO_PROXY does not name {intake.HOST}"
    return None


def prepare_claude(
    terminal_id: str,
    agent_profile: Optional[str],
    cwd: Optional[str],
    contained: bool = False,
    base_settings: Optional[str] = None,
) -> Optional[str]:
    """The private ``--settings`` file for this launch, or None: launch as without telemetry.

    Only called while telemetry is on. ``base_settings`` is the JSON that CAO passes anyway (the
    Stop hook); the file keeps it.
    """

    def register(**more: Any) -> None:
        _register(terminal_id, "claude_code", agent_profile=agent_profile, **more)

    try:
        if contained:
            register(state="unsupported", reason="the agent runs in a container")
            return None
        reason = existing_route(cwd, os.environ, pane_environment(terminal_id))
        if reason:
            register(state="kept_elsewhere", reason=reason)
            return None
        port = intake.receiver_port()
        if port is None:
            reason = _problem or "the receiver was not running at the launch"
            register(state="intake_unavailable", reason=reason)
            return None
        settings = json.loads(base_settings) if base_settings else {}
        key = secrets.token_urlsafe(32)
        register(key_sha256=hashlib.sha256(key.encode()).hexdigest(), until=None)
        path = intake.launches_dir() / f"{terminal_id}.settings.json"
        intake.write_json(path, {**settings, "env": intake.route(port, terminal_id, key)})
        return str(path)
    except Exception as exc:
        name = type(exc).__name__  # Not the message: it may hold a path.
        logger.warning("Telemetry is not set up for terminal %s (%s)", terminal_id, name)
        try:
            register(state="intake_unavailable", reason=f"the setup failed ({name})")
        except Exception:
            logger.debug("Telemetry: no launch record for terminal %s", terminal_id)
        return None


def end_launch(terminal_id: str) -> None:
    """End the launch key's life when the terminal ends. ``look_after`` does it if telemetry is off."""
    try:
        if intake.enabled():
            _end(terminal_id)
    except Exception as exc:
        logger.warning("Telemetry: terminal %s not ended (%s)", terminal_id, type(exc).__name__)


def _end(terminal_id: str) -> None:
    """Remove the file that holds the key at once, and let the key work for the last batch."""
    (intake.launches_dir() / f"{terminal_id}.settings.json").unlink(missing_ok=True)
    path = intake.launches_dir() / f"{terminal_id}.json"
    try:
        launch = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    if launch.get("until") is None:
        intake.write_json(path, {**launch, "until": time.time() + coverage.DRAIN_SECONDS})


def coverage_of(terminal_id: str) -> Optional[dict[str, Any]]:
    """The coverage of one terminal, or None when telemetry is off now or was off at its launch."""
    try:
        if not intake.enabled():
            return None
        launch = intake.read_json(intake.launches_dir() / f"{terminal_id}.json")
        if launch is None:
            return None
        seen = intake.read_json(intake.launches_dir() / f"{terminal_id}.seen.json") or {}
        return coverage.judge(launch, seen, intake.receiver_port() is not None)
    except Exception as exc:
        logger.debug("Telemetry coverage of %s unreadable (%s)", terminal_id, type(exc).__name__)
        return None
