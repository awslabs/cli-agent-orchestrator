"""The time a host door's write expires (PR #2040 review, round 10: Copilot 5064422085).

The Hermes gateway runs one connection's calls one after another, so a write can wait there and
run after the page gave up on it: a Start the page called "not known" could then start a session
after the user checked the shelf and started it again. Every answer of the door names this
backend's clock (``served_at``); every write the time its page stops waiting, in that clock
(``expires_at``). These rules are shelf-core's:

* ``served.expiry_of``: a write that comes after its ``expires_at`` is refused before anything
  (``request_expired``); its time left becomes a monotonic deadline. The page's clock is not used:
  a backend clock minutes ahead of the page, or behind it, makes no difference, as the page sends
  the time in the backend's clock.
* ``Actions``: with that deadline, each CAO call is made only when it can end by it (its connect and
  its read; the create call's longer read), and is given the time left, so nothing of the write is
  sent after it. Without one (REST, Kiro Crew) nothing changes.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from typing import Any, List, Optional, Tuple

import pytest
from cao_shelf import actions, cao, served
from cao_shelf.errors import HTTP_STATUS, REQUEST_EXPIRED_MESSAGE, ShelfError
from cao_shelf_support import HERMES_OPTIONS, ActionsRig
from cao_shelf_support import validate_hermes as validate

INBOX = "/terminals/b2ce9908/inbox/messages"
WAITING = "b94da5c6"  # the tester in payments-fix, waiting_user_answer on the busy day
ASK = {"message": "status?", "conductor_id": "b2ce9908"}
START = {"idempotency_key": "k" * 16, "agent_profile": "developer", "working_directory": "/w"}
# A Start's create call under the Hermes options (``start_wait_from_cao``, #2048): its connect and
# its read of the Start wait, which is the fallback allowance here (the fake CAO's /health does not
# say start_allowance_seconds) plus the setup margin.
START_ROOM = cao.CONNECT_TIMEOUT + actions.FALLBACK_START_ALLOWANCE + actions.START_SETUP_MARGIN


def refused(fn: Any, *a: Any, **kw: Any) -> ShelfError:
    with pytest.raises(ShelfError) as exc:
        fn(*a, **kw)
    return exc.value


def expired(e: ShelfError) -> bool:
    return e.code == "request_expired" and e.message == REQUEST_EXPIRED_MESSAGE


class Spy:
    """The writer's calls, with the time each was given (``within``)."""

    def __init__(self, rig: ActionsRig) -> None:
        self.calls: List[Tuple[str, Optional[float]]] = []
        real = rig.actions._writer

        def writer() -> Any:
            w = real()
            for name in (
                "get_session",
                "get_terminal",
                "get_output",
                "inbox_messages",
                "post_inbox_message",
                "post_input",
                "create_session",
                "delete_session",
            ):
                setattr(w, name, self._wrap(name, getattr(w, name)))
            return w

        rig.actions._writer = writer  # type: ignore[method-assign]

    def _wrap(self, name: str, fn: Any) -> Any:
        def call(*a: Any, **kw: Any) -> Any:
            self.calls.append((name, kw.get("within")))
            return fn(*a, **kw)

        return call

    def names(self) -> List[str]:
        return [n for n, _ in self.calls]


# ----------------------------------------------------------------------------- the contract
def test_request_expired_is_a_code_of_the_contract() -> None:
    assert HTTP_STATUS["request_expired"] == 409
    validate(
        "errors.schema.json", ShelfError("request_expired", REQUEST_EXPIRED_MESSAGE).envelope()
    )
    assert ShelfError("request_expired", "x").retryable is False


# ------------------------------------------------------------------ served: the backend's clock
@pytest.fixture
def clocks(monkeypatch: pytest.MonkeyPatch) -> Any:
    """This backend's wall clock and monotonic clock, set by the test."""

    class Clocks:
        wall = 1_800_000_000.0
        mono = 500.0

    monkeypatch.setattr(served, "wall", lambda: Clocks.wall)
    monkeypatch.setattr(served, "monotonic", lambda: Clocks.mono)
    return Clocks


