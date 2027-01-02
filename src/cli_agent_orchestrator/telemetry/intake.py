"""The files that the telemetry receiver and its senders share (#2197), in one private folder.

``launches/<id>.json`` says who may send, with only the digest of the launch key. One that
cao-server wrote has ``started``; its key works until the terminal ends. See ``launch.py``.
``launches/<id>.settings.json`` is Claude Code's ``--settings`` file and the only place of the key.
For an agent of CAO the key waits in ``launches/<id>.key.json`` until the launch line moves it there.
Off by default; then nothing here is created.
"""

import fcntl
import hashlib
import json
import os
import random
import re
import secrets
import socket
import stat
import time
from pathlib import Path
from typing import Any, Iterator, Mapping, Optional

from cli_agent_orchestrator.constants import CAO_HOME_DIR
from cli_agent_orchestrator.services import settings_service
from cli_agent_orchestrator.utils.private_files import write_exclusive

TELEMETRY_DIR = CAO_HOME_DIR / "telemetry"
HOST = "127.0.0.1"
OUTPUT = "records.jsonl"
# A Claude Code started by hand has no terminal whose end CAO sees, so its key has a last moment.
MANUAL_SECONDS = 86_400
MAX_MANUAL = 64
# How long the record of an ended terminal stays for the receiver's last word about it.
LAST_WORD_SECONDS = 30
LAUNCH_FILE = re.compile(r"([0-9a-f]{8})\.json")
# What cao-server and the receiver agree on. Raise it when the files in ``launches`` change meaning.
PROTOCOL = 2
NOT_RUNNING = "the receiver is not running"
OTHER_VERSION = "another version of the receiver is running, restart it"
NO_EXTRA = "the otel extra is not installed: pip install 'cli-agent-orchestrator[otel]'"


def enabled(*, strict: bool = False) -> bool:
    """The one switch: ``telemetry.enabled`` in settings.json, exactly ``true``."""
    load = settings_service._load_or_raise if strict else settings_service._load
    block = load().get("telemetry")
    return isinstance(block, dict) and block.get("enabled") is True


def launches_dir() -> Path:
    return TELEMETRY_DIR / "launches"


# ------------------------------------------------------------------ private files


class NotPrivate(OSError):
    """A file or folder that somebody else owns, can open, or can reach by another name."""


def _require_private(path: Path, info: os.stat_result) -> None:
    folder = path in (TELEMETRY_DIR, launches_dir())
    kind = stat.S_ISDIR(info.st_mode) if folder else stat.S_ISREG(info.st_mode)
    alone = folder or info.st_nlink == 1
    if not kind or not alone or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        what = "a folder of yours with mode 700" if folder else "your file, mode 600, one link"
        raise NotPrivate(f"{path} must be {what}")


def open_private(path: Path, flags: int) -> int:
    """Open a file, and check the opened file itself before anything is read or changed."""
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, 0o600)
    try:
        _require_private(path, os.fstat(fd))
    except NotPrivate:
        os.close(fd)
        raise
    return fd


def prepare() -> None:
    """Create the folders. Raise ``NotPrivate`` if they or a file in them are not ours alone."""
    for folder in (TELEMETRY_DIR, launches_dir()):
        folder.mkdir(mode=0o700, exist_ok=True)
        _require_private(folder, folder.lstat())
    used = [TELEMETRY_DIR / name for name in (OUTPUT, "receiver.lock", "port")]
    for path in [*used, *TELEMETRY_DIR.glob("records-*.jsonl"), *launches_dir().iterdir()]:
        try:
            _require_private(path, path.lstat())
        except FileNotFoundError:
            pass


