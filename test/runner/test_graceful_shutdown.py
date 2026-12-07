"""A real ``cao-runner`` stopped by SIGTERM or SIGINT (#745).

Each test starts the installed ``cao-runner`` as a subprocess against a test
hub written over a raw socket, so the hub can do what a real one does not:
never answer the close handshake, or refuse the runner after its hello. The
assertions read the process's exit status and timing, the ready file, and the
close frame the hub received.
"""

import base64
import hashlib
import json
import os
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import List, Optional

import pytest

from cli_agent_orchestrator.runner import agent
from cli_agent_orchestrator.runner.protocol import CLOSE_PROTOCOL_MISMATCH, PROTOCOL_VERSION

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")

BIN = Path(sys.executable).parent
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
# How long a stopping runner may take: the close bound plus process exit.
STOP_BOUND = agent.SHUTDOWN_CLOSE_TIMEOUT + 3.0


def _read_exact(conn: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("peer closed")
        buf += chunk
    return buf


def _read_frame(conn: socket.socket):
    b0, b1 = _read_exact(conn, 2)
    opcode, length = b0 & 0x0F, b1 & 0x7F
    if length == 126:
        (length,) = struct.unpack("!H", _read_exact(conn, 2))
    elif length == 127:
        (length,) = struct.unpack("!Q", _read_exact(conn, 8))
    mask = _read_exact(conn, 4) if b1 & 0x80 else b"\0\0\0\0"
    data = bytes(b ^ mask[i % 4] for i, b in enumerate(_read_exact(conn, length)))
    return opcode, data


def _frame(opcode: int, data: bytes) -> bytes:
    n = len(data)
    head = bytes([0x80 | opcode])
    if n < 126:
        head += bytes([n])
    elif n < 1 << 16:
        head += bytes([126]) + struct.pack("!H", n)
    else:
        head += bytes([127]) + struct.pack("!Q", n)
    return head + data


class Hub:
    """One-connection-at-a-time WebSocket hub.

    ``mode``: ``"normal"`` welcomes and answers the close; ``"hang"`` welcomes,
    then never reads or answers again; ``"refuse"`` closes with 4400 after the
    hello; ``"late"`` holds the welcome until the runner's close frame arrives,
    then sends it and answers the close; ``"status"`` refuses the HTTP upgrade
    with ``status``.
    """

    def __init__(self, mode: str = "normal", status: int = 503) -> None:
        self.mode = mode
        self.status = status
        self.upgrades = 0
        self.hello_seen = threading.Event()
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(4)
        self.port = self.sock.getsockname()[1]
        self.hellos: List[dict] = []
        self.close_codes: List[Optional[int]] = []
        self.welcomed = threading.Event()
        self._held: List[socket.socket] = []
        self._stop = threading.Event()
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket) -> None:
        try:
            request = b""
            while b"\r\n\r\n" not in request:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                request += chunk
            self.upgrades += 1
            if self.mode == "status":
                conn.sendall(
                    f"HTTP/1.1 {self.status} Refused\r\nContent-Length: 0\r\n"
                    "Connection: close\r\n\r\n".encode()
                )
                return
            key = next(
                line.split(b":", 1)[1].strip()
                for line in request.split(b"\r\n")
                if line.lower().startswith(b"sec-websocket-key:")
            )
            accept = base64.b64encode(hashlib.sha1(key + _WS_GUID.encode()).digest())
            conn.sendall(
                b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                b"Connection: Upgrade\r\nSec-WebSocket-Accept: " + accept + b"\r\n\r\n"
            )
            opcode, data = _read_frame(conn)
            self.hellos.append(json.loads(data))
            self.hello_seen.set()
            if self.mode == "refuse":
                conn.sendall(_frame(0x8, struct.pack("!H", CLOSE_PROTOCOL_MISMATCH) + b"no"))
                time.sleep(1)
                return
            welcome = {"type": "welcome", "protocol": PROTOCOL_VERSION}
            if self.mode == "late":
                opcode, data = _read_frame(conn)
                while opcode != 0x8:
                    opcode, data = _read_frame(conn)
                self.close_codes.append(struct.unpack("!H", data[:2])[0])
                conn.sendall(_frame(0x1, json.dumps(welcome).encode()))
                conn.sendall(_frame(0x8, data[:2]))
                return
            conn.sendall(_frame(0x1, json.dumps(welcome).encode()))
            self.welcomed.set()
            if self.mode == "hang":
                self._held.append(conn)  # never read, never answer
                self._stop.wait()
                return
            while True:
                opcode, data = _read_frame(conn)
                if opcode == 0x9:
                    conn.sendall(_frame(0xA, data))
                elif opcode == 0x8:
                    code = struct.unpack("!H", data[:2])[0] if len(data) >= 2 else None
                    self.close_codes.append(code)
                    conn.sendall(_frame(0x8, data[:2]))
                    return
        except (ConnectionError, OSError, StopIteration):
            pass
        finally:
            if conn not in self._held:
                conn.close()

    def close(self) -> None:
        self._stop.set()
        self.sock.close()
        for conn in self._held:
            conn.close()


