"""``cao-telemetry-receiver``: take Claude Code's log records on loopback and append them to a file.

One process per CAO home, decided by a lock, and apart from cao-server, so that a restart of
cao-server loses no records. It answers a request only after the filtered records are on disk, and
it never stores a request's headers, address or raw body. See docs/telemetry.md.
"""

import argparse
import collections
import errno
import fcntl
import hashlib
import hmac
import json
import os
import re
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

from cli_agent_orchestrator.services.settings_service import SettingsUnreadableError
from cli_agent_orchestrator.telemetry import coverage, intake
from cli_agent_orchestrator.telemetry.claude_filter import SCOPE, attribute, filter_logs

MAX_BODY = 4 << 20
MAX_LINE = 8 << 20
MAX_FILE = 32 << 20
MAX_FILES = 8
MAX_CONNECTIONS = 16
HEADER_SECONDS = 3  # Before a key is seen: slow senders must not hold the places.
CONNECTION_SECONDS = 10
BUSY_SECONDS = 1.0
TICK_SECONDS = 2.0
_CONNECT_HELP = (
    "write a private settings file for one Claude Code that you start yourself, and print the "
    "command. It works for 24 hours. It does not look at whether this Claude Code already sends "
    "its records somewhere else: with this file they go to CAO instead."
)
_ROUTE = re.compile(r"/ingest/([0-9a-f]{8})/([A-Za-z0-9_-]{43})/v1/logs")
_PROFILE = re.compile(r"(?!.*[0-9]{6})[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_sync = getattr(os, "fdatasync", os.fsync)


_said: collections.deque[float] = collections.deque(maxlen=100)


def say(text: str, *, always: bool = False) -> None:
    if not always:
        now = time.monotonic()  # Bounded: a faulty client must not fill the log.
        if len(_said) == 100 and now - _said[0] <= 3_600:
            return
        _said.append(now)
    print(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {text}", file=sys.stderr, flush=True)


class Output:
    """The append-only file: whole lines only, a bounded size and a bounded number of files."""

    def __init__(self, folder: Path, name: str = intake.OUTPUT, *, sync_each: bool = True) -> None:
        self.folder, self.path = folder, folder / name
        self.stem = self.path.stem
        self.archive = re.compile(rf"{re.escape(self.stem)}-([0-9]{{6,18}})\.jsonl")
        self.fd = self._open()
        self.sync_each = sync_each
        self.dirty = False
        self.whole = True  # False while the last write may have left a part of a line.

    def _open(self) -> int:
        fd = intake.open_private(self.path, os.O_RDWR | os.O_CREAT | os.O_APPEND)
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
            say(f"cut a half line at the end of {self.path.name}")
        return fd

    def _archives(self) -> list[tuple[int, Path]]:
        """By number, the oldest first. The clock can go back; the numbers only rise."""
        found = [(self.archive.fullmatch(path.name), path) for path in self.folder.iterdir()]
        return sorted((int(match[1]), path) for match, path in found if match)

    def sync(self) -> None:
        """Sync a pending batch before replacing the file or advancing its checkpoint."""
        if self.dirty:
            _sync(self.fd)
            self.dirty = False

    def append(self, line: bytes) -> None:
        """Append a whole line, syncing immediately by default."""
        try:
            same = self.whole and os.path.samestat(os.lstat(self.path), os.fstat(self.fd))
        except FileNotFoundError:
            same = False
        size = os.fstat(self.fd).st_size
        if same and size and size + len(line) > MAX_FILE:
            self.sync()
            number = max((number for number, _ in self._archives()), default=0) + 1
            os.rename(self.path, self.folder / f"{self.stem}-{number:06d}.jsonl")
            same = False
        if not same:  # Rotated, removed by a person, or to be repaired.
            self.sync()
            fresh = self._open()
            os.close(self.fd)
            self.fd, size, self.whole = fresh, os.fstat(fresh).st_size, True
            for _, old in self._archives()[: -(MAX_FILES - 1)]:
                old.unlink(missing_ok=True)
                say(f"deleted {old.name}: more than {MAX_FILES} files", always=True)
        self.whole = False
        try:
            if os.write(self.fd, line) != len(line):
                raise OSError(errno.ENOSPC, "short write")
            if self.sync_each:
                _sync(self.fd)
            else:
                self.dirty = True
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
        self.open: dict[socket.socket, float] = {}  # Each with its last moment.
        self.work = threading.Lock()
        self.failing = False
        self.seen: dict[str, dict[str, Any]] = {}
        self.unsaved: set[str] = set()
        super().__init__((intake.HOST, port), Handler)
        self.output = Output(intake.TELEMETRY_DIR)

    # -------------------------------------------------------------- connections

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)  # Full: the CLI tries again.
            return
        self.open[request] = time.monotonic() + HEADER_SECONDS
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
        return (match[1], launch) if intake.works(launch) else None

    def accept(self, launch_id: str, launch: dict[str, Any], body: bytes) -> int:
        """Filter and store one export request. Returns the HTTP status."""
        if not self.work.acquire(timeout=BUSY_SECONDS):
            return 503
        try:
            facts = self._facts(launch_id, launch)
            try:
                now = facts["cao.received_unix_nano"]
                logs, marks = filter_logs(self.message.FromString(body), facts, now)
            except Exception as exc:  # Not a log export. The body is never quoted.
                say(f"a request could not be read ({type(exc).__name__})")
                return 400
            status = self._append(logs) if marks else 200
            if status == 200 and marks and "started" in launch:
                seen = self._seen(launch_id, launch)
                before = coverage.gaps(seen)
                scopes = logs[0]["scopeLogs"] if len(logs) == 1 else []
                linkable = len(scopes) == 1 and scopes[0]["scope"].get("name") == SCOPE
                coverage.add_batch(seen, marks, linkable=linkable)
                if coverage.gaps(seen) != before:
                    seen["changed"] = time.time()
                self._save(launch_id, seen)
            return status
        finally:
            self.work.release()

    @staticmethod
    def _facts(launch_id: str, launch: dict[str, Any]) -> dict[str, Any]:
        name = "cao.terminal.id" if "started" in launch else "cao.manual.id"
        facts = {name: launch_id, "cao.provider": str(launch.get("provider"))}
        profile = launch.get("agent_profile")
        if isinstance(profile, str) and _PROFILE.fullmatch(profile):
            facts["cao.agent.profile"] = profile
        return {**facts, "cao.received_unix_nano": time.time_ns()}

    def _seen(self, launch_id: str, launch: dict[str, Any]) -> dict[str, Any]:
        path = intake.launches_dir() / f"{launch_id}.seen.json"
        seen = self.seen.get(launch_id) or intake.read_json(path) or {}
        if seen.get("started") != launch["started"]:
            seen = coverage.new_seen(launch)
        self.seen[launch_id] = seen
        return seen

    def _save(self, launch_id: str, seen: dict[str, Any]) -> None:
        stored = {name: value for name, value in seen.items() if name != "recent"}
        try:
            intake.write_json(intake.launches_dir() / f"{launch_id}.seen.json", stored)
            self.unsaved.discard(launch_id)
        except OSError as exc:
            self.unsaved.add(launch_id)  # ``tick`` tries again.
            say(f"coverage can't be stored: {errno.errorcode.get(exc.errno or 0, 'error')}")

    def _append(self, logs: list[dict[str, Any]]) -> int:
        line = json.dumps({"resourceLogs": logs}, separators=(",", ":"), allow_nan=False) + "\n"
        if len(line) > MAX_LINE:
            say("a request was refused: its line would be too long")
            return 413
        try:
            self.output.append(line.encode())
        except OSError as exc:
            if not self.failing:
                reason = errno.errorcode.get(exc.errno or 0, str(exc))
                say(f"records can't be stored: {reason}", always=True)
            self.failing = True
            return 503
        if self.failing:
            say("records are stored again")
        self.failing = False
        return 200

    # -------------------------------------------------------------- housekeeping

    def tick(self) -> int:
        """Close slow connections, write changed coverage, forget launches that are over.

        Returns how many keys still work."""
        for request, last in list(self.open.items()):
            if time.monotonic() > last:
                try:
                    request.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        known = {name: launch for name, launch in intake.launches() if "started" in launch}
        for launch_id, launch in known.items():
            with self.work:
                seen = self._seen(launch_id, launch)
                found = coverage.judge(launch, seen, None)
                report = {name: value for name, value in found.items() if name != "records"}
                if seen.get("reported") != report and self._report(launch_id, launch, found):
                    seen["reported"] = report
                    self.unsaved.add(launch_id)
                if launch_id in self.unsaved:
                    self._save(launch_id, seen)
        with self.work:
            for launch_id in self.seen.keys() - known.keys():
                del self.seen[launch_id]
            self.unsaved &= known.keys()
        return len(intake.clean_up())

    def _report(self, launch_id: str, launch: dict[str, Any], found: dict[str, Any]) -> bool:
        values = {"event.name": "cao.telemetry.coverage", "cao.coverage.state": found["state"]}
        if found.get("reason"):
            values["cao.coverage.reason"] = found["reason"]
        if found.get("gaps"):
            values["cao.coverage.gaps"] = [f"{low}-{high}" for low, high in found["gaps"]]
        if found.get("gaps_unknown"):
            values["cao.coverage.gaps_unknown"] = True
        facts = self._facts(launch_id, launch)
        record = {
            "timeUnixNano": str(facts["cao.received_unix_nano"]),
            "body": {"stringValue": "cao.telemetry.coverage"},
            "attributes": [attribute(name, value) for name, value in values.items()],
        }
        resource = {"attributes": [attribute(name, value) for name, value in facts.items()]}
        scope = {"scope": {"name": "cao.telemetry"}, "logRecords": [record]}
        return self._append([{"resource": resource, "scopeLogs": [scope]}]) == 200


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    # Without it an older Python answers a line that it can't read with no status, as in HTTP/0.9.
    default_request_version = "HTTP/1.1"
    timeout = 5
    server: Receiver

    def log_message(self, format: str, *args: Any) -> None:
        """No access log: the path holds the launch key."""

    def send_error(self, code: int, message: Any = None, explain: Any = None) -> None:
        """Every answer: a status and no text, because the usual text quotes the request."""
        self.close_connection = True
        self.send_response(code)
        self.send_header("Content-Type", "application/x-protobuf")
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        if code == 503:
            self.send_header("Retry-After", "1")
        self.end_headers()

    def do_POST(self) -> None:
        self.server.open[self.connection] = time.monotonic() + CONNECTION_SECONDS
        found = self.server.launch_for(self.path)
        status, body = self._body() if found else (403, b"")
        if found and status == 200:
            status = self.server.accept(*found, body)
        self.send_error(status)

    def _body(self) -> tuple[int, bytes]:
        encoding = self.headers.get("Content-Encoding", "identity").lower()
        kind = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if kind != "application/x-protobuf" or encoding not in ("identity", "gzip"):
            return 415, b""
        lengths = self.headers.get_all("Content-Length", [])
        if "Transfer-Encoding" in self.headers or not lengths:
            say("a request without a clear length was refused. An old Claude Code? Update it")
            return 411, b""
        if len(lengths) > 1 or not re.fullmatch("[0-9]{1,10}", lengths[0]):
            return 400, b""
        size = int(lengths[0])
        if size > MAX_BODY:
            return 413, b""
        raw = self.rfile.read(size)
        if len(raw) != size:
            return 400, b""
        if encoding == "gzip":
            unpack = zlib.decompressobj(wbits=31)
            try:
                raw = unpack.decompress(raw, MAX_BODY + 1)
            except zlib.error:
                return 400, b""
            if len(raw) > MAX_BODY:
                return 413, b""
            if not unpack.eof or unpack.unused_data:
                return 400, b""  # Cut off, or a second part that would be lost.
        return 200, raw


def _lock() -> Optional[int]:
    """The lock that makes this the only receiver of the CAO home, held until the process ends."""
    path = intake.TELEMETRY_DIR / "receiver.lock"
    fd = intake.open_private(path, os.O_RDWR | os.O_CREAT)
    for _ in range(10):  # A status check holds a shared lock for a moment.
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            time.sleep(0.05)
    os.close(fd)
    return None


def _wait_for_the_end(server: Receiver, lock: int) -> None:
    """Housekeeping until telemetry is off and no key works, or the CAO home is gone."""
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
        say(f"{intake.not_ready()}. Start one first: cao-telemetry-receiver")
        return 1
    if proxies := intake.proxies_in_the_way(os.environ):
        say(
            f"a proxy is set ({', '.join(proxies)}). Set no_proxy or NO_PROXY. Each list that "
            f"is set must include {intake.HOST} or be exactly *. Then run this command again "
            "and start Claude Code in the same shell."
        )
        return 1
    try:
        path = intake.connect_claude(port)
    except (OSError, ValueError) as exc:
        say(f"can't write the settings file: {exc}")
        return 1
    print(f"claude --settings {shlex.quote(path)}")
    return 0


def main(arguments: Optional[list[str]] = None) -> int:
    """Run the receiver in the foreground."""
    parser = argparse.ArgumentParser(prog="cao-telemetry-receiver", description=main.__doc__)
    parser.add_argument("--connect-claude", action="store_true", help=_CONNECT_HELP)
    connect = parser.parse_args(arguments).connect_claude
    try:
        enabled = intake.enabled(strict=True)
    except SettingsUnreadableError as exc:
        say(exc.redacted_detail())
        return 1
    if not enabled:
        intake.clean_up()
        say("telemetry is off. Turn it on: cao config set telemetry.enabled true")
        return 2
    if connect:
        return _connect()
    port = 0
    try:
        intake.prepare()
        lock = _lock()
        if lock is None:
            print("A receiver already runs for this CAO home.")
            return 0
        unclean = os.fstat(lock).st_size > 0  # Only a clean ``stop`` empties it, no failed start.
        if unclean:
            os.pwrite(lock, b"x", 0)  # But no receiver is ready before the last line here.
        port = intake.intake_port()
        server = Receiver(port)
        if unclean:  # What is on file may be old. What can't be stored stays in ``unsaved``.
            for launch_id, launch in intake.launches():
                if "started" in launch:
                    server._seen(launch_id, launch)["unknown"] = True
                    server._save(launch_id, server.seen[launch_id])
        ready = f"{os.getpid()} {port} {intake.PROTOCOL}".ljust(64)  # Longer than any before.
        os.pwrite(lock, ready.encode(), 0)  # See intake._receiver.
    except ImportError:
        say(intake.NO_EXTRA)
        return 2
    except intake.NotPrivate as exc:
        say(f"can't start: {exc}")
        return 1
    except (OSError, ValueError) as exc:
        name = errno.errorcode.get(getattr(exc, "errno", None) or 0, type(exc).__name__)
        say(f"can't start on {intake.HOST}, port {port or 'unknown'} ({name})")
        return 1

    def stop(*_: Any) -> None:
        if server.work.acquire(timeout=BUSY_SECONDS):  # Not in the middle of a write.
            for launch_id in list(server.unsaved):
                server._save(launch_id, server.seen[launch_id])
            if not server.unsaved:
                os.ftruncate(lock, 0)  # A clean end: the next one can trust what is on file.
        os._exit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    threading.Thread(target=_wait_for_the_end, args=(server, lock), daemon=True).start()
    say(f"receiving on {intake.HOST}:{port}")
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
