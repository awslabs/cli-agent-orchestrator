"""cao-server's side of the local telemetry (#2197): agents that CAO launches, and the receiver.

The receiver is a process of its own, so a restart of cao-server loses no records. The two talk
through files: CAO writes ``launches/<terminal>.json``, the receiver ``launches/<terminal>.seen.json``.
Nothing here may stop a launch, or delay it by more than ``PREPARE_SECONDS``: a problem turns into a
coverage reason. A reason is always one of the fixed texts here, because it is stored and shown.
"""

import asyncio
import hashlib
import importlib.util
import json
import logging
import os
import plistlib
import re
import secrets
import shlex
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Container, Iterator, Optional
from weakref import WeakValueDictionary

from cli_agent_orchestrator.backends.registry import get_backend
from cli_agent_orchestrator.telemetry import coverage, intake
from cli_agent_orchestrator.utils.stop_hook import MANAGED_SETTINGS

logger = logging.getLogger(__name__)

LOOK_AFTER_SECONDS = 60.0
PREPARE_SECONDS = 2.0
MAX_SETTINGS_BYTES = 4 << 20
MAX_LOG_BYTES = 256 << 10
_WORD = re.compile(r"\w+")
_ROUTE_KEYS = ("otelHeadersHelper", "policyHelper")
_PROXY_NAME = re.compile(r"(https?|all|no)_proxy", re.IGNORECASE)
SHELLS = ("bash", "zsh", "sh", "dash")
OTHER_SHELL = "the agent's shell is not bash, zsh or sh, or CAO can't tell which one it is"
OTHER_ROUTE = "the agent's shell uses a proxy or another home, or CAO can't check it"
TOO_SLOW = "the setup took too long"
ENDED = "the receiver that cao-server started ended with an error, see telemetry/receiver.log"
# Status 7 if HOME is the argument, no proxy is in the way (see ``intake.proxies_in_the_way``) and
# Claude Code's names are unset. Not 0: an ``awk`` that isn't one must not give the key.
# ENVIRON and not ``env``: a value can hold a line break. No exclamation mark: bash would expand it.
# Where this differs from the Python rule it is stricter: a proxy's name in any case, ASCII spaces.
_CHECK = (
    "BEGIN{for(k in ENVIRON){v=ENVIRON[k];"
    r'if(k~/^(no_proxy|NO_PROXY)$/){gsub(/[\t\n\r\f\v]/," ",v);'
    r"if(v~/(^|[, ])127\.0\.0\.1([, ]|$)|^ *\* *$/)n=1;else m=1}k=tolower(k);"
    "if(k~/^claude_(config_dir|code_enable_telemetry)$/)u=1;"
    "if(k~/^(https?|all)_proxy$/&&length(v))p=1}"
    'exit(u+p*(m+1-n)==0&&ENVIRON["HOME"]""==ARGV[1]""?7:1)}'
)
_child: Optional["subprocess.Popen[bytes]"] = None
_problem: Optional[str] = None  # Why the receiver can't be started, said once.
# How the latest attempt for each terminal writes. An older one that comes back late must not write.
_latest: WeakValueDictionary[str, Callable[..., None]] = WeakValueDictionary()
_writing = threading.Lock()
# Terminals with a record from this process. Another version of the receiver can delete the record.
_noted: set[str] = set()


# ------------------------------------------------------------------ the receiver, in the background


def start_receiver() -> Optional[str]:
    """Start the receiver detached unless one runs. Returns why it can't, or None. Never waits.

    If the last one from here ended with an error, it starts a new one and returns that.
    Two starts at once are fine: the lock lets one process live and the other one exits.
    """
    global _child
    problem = intake.not_ready()
    if problem != intake.NOT_RUNNING:
        return problem
    ended = _child.poll() if _child is not None else 0
    if ended is None:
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
    return ENDED if ended else None


def look_after(live_terminals: Callable[[], Container[str]]) -> None:
    """One round, at the start of cao-server and then about every minute.

    While telemetry is on, a receiver runs. Launches whose terminal is gone end, also when telemetry
    was turned off in between. Afterwards the folder of the launches goes, and nothing is read.
    """
    global _problem
    on = intake.enabled()
    if not on and not intake.launches_dir().is_dir():
        return
    detail = ""
    try:
        problem = start_receiver() if on else None
    except (OSError, ValueError) as exc:
        problem = "the receiver can't be started, see the log of cao-server"
        detail = f" ({exc if isinstance(exc, intake.NotPrivate) else type(exc).__name__})"
    if problem and problem != _problem:
        logger.warning("Telemetry is on, but nothing is recorded: %s%s", problem, detail)
    _problem = problem
    known = [name for name, launch in intake.launches() if launch.get("until") is None]
    noted = list(_noted)
    live = live_terminals() if known or noted else ()
    _noted.difference_update(name for name in noted if name not in live)
    for terminal_id in known:
        # A row can go although the pane could not be closed, so only the backend's proof counts.
        if terminal_id not in live and (
            get_backend().cleanup_terminal_exact(terminal_id, close=False).reclaimed
        ):
            _end(terminal_id)
    if not on and intake.not_ready() == intake.NOT_RUNNING:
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
    _noted.add(terminal_id)