def _env(tmp_path: Path, url: str, token: bool = True, secret: str = "s" * 48) -> dict:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("CAO_", "TMUX", "PYTEST", "COV_")) and k != "HOME"
    }
    env.update(
        HOME=str(home),
        CAO_HOME_DIR=str(home / ".cao"),
        TMUX_TMPDIR=str(tmp_path),
        CAO_RUNNER_SERVER_URL=url,
        CAO_RUNNER_ID="stop-runner",
        CAO_RUNNER_READY_FILE=str(tmp_path / "ready"),
        CAO_LOG_LEVEL="INFO",
    )
    if token:
        token_file = tmp_path / "token"
        token_file.write_text(secret)
        token_file.chmod(0o600)
        env["CAO_RUNNER_TOKEN_FILE"] = str(token_file)
    return env


def _start(tmp_path: Path, url: str, token: bool = True, **kw) -> subprocess.Popen:
    with open(tmp_path / "runner.log", "wb") as log:
        return subprocess.Popen(
            [str(BIN / "cao-runner")],
            env=_env(tmp_path, url, token, **kw),
            stdout=log,
            stderr=subprocess.STDOUT,
        )


def _wait(predicate, timeout: float, what: str) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


def _stop(proc: subprocess.Popen, sig: int = signal.SIGTERM, timeout: float = 30.0):
    """Send ``sig``; return (exit status, seconds to exit)."""
    start = time.monotonic()
    proc.send_signal(sig)
    try:
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        raise
    return rc, time.monotonic() - start


@pytest.fixture(autouse=True)
def _keep_this_process_signal_handlers():
    """In-process tests install _serve's handlers in pytest itself: put them back."""
    saved = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
    yield
    for signum, handler in saved.items():
        signal.signal(signum, handler)


def _serve_in_process(runner, monkeypatch, deadline: float = 0.5, after: float = 0.2):
    """Run agent._serve in this process, SIGTERM it from another thread after
    ``after`` seconds, and return the times (from start) _hard_exit was called."""
    import asyncio

    start = time.monotonic()
    exits: List[float] = []
    monkeypatch.setattr(agent, "SHUTDOWN_DEADLINE", deadline)
    monkeypatch.setattr(agent, "_hard_exit", lambda: exits.append(time.monotonic() - start))
    threading.Timer(after, os.kill, args=(os.getpid(), signal.SIGTERM)).start()
    asyncio.run(asyncio.wait_for(agent._serve(runner), 10))
    return exits


@pytest.fixture
def cleanup():
    procs: List[subprocess.Popen] = []
    hubs: List[Hub] = []
    yield procs, hubs
    for proc in procs:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    for hub in hubs:
        hub.close()


def _connected(tmp_path: Path, hub: Hub, cleanup) -> subprocess.Popen:
    procs, hubs = cleanup
    hubs.append(hub)
    proc = _start(tmp_path, f"ws://127.0.0.1:{hub.port}")
    procs.append(proc)
    _wait(lambda: (tmp_path / "ready").exists(), 30, "ready file")
    assert hub.welcomed.is_set()
    return proc


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_a_signal_closes_cleanly_and_exits_0(tmp_path, cleanup, sig):
    hub = Hub("normal")
    proc = _connected(tmp_path, hub, cleanup)
    rc, took = _stop(proc, sig)
    assert rc == 0, (tmp_path / "runner.log").read_text()
    assert took < STOP_BOUND
    assert not (tmp_path / "ready").exists()
    # The hub saw a clean close, 1001 "going away", not a dropped socket.
    _wait(lambda: hub.close_codes, 5, "close frame")
    assert hub.close_codes == [agent.CLOSE_GOING_AWAY]
    # One connection only: a stopping runner does not reconnect, and its loop
    # ended by itself rather than being cancelled.
    assert len(hub.hellos) == 1
    assert "runner stop-runner stopped" in (tmp_path / "runner.log").read_text()