def test_the_clocks_are_the_wall_clock_and_one_that_counts_a_suspend() -> None:
    assert abs(served.wall() - time.time()) < 5
    # Copilot 5071889853: on Linux CLOCK_BOOTTIME, on macOS CLOCK_MONOTONIC (both count a suspend,
    # unlike ``time.monotonic``), else ``time.monotonic``; it counts from the same boot here
    suspend = {"linux": "CLOCK_BOOTTIME", "darwin": "CLOCK_MONOTONIC"}.get(sys.platform)
    now = time.monotonic() if suspend is None else time.clock_gettime(getattr(time, suspend))
    assert 0 <= served.monotonic() - now < 5


@pytest.mark.parametrize(
    ("platform", "clock"), [("linux", "CLOCK_BOOTTIME"), ("darwin", "CLOCK_MONOTONIC")]
)
def test_the_deadline_clock_of_each_platform_counts_a_suspend(platform: str, clock: str) -> None:
    if not hasattr(time, clock):
        pytest.skip(f"{clock} is not on this system")
    picked: Any = served.suspend_aware(platform)
    assert picked.func is time.clock_gettime and picked.args == (getattr(time, clock),)


def test_another_platform_or_a_missing_clock_keeps_time_monotonic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert served.suspend_aware("win32") is time.monotonic

    def refused(number: int) -> float:
        raise OSError("not on this kernel")

    monkeypatch.setattr(time, "clock_gettime", refused)
    assert served.suspend_aware("linux") is time.monotonic


def test_every_answer_names_the_backends_clock_in_ms(clocks: Any) -> None:
    clocks.wall = 1_800_000_000.123
    assert served.named({"a": 1}, "default") == {
        "a": 1,
        "served_profile": "default",
        "served_at": 1_800_000_000_123,
    }


@pytest.mark.parametrize("skew", [-600.0, -120.0, 0.0, 120.0, 600.0])
def test_a_write_in_time_gets_its_time_left_whatever_the_skew_to_the_page(
    clocks: Any, skew: float
) -> None:
    """The page's clock is minutes off this backend's (``skew``): the page reads ``served_at``
    and sends ``expires_at`` in this backend's clock, so the write gets the time the page gave it.
    """
    page = 1_800_000_000.0
    clocks.wall = page + skew
    answered = served.named({}, "default")["served_at"]  # the page's last read
    # the page: this backend's time now (its read was just now) plus its deadline, 40 s
    expires_at = answered + 40_000
    clocks.wall += 0.5  # the write arrives half a second later
    assert served.expiry_of(expires_at) == pytest.approx(clocks.mono + 39.5)


@pytest.mark.parametrize("skew", [-600.0, 600.0])
def test_a_write_that_waited_past_its_time_is_refused_before_anything(
    clocks: Any, skew: float
) -> None:
    """The write waited in the gateway for longer than the page's deadline: refused, nothing done."""
    clocks.wall = 1_800_000_000.0 + skew
    expires_at = served.named({}, "default")["served_at"] + 40_000
    clocks.wall += 40.001
    assert expired(refused(served.expiry_of, expires_at))