def read_json(path: Path) -> Optional[dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_json(path: Path, data: dict[str, Any]) -> None:
    """Replace ``path`` in one step with an owner-only file."""
    temporary = path.with_name(f"{path.name}.{secrets.token_hex(4)}.tmp")
    try:
        write_exclusive(temporary, json.dumps(data).encode(), [])
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


# ------------------------------------------------------------------ the receiver process


def intake_port() -> int:
    """This home's port, for the holder of the lock. It is chosen once and kept, because running
    senders hold the address."""
    path = TELEMETRY_DIR / "port"
    if not path.exists():
        temporary = path.with_name("port.tmp")
        temporary.unlink(missing_ok=True)
        write_exclusive(temporary, str(_free_port()).encode(), [])
        os.replace(temporary, path)
    port = int(path.read_text(encoding="ascii"))
    if not 1024 <= port <= 65535:
        raise ValueError("the saved port is out of range")
    return port


def _free_port() -> int:
    # Below the ranges from which systems pick ports for outgoing connections.
    for port in random.sample(range(20_000, 32_000), 50):
        with socket.socket() as probe:
            try:
                probe.bind((HOST, port))
                return port
            except OSError:
                continue
    raise OSError("no free port")


def receiver_port() -> Optional[int]:
    """The port on which a receiver that is ready for this version listens now, or None."""
    found = _receiver()
    return found[0] if found and found[1] else None


def not_ready() -> Optional[str]:
    """Why no receiver is ready, or None."""
    if receiver_port():
        return None
    return OTHER_VERSION if _receiver() else NOT_RUNNING


def _receiver() -> Optional[tuple[int, bool]]:
    """The port of this home's own receiver, and whether it has our version. Never waits.

    A port that answers proves nothing: another program may have taken it. Only the process that
    holds the lock writes the lock file, and it writes the port after it has bound it.
    """
    try:
        fd = open_private(TELEMETRY_DIR / "receiver.lock", os.O_RDONLY)
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return None  # Nobody holds it.
    except BlockingIOError:
        try:
            pid, port, *protocol = map(int, os.pread(fd, 64, 0).split())
            os.kill(pid, 0)  # Not what a killed receiver left behind.
            return port, protocol == [PROTOCOL]
        except (OSError, ValueError):
            return None  # Still starting.
    finally:
        os.close(fd)


# ------------------------------------------------------------------ one launch


def launches() -> Iterator[tuple[str, dict[str, Any]]]:
    try:
        names = sorted(entry.name for entry in os.scandir(launches_dir()))
    except OSError:
        return
    for name in names:
        match = LAUNCH_FILE.fullmatch(name)
        if not match:
            continue
        launch = read_json(launches_dir() / name)
        if launch:
            yield match[1], launch


def works(launch: dict[str, Any]) -> bool:
    """Whether the launch's key still works. After ``until`` it is over, without a rest."""
    until = launch.get("until", 0)
    return until is None or bool(time.time() < until)


def clean_up() -> list[dict[str, Any]]:
    """Delete the files of every launch that is over. Returns those whose key still works."""
    working = []
    for launch_id, launch in launches():
        if works(launch):
            working.append(launch)
        # A terminal's record stays while the terminal lives, also without a key, and a bit longer.
        until = launch.get("until") or time.time()
        if works(launch) or ("started" in launch and time.time() <= until + LAST_WORD_SECONDS):
            continue
        for path in sorted(launches_dir().glob(f"{launch_id}.*"), reverse=True):  # The key first.
            path.unlink(missing_ok=True)
    return working


def proxies_in_the_way(environment: Mapping[str, str]) -> list[str]:
    """The proxy variables that are set, unless every no-proxy list names 127.0.0.1."""
    found = "https_proxy HTTPS_PROXY http_proxy HTTP_PROXY all_proxy ALL_PROXY".split()
    found = [name for name in found if environment.get(name)]
    lists = [environment[name] for name in ("no_proxy", "NO_PROXY") if name in environment]
    named = [text.strip() == "*" or HOST in re.split(r"[\s,]+", text) for text in lists]
    return [] if named and all(named) else found


def route(port: int, launch_id: str, key: str) -> dict[str, str]:
    """The whole log route. Content stays off at the source, whatever the shell sets."""
    content = "USER_PROMPTS ASSISTANT_RESPONSES TOOL_DETAILS TOOL_CONTENT RAW_API_BODIES".split()
    return {
        "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
        "OTEL_LOGS_EXPORTER": "otlp",
        "OTEL_METRICS_EXPORTER": "none",
        "OTEL_TRACES_EXPORTER": "none",
        "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL": "http/protobuf",
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT": (
            f"http://{HOST}:{port}/ingest/{launch_id}/{key}/v1/logs"
        ),
        "OTEL_EXPORTER_OTLP_HEADERS": "",
        "OTEL_EXPORTER_OTLP_LOGS_HEADERS": "",
        "OTEL_LOGS_EXPORT_INTERVAL": "1000",
        **{f"OTEL_LOG_{name}": "0" for name in content},
    }


def connect_claude(port: int) -> str:
    """Register one Claude Code and write its ``--settings`` file, the only place of its key."""
    prepare()
    folder = os.open(launches_dir(), os.O_RDONLY | os.O_CLOEXEC)
    try:
        fcntl.flock(folder, fcntl.LOCK_EX)  # Two commands at once must not pass the limit.
        if sum("started" not in launch for launch in clean_up()) >= MAX_MANUAL:
            raise ValueError(f"{MAX_MANUAL} keys still work, and that is the limit")
        launch_id, key = secrets.token_hex(4), secrets.token_urlsafe(32)
        launch = {
            "provider": "claude_code",
            "until": time.time() + MANUAL_SECONDS,
            "key_sha256": hashlib.sha256(key.encode()).hexdigest(),
        }
        write_json(launches_dir() / f"{launch_id}.json", launch)
        path = launches_dir() / f"{launch_id}.settings.json"
        write_json(path, {"env": route(port, launch_id, key)})
        return str(path)
    finally:
        os.close(folder)