def test_a_hung_close_still_exits_0_within_the_bound(tmp_path, cleanup):
    hub = Hub("hang")
    proc = _connected(tmp_path, hub, cleanup)
    start = time.monotonic()
    proc.send_signal(signal.SIGTERM)
    # Not ready at once, while the close is still waiting on the hub.
    _wait(lambda: not (tmp_path / "ready").exists(), 1.0, "ready file removed")
    assert proc.poll() is None
    rc = proc.wait(timeout=30)
    took = time.monotonic() - start
    assert rc == 0, (tmp_path / "runner.log").read_text()
    assert took < STOP_BOUND, f"took {took:.1f}s"
    assert not (tmp_path / "ready").exists()
    assert "did not answer the close" in (tmp_path / "runner.log").read_text()


def test_an_unreachable_hub_still_exits_0_at_once(tmp_path, cleanup):
    procs, _ = cleanup
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]  # closed once the block ends: nothing listens
    proc = _start(tmp_path, f"ws://127.0.0.1:{port}")
    procs.append(proc)
    # The second failure starts a 2s delay, longer than a stop waits for the
    # loop before cancelling it.
    _wait(
        lambda: (tmp_path / "runner.log").read_bytes().count(b"cannot reach") >= 2,
        30,
        "two failed dials",
    )
    rc, took = _stop(proc)
    assert rc == 0, (tmp_path / "runner.log").read_text()
    # The retry delay is cut short, not waited out: the loop ends by itself.
    assert took < 3.0
    assert "runner stop-runner stopped" in (tmp_path / "runner.log").read_text()


def test_a_second_signal_exits_0_at_once(tmp_path, cleanup):
    hub = Hub("hang")
    proc = _connected(tmp_path, hub, cleanup)
    proc.send_signal(signal.SIGTERM)
    _wait(lambda: b"SIGTERM received" in (tmp_path / "runner.log").read_bytes(), 5, "first")
    rc, took = _stop(proc, signal.SIGTERM)
    assert rc == 0
    # Well before the hung close would time out.
    assert took < agent.SHUTDOWN_CLOSE_TIMEOUT - 2
    assert not (tmp_path / "ready").exists()


def test_a_refused_handshake_still_exits_1(tmp_path, cleanup):
    procs, hubs = cleanup
    hub = Hub("refuse")
    hubs.append(hub)
    proc = _start(tmp_path, f"ws://127.0.0.1:{hub.port}")
    procs.append(proc)
    rc = proc.wait(timeout=30)
    assert rc == 1, (tmp_path / "runner.log").read_text()
    assert "rejected this runner" in (tmp_path / "runner.log").read_text()
    assert not (tmp_path / "ready").exists()


def test_a_wrong_token_exits_1_against_the_real_hub(tmp_path, cleanup):
    from cli_agent_orchestrator.runner.hub import RunnerHub

    procs, _ = cleanup
    hub = RunnerHub(token="h" * 48, host="127.0.0.1", port=0)
    hub.start()
    try:
        proc = _start(tmp_path, f"ws://127.0.0.1:{hub.port}", secret="w" * 48)
        procs.append(proc)
        rc = proc.wait(timeout=30)
    finally:
        hub.stop()
    log = (tmp_path / "runner.log").read_text()
    assert rc == 1, log
    assert "refused this runner" in log and "401" in log
    # Neither token is ever written to the log.
    assert "w" * 48 not in log and "h" * 48 not in log
    assert not (tmp_path / "ready").exists()


@pytest.mark.parametrize("status", [401, 403])
def test_a_permanent_http_refusal_exits_1(tmp_path, cleanup, status):
    procs, hubs = cleanup
    hub = Hub("status", status=status)
    hubs.append(hub)
    proc = _start(tmp_path, f"ws://127.0.0.1:{hub.port}")
    procs.append(proc)
    assert proc.wait(timeout=30) == 1, (tmp_path / "runner.log").read_text()
    assert hub.upgrades == 1


@pytest.mark.parametrize("status", [404, 500, 503])
def test_a_transient_http_refusal_is_retried_and_a_stop_exits_0(tmp_path, cleanup, status):
    procs, hubs = cleanup
    hub = Hub("status", status=status)
    hubs.append(hub)
    proc = _start(tmp_path, f"ws://127.0.0.1:{hub.port}")
    procs.append(proc)
    _wait(lambda: hub.upgrades >= 2, 30, "a retried upgrade")
    assert proc.poll() is None
    rc, _ = _stop(proc)
    assert rc == 0, (tmp_path / "runner.log").read_text()