def test_a_pause_between_the_two_clock_readings_does_not_lengthen_the_write(
    clocks: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Copilot 5064659230: the handler pauses for 60 s between its two clock readings. The
    deadline is the expiry or earlier, never 60 s later: the monotonic clock is read first."""
    paused = {"yet": False}

    def pausing(read: Any) -> Any:
        def now() -> float:
            value = float(read())
            if not paused["yet"]:  # the pause comes after the first reading, whichever it is
                paused["yet"] = True
                clocks.wall += 60
                clocks.mono += 60
            return value

        return now

    monkeypatch.setattr(served, "wall", pausing(served.wall))
    monkeypatch.setattr(served, "monotonic", pausing(served.monotonic))
    clocks.wall, clocks.mono = 1_800_000_000.0, 500.0
    # 40 s left before the pause: 20 s past its time after it
    assert expired(refused(served.expiry_of, 1_800_000_040_000))
    paused["yet"] = False
    clocks.wall, clocks.mono = 1_800_000_000.0, 500.0
    deadline = served.expiry_of(1_800_000_140_000)  # 140 s left before the pause
    assert deadline <= 500.0 + 140.0, f"the pause lengthened the write to {deadline - 500:.0f} s"


# 10**400 (and -10**400): a JSON integer no float can hold (Copilot 5065564122)
@pytest.mark.parametrize(
    "value",
    [None, "1800000000000", True, float("nan"), float("inf"), [1], 10**400, -(10**400)],
)
def test_a_write_without_a_time_is_refused(clocks: Any, value: Any) -> None:
    e = refused(served.expiry_of, value)
    assert e.code == "invalid_request"


# ------------------------------------------------------------------------ actions: each CAO call
@pytest.fixture
def rig(tmp_path: Path) -> ActionsRig:
    return ActionsRig(tmp_path, "busy", options=HERMES_OPTIONS).warm()


def test_the_call_bounds_are_the_clients_own() -> None:
    assert actions.CALL_SECONDS == cao.CONNECT_TIMEOUT + cao.READ_TIMEOUT
    assert actions.START_CALL_SECONDS == cao.CONNECT_TIMEOUT + actions.START_READ_TIMEOUT


def test_a_queued_ask_that_runs_after_its_expiry_sends_nothing(rig: ActionsRig) -> None:
    spy = Spy(rig)
    expiry = rig.mono + actions.CALL_SECONDS - 0.001  # not even one call fits
    assert expired(refused(rig.actions.ask, "payments-fix", ASK, expiry=expiry))
    assert spy.calls == [], "a CAO call was made after the write's time"
    assert rig.cao.count("POST", INBOX) == 0


def test_an_ask_whose_checks_reach_its_expiry_posts_nothing(rig: ActionsRig) -> None:
    spy = Spy(rig)
    real = rig.actions._writer

    def writer() -> Any:
        w = real()
        get_session = w.get_session

        def slow(name: str, **kw: Any) -> Any:
            rig.mono += 10  # the read took 10 s: 5 s are left, less than one more call
            return get_session(name, **kw)

        w.get_session = slow  # type: ignore[method-assign]
        return w

    rig.actions._writer = writer  # type: ignore[method-assign]
    expiry = rig.mono + 15
    assert expired(refused(rig.actions.ask, "payments-fix", ASK, expiry=expiry))
    assert rig.cao.count("POST", INBOX) == 0
    assert "post_inbox_message" not in spy.names()


def test_an_ask_in_time_gives_each_call_the_time_left_and_reads_delivery_only_in_time(
    rig: ActionsRig,
) -> None:
    spy = Spy(rig)
    expiry = rig.mono + 2 * actions.CALL_SECONDS + 1
    got = rig.actions.ask("payments-fix", ASK, expiry=expiry)
    assert got["accepted"] is True
    assert rig.cao.count("POST", INBOX) == 1
    post = dict(spy.calls)["post_inbox_message"]
    assert post == pytest.approx(2 * actions.CALL_SECONDS + 1), "the post was not bounded"
    assert dict(spy.calls)["inbox_messages"] is not None
    # less time: the post is made (it takes 2 s), the delivery read is not (the answer comes in
    # time)
    spy.calls.clear()
    real = rig.actions._writer

    def writer() -> Any:
        w = real()
        post = w.post_inbox_message

        def slow(*a: Any, **kw: Any) -> Any:
            rig.mono += 2
            return post(*a, **kw)

        w.post_inbox_message = slow  # type: ignore[method-assign]
        return w

    rig.actions._writer = writer  # type: ignore[method-assign]
    got = rig.actions.ask("payments-fix", ASK, expiry=rig.mono + actions.CALL_SECONDS + 1)
    assert got["accepted"] is True and got["delivery"] == "unknown"
    assert "inbox_messages" not in spy.names()


def test_a_queued_start_that_runs_after_its_expiry_starts_nothing(rig: ActionsRig) -> None:
    before = len(rig.cao.writes())
    expiry = rig.mono + START_ROOM - 0.001  # the create call cannot end in time
    assert expired(refused(rig.actions.start, START, expiry=expiry))
    assert len(rig.cao.writes()) == before, "a session was created after the write's time"


def test_a_start_in_time_is_made_and_ends_by_its_expiry(rig: ActionsRig) -> None:
    spy = Spy(rig)
    got = rig.actions.start(START, expiry=rig.mono + START_ROOM + 3)
    assert got["conductor_id"]
    assert spy.calls == [("create_session", pytest.approx(START_ROOM + 3))]


def test_a_start_whose_cao_address_resolves_past_its_room_creates_nothing(rig: ActionsRig) -> None:
    """Copilot 5064659207: resolving ``localhost`` (building the writer) takes 10 s. The room is
    checked after it: the create call no longer fits, so it is not made."""
    real = rig.actions._writer

    def resolving() -> Any:
        rig.mono += 10
        return real()

    rig.actions._writer = resolving  # type: ignore[method-assign]
    before = len(rig.cao.writes())
    expiry = rig.mono + START_ROOM + 5
    assert expired(refused(rig.actions.start, START, expiry=expiry))
    assert len(rig.cao.writes()) == before, "the create call was made after its room ran out"


@pytest.mark.parametrize("method", ["start", "ask"])
def test_a_pause_between_the_room_and_the_send_sends_nothing(rig: ActionsRig, method: str) -> None:
    """Copilot 5064659207: the write's absolute deadline goes with each of its CAO calls. A pause
    after its room was given (60 s past the expiry) ends at the call itself: nothing is sent after
    the expiry."""
    real = rig.actions._writer
    name = "create_session" if method == "start" else "post_inbox_message"
    # past the expiry: a Start's room is its whole wait (START_ROOM), an ask's one call
    pause = 60 + (START_ROOM if method == "start" else 0)

    def writer() -> Any:
        w = real()
        send = getattr(w, name)

        def paused(*a: Any, **kw: Any) -> Any:
            rig.mono += pause
            return send(*a, **kw)

        setattr(w, name, paused)
        return w

    rig.actions._writer = writer  # type: ignore[method-assign]
    before = len(rig.cao.writes())
    if method == "start":
        e = refused(rig.actions.start, START, expiry=rig.mono + START_ROOM + 5)
    else:
        # before the ask's 24 s check deadline, so the expiry is the earlier bound (Copilot
        # 5071032123: the post's send is cut at the earlier of the two, and gets its refusal)
        e = refused(
            rig.actions.ask, "payments-fix", ASK, expiry=rig.mono + actions.CALL_SECONDS + 5
        )
    assert expired(e) and e.not_sent
    assert len(rig.cao.writes()) == before, f"{name} was sent after the write's expiry"


class _Listener:
    """A loopback port that records every byte it is sent, and never answers. ``received`` waits
    until the client has closed its connection (pr-review F3: no fixed sleep before the check)."""

    def __init__(self) -> None:
        import socket as _socket
        import threading as _threading

        self.got = b""
        self.eof = False
        self._ended = _threading.Event()
        self.sock = _socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(4)
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}"
        _threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                conn.settimeout(2)
                try:
                    while chunk := conn.recv(4096):
                        self.got += chunk
                    self.eof = True
                except OSError:
                    pass
            self._ended.set()

    def received(self) -> bytes:
        """All the bytes of the first connection, once it ended at the client's close (EOF)."""
        assert self._ended.wait(5), "no connection reached the listener"
        assert self.eof, "the client did not close its connection"
        return self.got

    def close(self) -> None:
        self.sock.close()


def test_a_write_whose_connect_ends_after_its_expiry_is_not_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Copilot 5064659207: the connect (it resolves the name again) takes 10 s and the write's
    expiry passes meanwhile. The deadline is checked again after the connect, before the request
    is sent: nothing reaches CAO, and the refusal says nothing was sent."""
    import socket as _socket

    srv = _Listener()
    now = [100.0]
    writer = actions.CaoWriter(srv.url, loopback_numbers=True)
    writer.monotonic, writer.end = (lambda: now[0]), 105.0
    real = _socket.create_connection

    def slow(*a: Any, **kw: Any) -> Any:
        now[0] += 10
        return real(*a, **kw)

    monkeypatch.setattr(cao.socket, "create_connection", slow)
    try:
        e = refused(
            writer.create_session,
            agent_profile="developer",
            provider=None,
            session_name=None,
            working_directory="/w",
            initial_message=None,
            idempotency_key="k" * 16,
        )
        assert expired(e) and e.not_sent
        got = srv.received()
        assert got == b"", f"CAO was sent {got[:40]!r} after the expiry"
    finally:
        srv.close()


def test_a_write_in_time_is_sent_with_its_expiry_on_the_writer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same connect within the expiry: the request goes out (the check is not a refusal)."""
    srv = _Listener()
    now = [100.0]
    writer = actions.CaoWriter(srv.url, loopback_numbers=True)
    writer.monotonic, writer.end = (lambda: now[0]), 105.0
    try:
        e = refused(writer.delete_session, "cao-x", within=0.3)
        assert e.code == "cao_timeout"  # the listener never answers
        assert srv.received().startswith(b"DELETE /sessions/cao-x ")
    finally:
        srv.close()


def _start_with_a_body(writer: Any) -> ShelfError:
    return refused(
        writer.create_session,
        agent_profile="developer",
        provider=None,
        session_name=None,
        working_directory="/w",
        initial_message="hello",
        idempotency_key="k" * 16,
    )


def test_a_pause_after_the_connect_past_the_expiry_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Copilot 5065350475: the deadline is checked before each send, not only at the connect. A
    pause after the connect that takes the write past its expiry, before any byte went out: not
    sent (``request_expired``)."""
    srv = _Listener()
    now = [100.0]
    writer = actions.CaoWriter(srv.url, loopback_numbers=True)
    writer.monotonic, writer.end = (lambda: now[0]), 105.0
    real = cao._NumberedConnection.connect

    def then_pause(self: Any) -> None:
        real(self)
        now[0] += 10

    monkeypatch.setattr(cao._NumberedConnection, "connect", then_pause)
    try:
        e = _start_with_a_body(writer)
        assert expired(e) and e.not_sent
        got = srv.received()
        assert got == b"", f"CAO was sent {got[:40]!r} after the expiry"
    finally:
        srv.close()


def test_a_pause_after_the_headers_past_the_expiry_is_not_known(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Copilot 5065350475: the headers went out, then the write's time ran out before its body: the
    body is not sent, and CAO may have the headers, so it is not a not-sent refusal: no answer
    (``cao_timeout``, sent), which a host with ``result_unknown`` calls not known."""
    import http.client as _http

    srv = _Listener()
    now = [100.0]
    writer = actions.CaoWriter(srv.url, loopback_numbers=True)
    writer.monotonic, writer.end = (lambda: now[0]), 105.0
    real = _http.HTTPConnection.send

    def then_pause(self: Any, data: Any) -> None:
        real(self, data)
        now[0] += 10

    monkeypatch.setattr(_http.HTTPConnection, "send", then_pause)
    try:
        e = _start_with_a_body(writer)
        assert e.code == "cao_timeout" and not e.not_sent
        assert actions._no_answer(e), "a partly sent write was called not sent"
        got = srv.received()
        assert got.startswith(b"POST /sessions?"), got[:40]
        assert got.endswith(b"\r\n\r\n") and b"hello" not in got, "the body went out late"
    finally:
        srv.close()


def test_each_send_waits_at_most_until_the_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Copilot 5065564091: a send is bounded by the time left to the write's expiry, not by the
    socket's timeout set at the connect. The connect takes 3 s of the 5 s left: the headers' send
    may wait 2 s, the body's 1 s (one more second went by)."""
    srv = _Listener()
    now = [100.0]
    writer = actions.CaoWriter(srv.url, loopback_numbers=True)
    writer.monotonic, writer.end = (lambda: now[0]), 105.0
    real_connect = cao._NumberedConnection.connect
    waits: List[Optional[float]] = []
    real_sendall = cao._EndingSocket.sendall

    def slow_connect(self: Any) -> None:
        real_connect(self)
        now[0] += 3

    def sendall(self: Any, data: Any, *a: Any) -> None:
        waits.append(self.gettimeout())
        now[0] += 1
        real_sendall(self, data, *a)

    monkeypatch.setattr(cao._NumberedConnection, "connect", slow_connect)
    monkeypatch.setattr(cao._EndingSocket, "sendall", sendall)
    try:
        e = _start_with_a_body(writer)  # the listener never answers: the read's time runs out
        assert e.code == "cao_timeout" and not e.not_sent
        assert waits == [pytest.approx(2.0), pytest.approx(1.0)], waits
    finally:
        srv.close()


def test_a_send_that_times_out_is_not_known(monkeypatch: pytest.MonkeyPatch) -> None:
    """Copilot 5065564091: a send that ran out of time may have sent part of the request: no
    answer (``cao_timeout``, sent), which a host with ``result_unknown`` calls not known."""
    import socket as _socket

    srv = _Listener()
    writer = actions.CaoWriter(srv.url, loopback_numbers=True)
    writer.end = time.monotonic() + 5

    def sendall(self: Any, data: Any, *a: Any) -> None:
        raise _socket.timeout("timed out")

    monkeypatch.setattr(cao._EndingSocket, "sendall", sendall)
    try:
        e = _start_with_a_body(writer)
        assert e.code == "cao_timeout" and not e.not_sent
        assert actions._no_answer(e), "a send that timed out was called not sent"
    finally:
        srv.close()


def answer_body(rig: ActionsRig) -> Any:
    token = rig.actions.prompt(WAITING)["prompt_token"]
    return {"answer": "y", "expect_status": "waiting_user_answer", "prompt_token": token}


def test_a_queued_answer_that_runs_after_its_expiry_types_nothing(rig: ActionsRig) -> None:
    body = answer_body(rig)
    spy = Spy(rig)
    e = refused(
        rig.actions.answer,
        WAITING,
        body,
        within=actions.ANSWER_CHECK_SECONDS,
        expiry=rig.mono + 1,
    )
    assert expired(e)
    assert spy.calls == [] and rig.cao.count("POST", f"/terminals/{WAITING}/input") == 0


def test_an_answer_whose_checks_reach_its_expiry_types_nothing(rig: ActionsRig) -> None:
    body = answer_body(rig)
    real = rig.actions._writer

    def writer() -> Any:
        w = real()
        get_output = w.get_output

        def slow(tid: str, mode: str = "full", **kw: Any) -> Any:
            rig.mono += 10
            return get_output(tid, mode, **kw)

        w.get_output = slow  # type: ignore[method-assign]
        return w

    rig.actions._writer = writer  # type: ignore[method-assign]
    expiry = rig.mono + actions.CALL_SECONDS + 5  # the output read leaves 7 s: no input
    e = refused(
        rig.actions.answer, WAITING, body, within=actions.ANSWER_CHECK_SECONDS, expiry=expiry
    )
    assert expired(e)
    assert rig.cao.count("POST", f"/terminals/{WAITING}/input") == 0


def test_an_answer_in_time_bounds_its_input_by_the_expiry(rig: ActionsRig) -> None:
    body = answer_body(rig)
    spy = Spy(rig)
    expiry = rig.mono + 40
    got = rig.actions.answer(WAITING, body, within=actions.ANSWER_CHECK_SECONDS, expiry=expiry)
    assert got["delivered"] is True
    calls = dict(spy.calls)
    assert calls["post_input"] == pytest.approx(40)
    assert calls["get_terminal"] == pytest.approx(actions.ANSWER_CHECK_SECONDS)


def test_the_wait_for_another_answer_ends_by_the_expiry(rig: ActionsRig) -> None:
    body = answer_body(rig)
    waits: List[float] = []

    class Held:
        def acquire(self, timeout: float = -1) -> bool:
            waits.append(timeout)
            rig.mono += timeout
            return False

    with rig.actions._lock:
        rig.actions._answer_locks[WAITING] = (Held(), 0)  # type: ignore[assignment]
    expiry = rig.mono + actions.CALL_SECONDS + 3
    e = refused(
        rig.actions.answer, WAITING, body, within=actions.ANSWER_CHECK_SECONDS, expiry=expiry
    )
    assert expired(e) and waits == [pytest.approx(actions.CALL_SECONDS + 3)]
    assert rig.cao.count("POST", f"/terminals/{WAITING}/input") == 0


def planned(rig: ActionsRig, names: List[str]) -> Any:
    rig.poller.tick()
    plan = rig.actions.stop_plan({"scope": "named", "sessions": names})
    items = [{"name": s["name"], "last_active": s["last_active"]} for s in plan["sessions"]]
    return {"plan_id": plan["plan_id"], "sessions": items}


def test_a_queued_stop_plan_reads_nothing(tmp_path: Path) -> None:
    rig = ActionsRig(tmp_path, "quiet", options=HERMES_OPTIONS).warm()
    names = rig.add_stale(1)
    rig.poller.tick()
    spy = Spy(rig)
    body = {"scope": "named", "sessions": names}
    assert expired(refused(rig.actions.stop_plan, body, expiry=rig.mono + 1))
    assert spy.calls == []


def test_a_queued_stop_that_runs_after_its_expiry_stops_nothing(tmp_path: Path) -> None:
    rig = ActionsRig(tmp_path, "quiet", options=HERMES_OPTIONS).warm()
    body = planned(rig, rig.add_stale(2))
    spy = Spy(rig)
    assert expired(refused(rig.actions.stop_execute, body, expiry=rig.mono + 1))
    assert spy.calls == [] and rig.cao.deletes() == []
    # nothing of the plan was used: sent again in time, it stops both
    got = rig.actions.stop_execute(body, expiry=rig.mono + 100)
    assert [r["outcome"] for r in got["results"]] == ["stopped", "stopped"]


def test_a_stop_that_reaches_its_expiry_between_sessions_stops_no_more(tmp_path: Path) -> None:
    rig = ActionsRig(tmp_path, "quiet", options=HERMES_OPTIONS).warm()
    body = planned(rig, rig.add_stale(3))
    real = rig.actions._writer

    def writer() -> Any:
        w = real()
        read, delete = w.get_session, w.delete_session

        def slow_read(name: str, **kw: Any) -> Any:
            rig.mono += 5
            return read(name, **kw)

        def slow_stop(name: str, **kw: Any) -> Any:
            rig.mono += 10
            return delete(name, **kw)

        w.get_session = slow_read  # type: ignore[method-assign]
        w.delete_session = slow_stop  # type: ignore[method-assign]
        return w

    rig.actions._writer = writer  # type: ignore[method-assign]
    # 30 s: the first session's read (5 s) and stop (10 s) fit; 15 s are left: the second's read
    # fits, its stop does not (10 s left); the third gets nothing
    got = rig.actions.stop_execute(body, expiry=rig.mono + 30)
    validate("actions.schema.json", got, "StopExecuteResponse")
    outcomes = [(r["outcome"], r.get("message")) for r in got["results"]]
    assert outcomes == [
        ("stopped", None),
        ("failed", actions.STOP_EXPIRED_MESSAGE),
        ("failed", actions.STOP_EXPIRED_MESSAGE),
    ]
    assert len(rig.cao.deletes()) == 1


@pytest.mark.parametrize("call", ["get_session", "delete_session", "after get_session"])
def test_a_stop_paused_after_its_room_sends_nothing_for_that_session(
    tmp_path: Path, call: str
) -> None:
    """Copilot 5064659207: a pause of 60 s after the room of a stop's read, or of its DELETE, was
    given. The expiry carried by the call refuses it: no DELETE, and that session and the ones
    after it are "not stopped". pr-review F2 at cb5c176e: nothing was sent for that session, so
    it is still in the plan whether its read or its DELETE was refused, and "Try again" with the
    same plan stops it."""
    rig = ActionsRig(tmp_path, "quiet", options=HERMES_OPTIONS).warm()
    names = rig.add_stale(2)
    body = planned(rig, names)
    real = rig.actions._writer

    def writer() -> Any:
        w = real()
        method = call.split()[-1]
        send = getattr(w, method)

        def paused(name: str, **kw: Any) -> Any:
            if call.startswith("after"):  # the read ends in time; the DELETE's room is not there
                got = send(name, **kw)
                rig.mono += 60
                return got
            rig.mono += 60
            return send(name, **kw)

        setattr(w, method, paused)
        return w

    rig.actions._writer = writer  # type: ignore[method-assign]
    got = rig.actions.stop_execute(body, expiry=rig.mono + 40)
    outcomes = [(r["outcome"], r.get("message")) for r in got["results"]]
    assert outcomes == [("failed", actions.STOP_EXPIRED_MESSAGE)] * 2
    assert rig.cao.deletes() == []
    plan = rig.actions._plans[body["plan_id"]]
    assert not plan.consumed, "a session with nothing sent was left used in the plan"
    rig.actions._writer = real  # type: ignore[method-assign]
    again = rig.actions.stop_execute(body, expiry=rig.mono + 40)
    assert [r["outcome"] for r in again["results"]] == ["stopped", "stopped"]


def test_the_wait_for_another_stop_ends_by_the_expiry(tmp_path: Path) -> None:
    rig = ActionsRig(tmp_path, "quiet", options=HERMES_OPTIONS).warm()
    body = planned(rig, rig.add_stale(1))
    timeouts: List[float] = []

    class Busy:
        def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
            timeouts.append(timeout)
            return False

    rig.actions._stop_lock = Busy()  # type: ignore[assignment]
    got = rig.actions.stop_execute(body, expiry=rig.mono + 20)
    assert timeouts == [pytest.approx(20)]
    assert got["results"][0]["outcome"] == "failed" and rig.cao.deletes() == []


def test_without_an_expiry_nothing_changes(rig: ActionsRig) -> None:
    """REST (Hermes's one-machine page, Kiro Crew): no expiry, no time given to a write call."""
    spy = Spy(rig)
    rig.actions.ask("payments-fix", ASK)
    rig.actions.start(START)
    writes = [w for n, w in spy.calls if n in ("post_inbox_message", "create_session")]
    assert writes == [None, None]


def test_a_stop_whose_time_ran_out_while_it_waited_for_another_is_refused(tmp_path: Path) -> None:
    """Copilot 5065350451: 20 s left and a wait of 15 s for another stop leave no room for the
    first CAO call. The stop is refused (``409 request_expired``, no results) with nothing done,
    as one with no room before the wait: the page keeps its plan, and nothing of it is used."""
    rig = ActionsRig(tmp_path, "quiet", options=HERMES_OPTIONS).warm()
    body = planned(rig, rig.add_stale(1))

    class Waits:
        held = False

        def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
            rig.mono += 15  # another stop ran
            self.held = True
            return True

        def release(self) -> None:
            assert self.held
            self.held = False

    lock = Waits()
    rig.actions._stop_lock = lock  # type: ignore[assignment]
    e = refused(rig.actions.stop_execute, body, expiry=rig.mono + 20)
    assert expired(e) and HTTP_STATUS[e.code] == 409
    assert rig.cao.deletes() == [] and lock.held is False
    plan = rig.actions._plans[body["plan_id"]]
    assert not plan.consumed, "the refused stop used its plan"
    # the same plan, sent again in time, stops the session
    rig.actions._stop_lock = threading.Lock()  # type: ignore[assignment]
    again = rig.actions.stop_execute(body, expiry=rig.mono + 40)
    assert [r["outcome"] for r in again["results"]] == ["stopped"]