def note_unsupported(terminal_id: str, provider: str, agent_profile: Optional[str]) -> None:
    """Record that CAO can't take this CLI's own telemetry yet. Runs in a thread; nobody waits."""
    try:
        if intake.enabled():
            reason = f"CAO does not take telemetry from {provider} yet"
            facts = {"agent_profile": agent_profile, "state": "unsupported", "reason": reason}
            _register(terminal_id, provider, **facts)
    except Exception as exc:
        logger.warning("Telemetry: no record for terminal %s (%s)", terminal_id, type(exc).__name__)


async def _in_time(
    terminal_id: str, work: Callable[[], Optional[str]], undo: Callable[[], None]
) -> Optional[str]:
    """``work()`` in a thread, or None after ``PREPARE_SECONDS`` or an error. Never raises.

    A thread can't be stopped. When the late one is done, ``undo`` runs, so exactly one side wins.
    """
    won: dict[str, bool] = {}

    def run() -> Optional[str]:
        try:
            result = work()
            if won.setdefault("in time", True):
                return result
            undo()
        except Exception as exc:  # Not the message: it may hold a path.
            logger.warning("Telemetry not set up for %s (%s)", terminal_id, type(exc).__name__)
        return None

    task = asyncio.ensure_future(asyncio.to_thread(run))
    await asyncio.wait({task}, timeout=PREPARE_SECONDS)
    if not task.done() and not won.setdefault("in time", False):
        return None
    return await task


def _settings_files(cwd: str) -> Iterator[tuple[str, Path]]:
    for path in MANAGED_SETTINGS:
        yield "the managed policy", path
        folder = path.with_suffix(".d")
        try:
            names = sorted(os.listdir(folder))
        except (FileNotFoundError, NotADirectoryError):
            continue
        for name in names:
            if name.endswith(".json") and not name.startswith("."):
                yield "the managed policy", folder / name
    for folder in (Path("/Library/Managed Preferences"), Path("/Library/Preferences")):
        yield "the managed policy", folder / "com.anthropic.claudecode.plist"
    user = Path.home() / ".claude"
    yield "the managed policy", user / "remote-settings.json"
    yield "the user settings", user / "settings.json"
    for folder in (Path(cwd), *Path(cwd).parents):
        if folder != Path.home():
            yield "the project settings", folder / ".claude" / "settings.json"
        yield "the local settings", folder / ".claude" / "settings.local.json"


def _names_route(name: str) -> bool:
    """Whether the name decides if, where or how Claude Code exports telemetry.

    A project's settings can hold any name, so this takes linear time.
    """
    if not _WORD.fullmatch(name):
        return False
    if name.startswith(("OTEL_", "CLAUDE_CODE_OTEL_")) or "BETA_TRACING" in name:
        return True
    switch, _, rest = name.removeprefix("CLAUDE_CODE_").partition("_")
    return switch in ("ENABLE", "ENHANCED") and "TELEMETRY" in rest


def existing_route(cwd: Optional[str]) -> Optional[str]:
    """Why CAO must leave Claude Code's telemetry as it is, or None.

    Any telemetry name in a settings file counts, whatever its value. A proxy counts too, and a file
    that can't be read. For what is only in the environment see ``check_line``.
    """
    if not cwd:
        return "the working directory is unknown"
    try:
        files = list(_settings_files(cwd))
    except OSError:
        return "the managed policy can't be read"
    for label, path in files:
        try:
            info = path.stat()
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_SETTINGS_BYTES:
                raise ValueError("not a settings file")
            raw = path.read_bytes()
            data = plistlib.loads(raw) if path.suffix == ".plist" else json.loads(raw)
            names = data.get("env", {}).keys()
            route = any(_names_route(name) for name in names)
            proxy = any(_PROXY_NAME.fullmatch(name) for name in names)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except Exception:
            return f"{label} can't be read"
        if route or any(name in data for name in _ROUTE_KEYS):
            return f"{label} set up telemetry"
        if proxy:
            return f"{label} set a proxy"
    return None


def _file(terminal_id: str, end: str) -> Path:
    return intake.launches_dir() / f"{terminal_id}.{end}.json"