def test_a_stop_during_the_handshake_never_publishes_readiness(tmp_path, cleanup):
    procs, hubs = cleanup
    hub = Hub("late")
    hubs.append(hub)
    proc = _start(tmp_path, f"ws://127.0.0.1:{hub.port}")
    procs.append(proc)
    _wait(hub.hello_seen.is_set, 30, "hello")
    rc, _ = _stop(proc)
    log = (tmp_path / "runner.log").read_text()
    assert rc == 0, log
    # The welcome arrived after the stop: the runner did not take it as a
    # connection.
    assert hub.close_codes == [agent.CLOSE_GOING_AWAY]
    assert "connected to" not in log
    assert not (tmp_path / "ready").exists()


def test_a_welcome_after_a_stop_does_not_create_the_ready_file(tmp_path):
    """Deterministic: _session itself, with the stop landing inside recv()."""
    import asyncio

    ready = tmp_path / "ready"
    runner = agent.Runner(
        server_url="ws://127.0.0.1:9",
        token="t",
        runner_id="r",
        tmp_dir=str(tmp_path),
        ready_file=str(ready),
    )

    class Ws:
        async def send(self, _frame):
            pass

        async def recv(self):
            runner.request_stop()
            return json.dumps({"type": "welcome", "protocol": PROTOCOL_VERSION})

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

    async def main():
        runner._outbox_ready = asyncio.Event()
        await runner._session(Ws())

    asyncio.run(main())
    assert not ready.exists()
    assert not runner._welcomed


def test_the_hard_exit_touches_no_file_and_no_logging(monkeypatch):
    calls: List[str] = []

    def fail(*_a, **_k):
        raise AssertionError("must not be called on the hard-exit path")

    class Exited(BaseException):
        pass

    def fake_exit(code):
        calls.append(f"exit {code}")
        raise Exited()

    monkeypatch.setattr(agent.os, "_exit", fake_exit)
    monkeypatch.setattr(agent.os, "unlink", fail)
    monkeypatch.setattr(agent.Runner, "_set_ready", fail)
    monkeypatch.setattr(agent.logging, "shutdown", fail)
    for level in ("debug", "info", "warning", "error", "exception"):
        monkeypatch.setattr(agent.logger, level, fail)
    with pytest.raises(Exited):
        agent._hard_exit()
    assert calls == ["exit 0"]


def test_a_missing_token_still_exits_2(tmp_path, cleanup):
    procs, _ = cleanup
    proc = _start(tmp_path, "ws://127.0.0.1:9", token=False)
    procs.append(proc)
    assert proc.wait(timeout=30) == 2


def test_a_crash_is_not_reported_as_a_stop(monkeypatch, tmp_path):
    class Boom(RuntimeError):
        pass

    async def crash(self):
        raise Boom("unexpected")

    monkeypatch.setattr(agent.Runner, "run_forever", crash)
    runner = agent.Runner(
        server_url="ws://127.0.0.1:9", token="t", runner_id="r", tmp_dir=str(tmp_path)
    )
    before = signal.getsignal(signal.SIGTERM)
    with pytest.raises(Boom):
        import asyncio

        asyncio.run(agent._serve(runner))
    # No stop: the handlers in place before are back.
    assert signal.getsignal(signal.SIGTERM) is before


def test_the_watchdog_exits_when_the_stop_hangs(monkeypatch, tmp_path):
    """Teardown that ignores cancellation cannot keep the process alive."""
    import asyncio

    exits: List[str] = []
    monkeypatch.setattr(agent, "SHUTDOWN_DEADLINE", 0.5)
    monkeypatch.setattr(agent, "_hard_exit", lambda: exits.append("hard exit"))

    async def stuck(self):
        while True:
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                pass  # refuses to stop

    monkeypatch.setattr(agent.Runner, "run_forever", stuck)
    runner = agent.Runner(
        server_url="ws://127.0.0.1:9", token="t", runner_id="r", tmp_dir=str(tmp_path)
    )

    async def main():
        serve = asyncio.ensure_future(agent._serve(runner))
        await asyncio.sleep(0.2)
        os.kill(os.getpid(), signal.SIGTERM)
        await asyncio.wait({serve}, timeout=5)

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(main())
        deadline = time.monotonic() + 5
        while not exits and time.monotonic() < deadline:
            time.sleep(0.05)
    finally:
        loop.close()
    assert exits == ["hard exit"]


