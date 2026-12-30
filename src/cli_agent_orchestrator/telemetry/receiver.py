"""``cao-telemetry-receiver``: take Claude Code's log records on loopback and append them to a file.

One process per CAO home, decided by a lock, and apart from cao-server, so that a restart of
cao-server loses no records. It answers a request only after the filtered records are on disk, and
it never stores a request's headers, address or raw body. See docs/telemetry.md.
"""

import argparse
import errno
import fcntl
import hashlib
import hmac
import itertools
import json
import os
import re
import secrets
import shlex
import signal
import socket
import socketserver
import sys
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Optional

from cli_agent_orchestrator.telemetry import intake
from cli_agent_orchestrator.telemetry.claude_filter import filter_logs

MAX_BODY = 4 << 20
MAX_LINE = 8 << 20
MAX_FILE = 32 << 20
MAX_FILES = 8
MAX_CONNECTIONS = 16
CONNECTION_SECONDS = 10
BUSY_SECONDS = 1.0
TICK_SECONDS = 2.0
OUTPUT = "records.jsonl"
# A Claude Code started by hand has no terminal whose end CAO sees, so its key has a last moment.
MANUAL_SECONDS = 86_400
_CONNECT_HELP = (
    "write a private settings file for one Claude Code that you start yourself, and print the "
    "command. It works for 24 hours. It does not look at whether this Claude Code already sends "
    "its records somewhere else: with this file they go to CAO instead."
)
_ROUTE = re.compile(r"/ingest/([0-9a-f]{8})/([A-Za-z0-9_-]{43})/v1/logs")
_PROFILE = re.compile(r"(?!.*\d{6})[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_sync = getattr(os, "fdatasync", os.fsync)


_said = itertools.count()


def say(text: str) -> None:
    if next(_said) < 1_000:  # Bounded: a faulty client must not fill the log.
        print(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {text}", file=sys.stderr, flush=True)


class Output:
    """The append-only file: whole lines only, a bounded size and a bounded number of files."""

    def __init__(self, folder: Path) -> None:
        self.folder, self.path = folder, folder / OUTPUT
        self.fd = self._open()
        self.whole = True  # False while the last write may have left a part of a line.

    def _open(self) -> int:
        flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = os.open(self.path, flags, 0o600)
        # A kill during a write can leave a part of a line. It was never acknowledged: cut it.
        size = end = os.fstat(fd).st_size
        while end:
            start = max(0, end - 65_536)
            newline = os.pread(fd, end - start, start).rfind(b"\n")
            end = start if newline < 0 else start + newline + 1
            if newline >= 0:
                break
        if end != size:
            os.ftruncate(fd, end)
        return fd

    def append(self, line: bytes) -> None:
        """Write one line to disk, or raise ``OSError`` and leave the file as it was."""
        try:
            same = self.whole and os.path.samestat(os.stat(self.path), os.fstat(self.fd))
        except FileNotFoundError:
            same = False
        size = os.fstat(self.fd).st_size
        if same and size and size + len(line) > MAX_FILE:
            os.rename(self.path, self.folder / f"records-{time.time_ns():020d}.jsonl")
            same = False
        if not same:  # Rotated, removed by a person, or to be repaired.
            fresh = self._open()
            os.close(self.fd)
            self.fd, size, self.whole = fresh, os.fstat(fresh).st_size, True
            for old in sorted(self.folder.glob("records-*.jsonl"))[: -(MAX_FILES - 1)]:
                old.unlink(missing_ok=True)
        self.whole = False
        try:
            if os.write(self.fd, line) != len(line):
                raise OSError(errno.ENOSPC, "short write")
            _sync(self.fd)
        except OSError:
            os.ftruncate(self.fd, size)
            self.whole = True
            raise
        self.whole = True


class Receiver(socketserver.ThreadingTCPServer):
    allow_reuse_address = True  # The same port at once after a restart.
    daemon_threads = True
    block_on_close = False
    request_queue_size = 64

    def __init__(self, port: int) -> None:
        from opentelemetry.proto.collector.logs.v1 import logs_service_pb2

        self.message = logs_service_pb2.ExportLogsServiceRequest
        self.slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self.open: dict[socket.socket, float] = {}
        self.work = threading.Lock()
        self.failing = False
        super().__init__((intake.HOST, port), Handler)
        self.output = Output(intake.TELEMETRY_DIR)

    # -------------------------------------------------------------- connections

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)  # Full: the CLI tries again.
            return
        self.open[request] = time.monotonic()
        try:
            super().process_request(request, client_address)
        except Exception:
            self._release(request)
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._release(request)

    def _release(self, request: Any) -> None:
        if self.open.pop(request, None) is not None:
            self.slots.release()

    def handle_error(self, request: Any, client_address: Any) -> None:
        kind = sys.exc_info()[0]  # The type only: a message could hold request data.
        if kind is not None and not issubclass(kind, OSError):
            say(f"a request failed ({kind.__name__})")

    # -------------------------------------------------------------- records

    def launch_for(self, path: str) -> Optional[tuple[str, dict[str, Any]]]:
        """The launch that this address belongs to, if its key is right and still valid."""
        match = _ROUTE.fullmatch(path)
        launch = intake.read_json(intake.launches_dir() / f"{match[1]}.json") if match else None
        if not match or not launch:
            return None
        digest = hashlib.sha256(match[2].encode()).hexdigest()
        if not hmac.compare_digest(digest, str(launch.get("key_sha256"))):
            return None
        if time.time() - launch.get("ended", time.time()) > intake.DRAIN_SECONDS:
            return None
        return match[1], launch

    def accept(self, terminal_id: str, launch: dict[str, Any], body: bytes) -> int:
        """Filter and store one export request. Returns the HTTP status."""
        if not self.work.acquire(timeout=BUSY_SECONDS):
            return 503
        try:
            try:
                request = self.message.FromString(body)
                facts = self._facts(terminal_id, launch)
                logs, count = filter_logs(request, facts)
            except Exception as exc:  # Not a log export. The body is never quoted.
                say(f"a request could not be read ({type(exc).__name__})")
                return 400
            if not count:
                return 200
            if not self._append(logs):
                return 503
            return 200
        finally:
            self.work.release()

    @staticmethod
    def _facts(terminal_id: str, launch: dict[str, Any]) -> dict[str, Any]:
        name = "cao.manual.id" if launch.get("manual") else "cao.terminal.id"
        facts = {name: terminal_id, "cao.provider": str(launch.get("provider"))}
        profile = launch.get("agent_profile")
        if isinstance(profile, str) and _PROFILE.fullmatch(profile):
            facts["cao.agent.profile"] = profile
        return {**facts, "cao.received_unix_nano": time.time_ns()}

    def _append(self, logs: list[dict[str, Any]]) -> bool:
        line = json.dumps({"resourceLogs": logs}, separators=(",", ":"), allow_nan=False) + "\n"
        try:
            if len(line) > MAX_LINE:
                raise OSError(errno.EFBIG, "line too long")
            self.output.append(line.encode())
        except OSError as exc:
            if not self.failing:
                say(f"records can't be stored: {errno.errorcode.get(exc.errno or 0, 'error')}")
            self.failing = True
            return False
        if self.failing:
            say("records are stored again")
        self.failing = False
        return True

    # -------------------------------------------------------------- housekeeping

    def tick(self) -> bool:
        """Close slow connections, forget ended launches. Returns whether a launch is live."""
        for request, since in list(self.open.items()):
            if time.monotonic() - since > CONNECTION_SECONDS:
                try:
                    request.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        live = False
        for launch_id, launch in intake.launches():
            ended = intake.ended_at(launch)
            if ended is None:
                live = True
            elif time.time() - ended > intake.DRAIN_SECONDS:  # The key is dead: forget it.
                for suffix in (".settings.json", ".json"):
                    (intake.launches_dir() / f"{launch_id}{suffix}").unlink(missing_ok=True)
        return live


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 5
    server: Receiver

    def log_message(self, format: str, *args: Any) -> None:
        """No access log: the path holds the launch key."""

    def do_POST(self) -> None:
        found = self.server.launch_for(self.path)
        status = 403
        if found:
            status, body = self._body()
            if status == 200:
                status = self.server.accept(*found, body)
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", "application/x-protobuf")
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        if status == 503:
            self.send_header("Retry-After", "1")
        self.end_headers()

    def _body(self) -> tuple[int, bytes]:
        encoding = self.headers.get("Content-Encoding", "identity").lower()
        kind = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if kind != "application/x-protobuf" or encoding not in ("identity", "gzip"):
            return 415, b""
        try:
            raw = self._raw()
            if raw is not None and encoding == "gzip":
                unpack = zlib.decompressobj(wbits=31)
                raw = unpack.decompress(raw, MAX_BODY + 1)
                if len(raw) <= MAX_BODY and not unpack.eof:
                    return 400, b""
        except (ValueError, zlib.error):
            return 400, b""
        return (413, b"") if raw is None or len(raw) > MAX_BODY else (200, raw)

    def _raw(self) -> Optional[bytes]:
        """The body as sent, or None if it is too large."""
        if self.headers.get("Transfer-Encoding", "").lower() != "chunked":
            return self._exactly(int(self.headers.get("Content-Length", "")))
        data, total = bytearray(), 0
        while size := int(self.rfile.readline(64).split(b";")[0], 16):
            total += size
            part = self._exactly(size) if total <= MAX_BODY else None
            if part is None:
                return None
            data += part
            self.rfile.readline(8)
        return bytes(data)

    def _exactly(self, size: int) -> Optional[bytes]:
        if size < 0:
            raise ValueError("bad length")
        if size > MAX_BODY:
            return None
        data = self.rfile.read(size)
        if len(data) != size:
            raise ValueError("the body ended early")
        return data


def _lock() -> Optional[int]:
    """The lock that makes this the only receiver of the CAO home, held until the process ends."""
    path = intake.TELEMETRY_DIR / "receiver.lock"
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    for _ in range(10):  # A status check holds a shared lock for a moment.
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.ftruncate(fd, 0)
            return fd
        except BlockingIOError:
            time.sleep(0.05)
    os.close(fd)
    return None


def _wait_for_the_end(server: Receiver, lock: int) -> None:
    """Housekeeping until telemetry is off with no live launch, or the CAO home is gone."""
    path = intake.TELEMETRY_DIR / "receiver.lock"
    while True:
        time.sleep(TICK_SECONDS)
        try:
            if not os.path.samestat(os.stat(path), os.fstat(lock)):
                break
        except OSError:
            break
        try:
            if not server.tick() and not intake.enabled():
                break
        except Exception as exc:
            say(f"housekeeping failed ({type(exc).__name__})")
    server.shutdown()


def _connect() -> int:
    """Connect one Claude Code that a person starts, and print the command for it."""
    port = intake.receiver_port()
    if port is None:
        say("no receiver runs for this CAO home. Start one first: cao-telemetry-receiver")
        return 1
    end = time.time() + MANUAL_SECONDS
    try:
        path = intake.connect_claude(secrets.token_hex(4), port, {}, manual=True, ended=end)
    except OSError as exc:
        say(f"can't write the settings file: {errno.errorcode.get(exc.errno or 0, 'error')}")
        return 1
    print(f"claude --settings {shlex.quote(path)}")
    return 0


def main(arguments: Optional[list[str]] = None) -> int:
    """Run the receiver in the foreground."""
    parser = argparse.ArgumentParser(prog="cao-telemetry-receiver", description=main.__doc__)
    parser.add_argument("--connect-claude", action="store_true", help=_CONNECT_HELP)
    connect = parser.parse_args(arguments).connect_claude
    if not intake.enabled():
        say("telemetry is off. Turn it on: cao config set telemetry.enabled true")
        return 2
    if connect:
        return _connect()
    port = 0
    try:
        port = intake.intake_port()
        lock = _lock()
        if lock is None:
            print("A receiver already runs for this CAO home.")
            return 0
        server = Receiver(port)
        os.write(lock, f"{os.getpid()} {port}".encode())  # See intake.receiver_port.
    except ImportError:
        say(intake.NO_EXTRA)
        return 2
    except (OSError, ValueError) as exc:
        name = errno.errorcode.get(getattr(exc, "errno", None) or 0, type(exc).__name__)
        say(f"can't start on {intake.HOST}, port {port or 'unknown'} ({name})")
        return 1

    def stop(*_: Any) -> None:
        server.work.acquire(timeout=BUSY_SECONDS)  # Not in the middle of a write.
        os._exit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    threading.Thread(target=_wait_for_the_end, args=(server, lock), daemon=True).start()
    say(f"receiving on {intake.HOST}:{port}")
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