async def prepare_claude(
    terminal_id: str,
    agent_profile: Optional[str],
    find_shell: Callable[[], Optional[str]],
    find_cwd: Callable[[], Optional[str]],
    contained: bool = False,
    base_settings: Optional[str] = None,
) -> Optional[str]:
    """The private ``--settings`` file for this launch, or None: launch as without telemetry.

    ``base_settings`` is the JSON that CAO passes anyway (the Stop hook). The file has only that
    until ``check_line`` moves the one with the key over it.
    """

    def write(files: dict[str, Any], **facts: Any) -> None:
        with _writing:
            if _latest.get(terminal_id) is write:
                intake.prepare()
                _remove_key(terminal_id)
                for end, content in files.items():
                    intake.write_json(_file(terminal_id, end), content)
                _register(terminal_id, "claude_code", agent_profile=agent_profile, **facts)

    began = False  # With telemetry off a late thread has nothing to undo, and writes nothing.

    def work() -> Optional[str]:
        nonlocal began
        if not intake.enabled():
            return None
        began = True
        try:
            return prepare()
        except Exception:
            undo("the setup failed, see the log of cao-server")
            raise

    def prepare() -> Optional[str]:
        port = intake.receiver_port()
        if contained:
            state, reason = "unsupported", "the agent runs in a container"
        elif port is None:
            state, reason = "intake_unavailable", intake.OTHER_VERSION
            if intake.not_ready() != intake.OTHER_VERSION:
                reason = _problem or "the receiver was not running at the launch"
        elif (find_shell() or "").lstrip("-") not in SHELLS:
            state, reason = "unsupported", OTHER_SHELL
        elif route := existing_route(find_cwd()):
            state, reason = "kept_elsewhere", route
        else:
            settings = json.loads(base_settings) if base_settings else {}
            key = secrets.token_urlsafe(32)
            with_key = {**settings, "env": intake.route(port, terminal_id, key)}
            digest = hashlib.sha256(key.encode()).hexdigest()
            write({"settings": settings, "key": with_key}, key_sha256=digest, until=None)
            return str(_file(terminal_id, "settings"))
        write({}, state=state, reason=reason)
        return None

    def undo(reason: str = TOO_SLOW) -> None:
        if began:
            write({}, state="intake_unavailable", reason=reason)

    _latest[terminal_id] = write
    return await _in_time(terminal_id, work, undo)


def check_line(terminal_id: str) -> str:
    """The step of the launch line that lets this agent have its key, in the agent's own shell.

    Only there it is known what the shell's start-up files set. If anything is in the way, also a
    missing command, nothing happens: Claude Code starts with the file without a key. For
    ``set -x`` and ``set -e`` the step shows no value and never fails.
    """
    key, path = (shlex.quote(str(_file(terminal_id, end))) for end in ("key", "settings"))
    home = shlex.quote(str(Path.home()))
    # No ">" here: at the start of a wrapped line it looks like the prompt of Claude Code.
    move = f"case $? in 7) command mv -f {key} {path};; esac"
    return f"command awk '{_CHECK}' {home} || {move} || :; "


async def settle(terminal_id: str, agent_profile: Optional[str]) -> None:
    """Once Claude Code is up: if its shell did not take the key, remove it and say so."""

    def work() -> None:
        try:
            _file(terminal_id, "key").unlink()
        except FileNotFoundError:
            return
        facts = {"state": "kept_elsewhere", "reason": OTHER_ROUTE}
        _register(terminal_id, "claude_code", agent_profile=agent_profile, **facts)

    await _in_time(terminal_id, work, lambda: None)


def _remove_key(terminal_id: str) -> None:
    for end in ("key", "settings"):
        _file(terminal_id, end).unlink(missing_ok=True)


def _end(terminal_id: str) -> None:
    """Remove the file that holds the key at once, and let the key work for the last batch."""
    _remove_key(terminal_id)
    path = intake.launches_dir() / f"{terminal_id}.json"
    launch = json.loads(path.read_text(encoding="utf-8"))
    intake.write_json(path, {**launch, "until": time.time() + coverage.DRAIN_SECONDS})


def coverage_of(terminal_id: str) -> Optional[dict[str, Any]]:
    """The coverage of one terminal, or None when telemetry is off now or was off at its launch."""
    try:
        if not intake.enabled():
            return None
        launch = intake.read_json(intake.launches_dir() / f"{terminal_id}.json")
        problem = intake.not_ready()
        if launch is None:  # Another version deletes what it can't read.
            lost = terminal_id in _noted and problem == intake.OTHER_VERSION
            return {"state": "intake_unavailable", "reason": problem} if lost else None
        seen = intake.read_json(intake.launches_dir() / f"{terminal_id}.seen.json") or {}
        return coverage.judge(launch, seen, problem)
    except Exception as exc:
        logger.debug("Telemetry coverage of %s unreadable (%s)", terminal_id, type(exc).__name__)
        return None
