"""The files that the telemetry receiver and its senders share (#2197), in one private folder.

``launches/<id>.json`` says who may send, with only the digest of the launch key.
``launches/<id>.settings.json`` is Claude Code's ``--settings`` file and the only place of the key.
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
import time
from pathlib import Path
from typing import Any, Iterator, Optional

from cli_agent_orchestrator.constants import CAO_HOME_DIR
from cli_agent_orchestrator.services import settings_service
from cli_agent_orchestrator.utils.private_files import private_directory, write_exclusive

TELEMETRY_DIR = CAO_HOME_DIR / "telemetry"
HOST = "127.0.0.1"
# After the end of a launch its last batch may still arrive; Claude Code retries for about 10 s.
DRAIN_SECONDS = 15
LAUNCH_FILE = re.compile(r"([0-9a-f]{8})\.json")
NO_EXTRA = "the otel extra is not installed: pip install 'cli-agent-orchestrator[otel]'"


def enabled() -> bool:
    """The one switch: ``telemetry.enabled`` in settings.json, exactly ``true``."""
    block = settings_service._load().get("telemetry")
    return isinstance(block, dict) and block.get("enabled") is True


def launches_dir() -> Path:
    return TELEMETRY_DIR / "launches"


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


def _prepare_directories() -> None:
    private_directory(TELEMETRY_DIR)
    private_directory(launches_dir())


# ------------------------------------------------------------------ the receiver process


def intake_port() -> int:
    """This home's port. It is chosen once and kept, because running senders hold the address."""
    path = TELEMETRY_DIR / "port"
    if not path.exists():
        _prepare_directories()
        temporary = path.with_name(f"port.{secrets.token_hex(4)}.tmp")
        write_exclusive(temporary, str(_free_port()).encode(), [])
        try:
            os.link(temporary, path)  # Atomic, and the first writer wins.
        except FileExistsError:
            pass
        finally:
            temporary.unlink()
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
    """The port on which this home's own receiver listens now, or None. Never waits.

    A port that answers proves nothing: another program may have taken it. Only the process that
    holds the lock writes the lock file, and it writes the port after it has bound it.
    """
    try:
        fd = os.open(TELEMETRY_DIR / "receiver.lock", os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return None  # Nobody holds it.
    except BlockingIOError:
        try:
            pid, port = map(int, os.pread(fd, 64, 0).split())
            os.kill(pid, 0)  # Not what a killed receiver left behind.
            return port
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


def ended_at(launch: dict[str, Any]) -> Optional[float]:
    """When the launch ended, or None while it is live. The end of a manual one is set ahead."""
    end = launch.get("ended")
    return end if end is not None and end <= time.time() else None


def _register(launch_id: str, provider: str, **facts: Any) -> None:
    _prepare_directories()
    launch = {"provider": provider, "started": time.time(), **facts}
    write_json(launches_dir() / f"{launch_id}.json", launch)


def _route(port: int, launch_id: str, key: str) -> dict[str, str]:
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


def connect_claude(launch_id: str, port: int, settings: dict[str, Any], **facts: Any) -> str:
    """Register a launch and write its private ``--settings`` file, the only place of its key."""
    key = secrets.token_urlsafe(32)
    _register(
        launch_id, "claude_code", key_sha256=hashlib.sha256(key.encode()).hexdigest(), **facts
    )
    path = launches_dir() / f"{launch_id}.settings.json"
    write_json(path, {**settings, "env": _route(port, launch_id, key)})
    return str(path)