def test_a_stop_ends_the_reconnect_delay_without_an_error(tmp_path):
    import asyncio

    runner = agent.Runner(
        server_url="ws://127.0.0.1:9", token="t", runner_id="r", tmp_dir=str(tmp_path)
    )

    async def main():
        runner._stop_wake = asyncio.Event()
        pause = asyncio.ensure_future(runner._pause(30))
        await asyncio.sleep(0.05)
        runner.request_stop()
        # The delay is cut short and its cancelled sleep is not read as a failure.
        await asyncio.wait_for(pause, 2)

    asyncio.run(main())


def test_a_clean_stop_fits_inside_the_deadline_and_the_grace_period():
    budget = agent.SHUTDOWN_CLOSE_TIMEOUT + 2 * agent.SHUTDOWN_LOOP_GRACE
    assert budget < agent.SHUTDOWN_DEADLINE
    # The pod's terminationGracePeriodSeconds in base/runners.yaml.
    assert agent.SHUTDOWN_DEADLINE < 30


def test_the_watchdog_needs_no_event_loop(monkeypatch, tmp_path):
    """A loop blocked by synchronous work cannot hold the deadline back."""

    async def blocked(self):
        time.sleep(3)  # blocks the event loop; the signal arrives meanwhile

    monkeypatch.setattr(agent.Runner, "run_forever", blocked)
    runner = agent.Runner(
        server_url="ws://127.0.0.1:9", token="t", runner_id="r", tmp_dir=str(tmp_path)
    )
    exits = _serve_in_process(runner, monkeypatch, deadline=0.5, after=0.2)
    # Fired at about 0.7 s, while the loop was still blocked (until 3 s).
    assert exits and exits[0] < 2.0, exits


def test_a_stop_marks_stopping_and_unready_before_any_logging(monkeypatch, tmp_path):
    import asyncio

    ready = tmp_path / "ready"
    ready.write_text("r\n")
    runner = agent.Runner(
        server_url="ws://127.0.0.1:9",
        token="t",
        runner_id="r",
        tmp_dir=str(tmp_path),
        ready_file=str(ready),
    )
    seen: List[tuple] = []

    def info(msg, *a, **k):
        seen.append((msg, runner.stopping, ready.exists()))

    monkeypatch.setattr(agent.logger, "info", info)
    monkeypatch.setattr(agent.logger, "warning", info)

    async def idle(self):
        while not self.stopping:
            await asyncio.sleep(0.01)

    monkeypatch.setattr(agent.Runner, "run_forever", idle)
    _serve_in_process(runner, monkeypatch, deadline=30, after=0.2)
    stop_logs = [entry for entry in seen if "received" in entry[0]]
    assert stop_logs, seen
    # By the time anything is logged the stop has begun and readiness is gone.
    assert all(stopping and not exists for _msg, stopping, exists in seen), seen
    # A signal during asyncio.run's teardown, after the stop, exits 0 at once.
    assert signal.getsignal(signal.SIGTERM) is agent._on_signal_after_stop
    assert signal.getsignal(signal.SIGINT) is agent._on_signal_after_stop


@pytest.mark.parametrize("reply", ["not json", '{"type": "nope"}'])
def test_a_reply_after_a_stop_is_not_parsed(tmp_path, reply):
    """Deterministic: a malformed late reply is not a failure once stopping."""
    import asyncio

    ready = tmp_path / "ready"
    runner = agent.Runner(
        server_url="ws://127.0.0.1:9",
        token="t",
        runner_id="r",
        tmp_dir=str(tmp_path),
        ready_file=str(ready),
    )

    class Ws:
        async def send(self, _frame):
            pass

        async def recv(self):
            runner.request_stop()
            return reply

    asyncio.run(runner._session(Ws()))  # neither JSONDecodeError nor SystemExit
    assert not ready.exists()
    assert not runner._welcomed


@pytest.mark.parametrize("url", ["ws://[bad", "http://127.0.0.1:9", "ws://10.0.0.1:9", "not a url"])
def test_a_bad_hub_url_exits_2_before_dialling(tmp_path, cleanup, url):
    procs, _ = cleanup
    proc = _start(tmp_path, url)
    procs.append(proc)
    assert proc.wait(timeout=30) == 2, (tmp_path / "runner.log").read_text()
    assert "Traceback" not in (tmp_path / "runner.log").read_text()
