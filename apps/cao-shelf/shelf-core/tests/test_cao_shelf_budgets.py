"""The ask's check budget and the stop lock (PR #2040 review, round 4).

* 5060796714: the ask's budget for its checks runs on a monotonic clock, injected apart from the
  wall clock that dates caches and plans, so a wall clock set back cannot stretch it.
* 5060796725: the budget is checked before each helper read, and each read waits at most for the
  time left; when it runs out, nothing is sent (the same refusal as after the reads).
* 5060796581: a stop waits for the shared stop lock for a bounded time (a timeout stops nothing),
  and checks its plan's expiry again once it holds the lock, before any DELETE.
* 5063708395 (round 5): each read before the post (the session too) ends by the budget's end: an
  absolute deadline across the connect, the headers and the whole body, not only a bound on each
  socket wait. A CAO that trickles its answer cannot hold the call past it; nothing is sent.
* 5071032123, 5071389570 (rounds 24, 25): the post of an ask, and an answer's input, must start
  its send by the check deadline (``CaoClient.send_by``); only the send, its answer keeps its time.

These are shelf-core rules, so Kiro Crew's server and both Hermes doors get them.
"""

from __future__ import annotations

import threading
from datetime import timedelta
from pathlib import Path
from typing import Any, List, Optional

import cao_shelf_support as sup
import pytest
from cao_shelf import actions, cao
from cao_shelf.errors import ShelfError
from cao_shelf_support import HERMES_OPTIONS, ActionsRig

INBOX = "/inbox/messages"


def err(fn: Any, *a: Any) -> ShelfError:
    with pytest.raises(ShelfError) as exc:
        fn(*a)
    return exc.value


def wide_session(rig: ActionsRig, helpers: int) -> str:
    """A session the poller has not read yet: the ask reads each of its terminals once."""
    when = (sup.clock_of("busy") - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    rows: List[Any] = [("c0ffee00", "idle", when, None)]
    rows += [(f"{i:08x}", "idle", when, "c0ffee00") for i in range(1, helpers + 1)]
    rig.cao.add_session("wide", rows)
    return "wide"


def terminal_reads(rig: ActionsRig) -> int:
    return rig.cao.count("GET", "/terminals/")


# -------------------------------------------------------------------- 5060796714: monotonic
def test_the_ask_budget_is_monotonic_a_wall_clock_set_back_does_not_stretch_it(
    tmp_path: Path,
) -> None:
    rig = ActionsRig(tmp_path, "busy", options=HERMES_OPTIONS).warm()
    real = rig.actions._writer

    def writer() -> Any:
        w = real()
        get_session = w.get_session

        def slow(name: str, **kw: Any) -> Any:
            rig.mono += actions.ASK_CHECK_SECONDS + 1  # the checks took too long...
            rig.now -= 3600  # ...while the wall clock was set back an hour
            return get_session(name, **kw)

        w.get_session = slow  # type: ignore[method-assign]
        return w

    rig.actions._writer = writer  # type: ignore[method-assign]
    ask = {"message": "status?", "conductor_id": "b2ce9908"}
    e = err(rig.actions.ask, "payments-fix", ask)
    assert (
        e.code == "cao_timeout" and e.not_sent is True
    ), "a wall clock set back gave the ask more time"
    assert rig.cao.count("POST", "/terminals/b2ce9908" + INBOX) == 0


def test_the_wall_clock_alone_does_not_end_the_budget(tmp_path: Path) -> None:
    """A wall clock that jumps ahead is not time spent: the ask is still sent."""
    rig = ActionsRig(tmp_path, "busy", options=HERMES_OPTIONS).warm()
    rig.now += 3600
    got = rig.actions.ask("payments-fix", {"message": "status?", "conductor_id": "b2ce9908"})
    assert got["accepted"] is True


def test_actions_default_to_the_monotonic_clock() -> None:
    import inspect
    import time

    default = inspect.signature(actions.Actions.__init__).parameters["monotonic"].default
    assert default is time.monotonic


# -------------------------------------------------------- 5060796725: between helper reads
def test_the_budget_is_checked_between_helper_reads(tmp_path: Path) -> None:
    rig = ActionsRig(tmp_path, "busy", options=HERMES_OPTIONS).warm()
    name = wide_session(rig, helpers=6)
    real = rig.actions._writer

    def writer() -> Any:
        w = real()
        get_terminal = w.get_terminal

        def slow(tid: str, **kw: Any) -> Any:
            rig.mono += 7  # each helper read takes 7 s
            return get_terminal(tid, **kw)

        w.get_terminal = slow  # type: ignore[method-assign]
        return w

    rig.actions._writer = writer  # type: ignore[method-assign]
    before = terminal_reads(rig)
    e = err(rig.actions.ask, name, {"message": "status?", "conductor_id": "c0ffee00"})
    assert e.code == "cao_timeout" and e.not_sent is True
    assert "nothing was sent" in e.message
    # 7, 14, 21, 28 s: the fifth read is not made once the budget (24 s) is spent
    assert terminal_reads(rig) - before == 4, "the ask kept reading after its budget"
    assert rig.cao.count("POST", "/terminals/c0ffee00" + INBOX) == 0


def test_each_helper_read_waits_at_most_for_the_time_left(tmp_path: Path) -> None:
    rig = ActionsRig(tmp_path, "busy", options=HERMES_OPTIONS).warm()
    name = wide_session(rig, helpers=3)
    real = rig.actions._writer
    waits: List[Optional[float]] = []

    def writer() -> Any:
        w = real()
        get_terminal = w.get_terminal

        def slow(tid: str, **kw: Any) -> Any:
            waits.append(kw.get("within"))
            rig.mono += 10
            return get_terminal(tid, **kw)

        w.get_terminal = slow  # type: ignore[method-assign]
        return w

    rig.actions._writer = writer  # type: ignore[method-assign]
    err(rig.actions.ask, name, {"message": "status?", "conductor_id": "c0ffee00"})
    # each read must end within the time left of the 24 s: 24, 14, then 4
    assert waits == pytest.approx(
        [actions.ASK_CHECK_SECONDS, actions.ASK_CHECK_SECONDS - 10, actions.ASK_CHECK_SECONDS - 20]
    )


def test_a_wide_session_read_in_time_is_asked(tmp_path: Path) -> None:
    rig = ActionsRig(tmp_path, "busy", options=HERMES_OPTIONS).warm()
    name = wide_session(rig, helpers=6)
    got = rig.actions.ask(name, {"message": "status?", "conductor_id": "c0ffee00"})
    assert got["accepted"] is True
    assert rig.cao.count("POST", "/terminals/c0ffee00" + INBOX) == 1


def test_a_read_timeout_below_the_default_reaches_the_socket(tmp_path: Path) -> None:
    rig = ActionsRig(tmp_path, "busy", options=HERMES_OPTIONS).warm()
    client = cao.CaoClient("http://127.0.0.1:9889", rig.opener)
    rig.opener.timeouts.clear()
    client.get_terminal("b2ce9908", read_timeout=3.5)
    client.get_terminal("b2ce9908")
    assert rig.opener.timeouts == [3.5, cao.READ_TIMEOUT]


# --------------------------------------- Copilot 5071032123: the check deadline goes to the post
ASK = {"message": "status?", "conductor_id": "b2ce9908"}
POST = "/terminals/b2ce9908" + INBOX


def _paused_post(rig: ActionsRig, seconds: float) -> List[Any]:
    """The ask's post waits ``seconds`` after the last check of the budget, before its send (a
    thread descheduled there). Returns each post's ``within``."""
    real = rig.actions._writer
    withins: List[Any] = []

    def writer() -> Any:
        w = real()
        post = w.post_inbox_message

        def paused(*a: Any, **kw: Any) -> Any:
            withins.append(kw.get("within"))
            rig.mono += seconds
            return post(*a, **kw)

        w.post_inbox_message = paused  # type: ignore[method-assign]
        return w

    rig.actions._writer = writer  # type: ignore[method-assign]
    return withins


def test_a_pause_past_the_check_deadline_before_the_post_sends_nothing_on_rest(
    tmp_path: Path,
) -> None:
    """Hermes REST (no expiry): the 24 s deadline is checked just before the post, and a pause
    after that check that takes the ask past it ends at the send: nothing is posted, and the
    refusal is the ask's own late text (not sent)."""
    rig = ActionsRig(tmp_path, "busy", options=HERMES_OPTIONS).warm()
    _paused_post(rig, actions.ASK_CHECK_SECONDS + 1)
    e = err(rig.actions.ask, "payments-fix", ASK)
    assert (e.code, e.message, e.not_sent) == ("cao_timeout", actions.ASK_LATE_MESSAGE, True)
    assert rig.cao.count("POST", POST) == 0, "the ask was posted after its check deadline"


def test_a_post_in_time_keeps_its_answer_budget_and_its_delivery_read(tmp_path: Path) -> None:
    """The deadline bounds only the start of the post. Its answer keeps the time it had (REST:
    no bound, the socket's own wait), and the delivery read after it is not cut by the deadline."""
    rig = ActionsRig(tmp_path, "busy", options=HERMES_OPTIONS).warm()
    withins = _paused_post(rig, actions.ASK_CHECK_SECONDS - 1)
    rig.opener.timeouts.clear()
    real = rig.actions._writer

    def writer() -> Any:
        w = real()
        post = w.post_inbox_message

        def slow(*a: Any, **kw: Any) -> Any:
            got = post(*a, **kw)
            rig.mono += 5  # CAO answered the post 5 s later: past the check deadline
            return got

        w.post_inbox_message = slow  # type: ignore[method-assign]
        return w

    rig.actions._writer = writer  # type: ignore[method-assign]
    got = rig.actions.ask("payments-fix", ASK)
    assert got["accepted"] is True and got["delivery"] != "unknown"
    assert withins == [None], "the post was given a budget on REST"
    assert rig.opener.timeouts[-2:] == [cao.READ_TIMEOUT, cao.READ_TIMEOUT]
    assert rig.cao.count("POST", POST) == 1


@pytest.mark.parametrize("earlier", ["deadline", "expiry", "expiry, both passed"])
def test_the_post_starts_by_the_earlier_of_the_deadline_and_the_expiry(
    tmp_path: Path, earlier: str
) -> None:
    """RPC (an expiry too): the post's send is cut at the earlier of the two, and the refusal is
    that one's (the late text, or ``request_expired``); its answer budget is the expiry's room."""
    from cao_shelf.errors import REQUEST_EXPIRED_MESSAGE

    rig = ActionsRig(tmp_path, "busy", options=HERMES_OPTIONS).warm()
    expired = ("request_expired", REQUEST_EXPIRED_MESSAGE)
    if earlier == "deadline":
        expiry = rig.mono + actions.ASK_CHECK_SECONDS + 3 * actions.CALL_SECONDS
        pause, want = actions.ASK_CHECK_SECONDS + 1, ("cao_timeout", actions.ASK_LATE_MESSAGE)
    elif earlier == "expiry":
        expiry = rig.mono + actions.CALL_SECONDS + 1
        pause, want = actions.CALL_SECONDS + 2, expired
    else:
        expiry = rig.mono + actions.CALL_SECONDS + 1
        pause, want = actions.ASK_CHECK_SECONDS + 1, expired
    withins = _paused_post(rig, pause)
    e = err(lambda: rig.actions.ask("payments-fix", ASK, expiry=expiry))
    assert (e.code, e.message, e.not_sent) == (*want, True)
    assert rig.cao.count("POST", POST) == 0, f"the ask was posted after its {earlier}"
    assert withins[0] == pytest.approx(expiry - rig.mono + pause), "the answer budget changed"


def test_without_the_option_the_post_has_no_deadline(tmp_path: Path) -> None:
    """Kiro Crew (default ``HostOptions``): no check deadline, no cutoff: the paused ask is posted,
    as on ``main``."""
    rig = ActionsRig(tmp_path, "busy").warm()
    sent: List[Any] = []
    real = rig.actions._writer

    def writer() -> Any:
        w = real()
        sent.append(w)
        return w

    rig.actions._writer = writer  # type: ignore[method-assign]
    _paused_post(rig, actions.ASK_CHECK_SECONDS + 60)
    assert rig.actions.ask("payments-fix", ASK)["accepted"] is True
    assert rig.cao.count("POST", POST) == 1
    assert all(w.send_by is None and w.end is None for w in sent)


class _Answers:
    """A loopback CAO that reads one request, waits ``delay`` s, then answers the inbox post."""

    def __init__(self, delay: float) -> None:
        import socket as _socket

        self.delay, self.got = delay, b""
        self.done = threading.Event()
        self.sock = _socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(4)
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}"
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        import time as _time

        try:
            conn, _ = self.sock.accept()
        except OSError:
            return
        with conn:
            conn.settimeout(5)
            try:
                while b"\r\n\r\n" not in self.got:
                    chunk = conn.recv(4096)
                    if not chunk:
                        return  # the client closed: nothing more comes
                    self.got += chunk
                _time.sleep(self.delay)
                body = b'{"message_id": 7}'
                head = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                conn.sendall(head + b"Content-Length: %d\r\n\r\n" % len(body) + body)
            except OSError:
                pass
            finally:
                self.done.set()

    def close(self) -> None:
        self.sock.close()


def test_the_send_cutoff_does_not_shorten_the_wait_for_the_answer() -> None:
    """Over a real socket with a send cutoff and no end (Hermes REST): the post starts 0.2 s
    before the cutoff, and CAO answers 0.6 s later. The answer is read: the send's short wait is
    not left on the socket for the receive."""
    srv = _Answers(delay=0.6)
    writer = actions.CaoWriter(srv.url, loopback_numbers=True)
    writer.monotonic, writer.send_by = (lambda: 100.0), 100.2
    try:
        assert writer.post_inbox_message("b2ce9908", "cao-shelf", "status?") == 7
        assert srv.got.startswith(b"POST /terminals/b2ce9908/inbox/messages?")
    finally:
        srv.close()


def test_a_pause_after_the_connect_past_the_send_cutoff_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cutoff is checked after the connect too, before any byte: a connect that ends after it
    sends nothing (``request_expired``, not sent), with no end set."""
    srv = _Answers(delay=0)
    now = [100.0]
    writer = actions.CaoWriter(srv.url, loopback_numbers=True)
    writer.monotonic, writer.send_by = (lambda: now[0]), 105.0
    real = cao._NumberedConnection.connect

    def then_pause(self: Any) -> None:
        real(self)
        now[0] += 10

    monkeypatch.setattr(cao._NumberedConnection, "connect", then_pause)
    try:
        e = err(writer.post_inbox_message, "b2ce9908", "cao-shelf", "status?")
        assert e.code == "request_expired" and e.not_sent
        assert srv.done.wait(5), "the client did not close its connection"
        assert srv.got == b"", f"CAO was sent {srv.got[:40]!r} after the cutoff"
    finally:
        srv.close()


# ----------------------------------------------------------------------- 5060796581: stops
class _Lock:
    """Stands in for ``Actions._stop_lock``: ``wait`` runs while the caller waits for it; it is
    taken when ``free`` is true."""

    def __init__(self, wait: Any, free: bool) -> None:
        self.wait = wait
        self.free = free
        self.timeouts: List[float] = []
        self.held = False

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        self.timeouts.append(timeout)
        self.wait()
        self.held = self.free
        return self.free

    def release(self) -> None:
        assert self.held
        self.held = False

    def __enter__(self) -> "_Lock":
        self.acquire()
        return self

    def __exit__(self, *a: Any) -> None:
        self.release()


def planned(rig: ActionsRig, name: str = "old-0") -> Any:
    rig.add_stale(1)
    rig.poller.tick()
    plan = rig.actions.stop_plan({"scope": "named", "sessions": [name]})
    item = {"name": name, "last_active": plan["sessions"][0]["last_active"]}
    return {"plan_id": plan["plan_id"], "sessions": [item]}


def test_a_plan_that_expires_while_the_stop_waits_for_the_lock_stops_nothing(
    tmp_path: Path,
) -> None:
    rig = ActionsRig(tmp_path, "quiet", options=HERMES_OPTIONS).warm()
    body = planned(rig)

    def other_stops_run() -> None:
        rig.now += actions.PLAN_TTL_SECONDS + 1

    rig.actions._stop_lock = _Lock(other_stops_run, free=True)  # type: ignore[assignment]
    e = err(rig.actions.stop_execute, body)
    assert e.code == "plan_expired"
    assert rig.cao.deletes() == [], "a plan that expired during the lock wait still deleted"
    assert rig.actions._stop_lock.held is False  # type: ignore[attr-defined]


def test_the_stop_lock_wait_is_bounded_and_a_timeout_stops_nothing(tmp_path: Path) -> None:
    rig = ActionsRig(tmp_path, "quiet", options=HERMES_OPTIONS).warm()
    body = planned(rig)
    lock = _Lock(lambda: None, free=False)
    rig.actions._stop_lock = lock  # type: ignore[assignment]
    got = rig.actions.stop_execute(body)
    sup.validate_hermes("actions.schema.json", got, "StopExecuteResponse")
    assert lock.timeouts == [actions.STOP_LOCK_WAIT_SECONDS], "the stop waited without a bound"
    [one] = got["results"]
    assert one["outcome"] == "failed" and one["message"].startswith("not stopped")
    # the lock is this backend's (one Actions per data folder, so per Hermes profile): the text
    # says so, a stop on another profile of the machine does not wait (pr-review F2 at bfaeb3cd)
    assert "another stop on this profile" in one["message"], one["message"]
    assert rig.cao.deletes() == []
    # nothing of the plan was used: the same plan can be sent again once the other stop ends
    rig.actions._stop_lock = threading.Lock()  # type: ignore[assignment]
    again = rig.actions.stop_execute(body)
    assert again["results"][0]["outcome"] == "stopped"


def test_a_stop_waits_for_a_running_one_then_gives_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the real lock: a stop held by another thread makes the next one give up in time."""
    rig = ActionsRig(tmp_path, "quiet", options=HERMES_OPTIONS).warm()
    body = planned(rig)
    monkeypatch.setattr(actions, "STOP_LOCK_WAIT_SECONDS", 0.05)
    assert rig.actions._stop_lock.acquire()
    try:
        got = rig.actions.stop_execute(body)
    finally:
        rig.actions._stop_lock.release()
    assert got["results"][0]["outcome"] == "failed"
    assert rig.cao.deletes() == []


def test_without_the_option_a_stop_waits_for_the_other_without_a_bound(tmp_path: Path) -> None:
    """Kiro Crew's server (no ``write_bounds``): the stop waits as long as the other stop takes,
    and its plan is not checked again after the wait, as it always was."""
    rig = ActionsRig(tmp_path, "quiet").warm()
    body = planned(rig)

    def other_stops_run() -> None:
        rig.now += actions.PLAN_TTL_SECONDS + 1

    lock = _Lock(other_stops_run, free=True)
    rig.actions._stop_lock = lock  # type: ignore[assignment]
    got = rig.actions.stop_execute(body)
    assert lock.timeouts == [-1], "the stop's wait had a bound"
    assert got["results"][0]["outcome"] == "stopped"
    assert lock.held is False


def test_the_stop_lock_wait_fits_in_the_pages_deadline() -> None:
    """The page's stop deadline (ui/src/rpc.ts) counts the lock wait; this is the backend's part."""
    assert actions.STOP_LOCK_WAIT_SECONDS == 30.0


# ------------------------------------------- 5063708395: an absolute deadline for each read
class _Trickle:
    """A loopback CAO that answers each GET at once, but sends the answer to ``slow`` (a path) one
    byte every ``gap`` seconds: no socket wait is long, the whole answer is. ``part`` is
    ``"headers"`` (the status line and headers trickle) or ``"body"`` (they come at once, then the
    body trickles). It records each request line; it never answers a POST."""

    def __init__(
        self, slow: str, part: str, gap: float = 0.05, stall_after: Optional[int] = None
    ) -> None:
        import json as _json
        import socket as _socket

        self.slow, self.part, self.gap, self.stall_after = slow, part, gap, stall_after
        self.lines: List[str] = []
        self.answers = {
            "/sessions/cao-trickle": _json.dumps(
                {"name": "cao-trickle", "terminals": [{"id": "c0ffee00", "status": "idle"}]}
            ).encode(),
            "/terminals/c0ffee00": _json.dumps({"id": "c0ffee00", "caller_id": None}).encode(),
        }
        self.sock = _socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}"
        self.done = threading.Event()
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        import time as _time

        while not self.done.is_set():
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with conn:
                data = b""
                while b"\r\n\r\n" not in data:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                line = data.split(b"\r\n", 1)[0].decode()
                self.lines.append(line)
                method, path = line.split(" ")[:2]
                if method != "GET":
                    continue
                body = self.answers.get(path, b"{}")
                head = (
                    f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
                ).encode()
                try:
                    if path != self.slow:
                        conn.sendall(head + body)
                        continue
                    if self.part == "body":
                        conn.sendall(head)
                        rest = body
                    else:
                        rest = head + body
                    for i in range(len(rest)):
                        if self.done.is_set():
                            return
                        if self.stall_after is not None and i >= self.stall_after:
                            self.done.wait()  # CAO stops sending, and keeps the connection
                            return
                        conn.sendall(rest[i : i + 1])
                        _time.sleep(self.gap)
                except OSError:
                    continue

    def close(self) -> None:
        self.done.set()
        self.sock.close()


def test_a_read_given_a_time_ends_by_it_while_cao_trickles_its_headers() -> None:
    import time as _time

    srv = _Trickle("/sessions/cao-trickle", "headers")
    try:
        client = cao.CaoClient(srv.url, loopback_numbers=True)
        started = _time.monotonic()
        with pytest.raises(ShelfError) as exc:
            client.get_session("cao-trickle", within=0.6)
        took = _time.monotonic() - started
        assert exc.value.code == "cao_timeout"
        assert took < 1.5, f"the read went on for {took:.1f} s past its 0.6 s"
    finally:
        srv.close()


def test_a_read_that_stalls_near_its_end_ends_by_it_not_one_socket_wait_later() -> None:
    """Each receive waits at most until the end: CAO sends for 0.6 s, then nothing; the read ends
    at its 1 s, not a whole socket wait (here 1 s) after the last byte."""
    import time as _time

    srv = _Trickle("/sessions/cao-trickle", "headers", gap=0.05, stall_after=12)
    try:
        client = cao.CaoClient(srv.url, loopback_numbers=True)
        started = _time.monotonic()
        with pytest.raises(ShelfError) as exc:
            client.get_session("cao-trickle", within=1.0)
        took = _time.monotonic() - started
        assert exc.value.code == "cao_timeout"
        assert took < 1.35, f"the read went on for {took:.2f} s past its 1 s"
    finally:
        srv.close()


@pytest.mark.parametrize(
    ("slow", "part"),
    [
        ("/sessions/cao-trickle", "headers"),
        ("/sessions/cao-trickle", "body"),
        ("/terminals/c0ffee00", "headers"),
        ("/terminals/c0ffee00", "body"),
    ],
)
def test_an_ask_whose_read_trickles_ends_with_its_budget_and_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slow: str, part: str
) -> None:
    """The ask over real sockets: each read before the post ends by the end of the budget, however
    CAO sends its answer, and the ask then refuses as when its checks take too long."""
    import time as _time

    from cao_shelf.ledger import Ledger
    from cao_shelf.poller import Poller

    monkeypatch.setattr(actions, "ASK_CHECK_SECONDS", 0.8)
    srv = _Trickle(slow, part)
    try:
        settings = dict(sup.DEFAULTS, cao_url=srv.url)
        poller = Poller(
            lambda url, obs: cao.CaoClient(url, observer=obs, loopback_numbers=True),
            lambda: settings,
            Ledger(tmp_path / "ledger.json", enabled=False),
            options=HERMES_OPTIONS,
        )
        acts = actions.Actions(
            poller,
            lambda: settings,
            lambda url, obs: actions.CaoWriter(url, observer=obs, loopback_numbers=True),
            options=HERMES_OPTIONS,
        )
        started = _time.monotonic()
        e = err(acts.ask, "trickle", {"message": "status?", "conductor_id": "c0ffee00"})
        took = _time.monotonic() - started
        assert took < 1.8, f"the ask's reads went on for {took:.1f} s past its 0.8 s budget"
        assert e.code == "cao_timeout" and e.not_sent is True
        assert "nothing was sent" in e.message
        assert not [line for line in srv.lines if line.startswith("POST")], "the ask was posted"
    finally:
        srv.close()


def test_a_read_with_no_time_left_is_not_made() -> None:
    srv = _Trickle("/none", "headers")
    try:
        with pytest.raises(ShelfError) as exc:
            cao.CaoClient(srv.url, loopback_numbers=True).get_terminal("c0ffee00", within=0)
        assert exc.value.code == "cao_timeout"
        assert srv.lines == []
    finally:
        srv.close()


# ------------------------------------------- 5064086856: an answer's checks within a budget
WAITING = "b94da5c6"  # the tester in payments-fix, waiting_user_answer on the busy day


def answer_body(rig: ActionsRig) -> Any:
    token = rig.actions.prompt(WAITING)["prompt_token"]
    return {"answer": "y", "expect_status": "waiting_user_answer", "prompt_token": token}


def _held(rig: ActionsRig) -> "tuple[threading.Event, threading.Event, threading.Thread]":
    """Another answer to WAITING that holds the terminal's answer lock until ``release`` is set."""
    holding, release = threading.Event(), threading.Event()

    def other() -> None:
        with rig.actions._answer_lock(WAITING):
            holding.set()
            release.wait(10)

    t = threading.Thread(target=other)
    t.start()
    assert holding.wait(10)
    return holding, release, t


def test_an_answer_with_a_budget_waits_for_another_answer_only_that_long(tmp_path: Path) -> None:
    rig = ActionsRig(tmp_path, "busy", options=HERMES_OPTIONS).warm()
    body = answer_body(rig)
    _, release, other = _held(rig)
    try:
        e = err(lambda: rig.actions.answer(WAITING, body, within=0.05))
    finally:
        release.set()
        other.join(10)
    assert e.code == "cao_timeout" and e.not_sent, (e.code, e.message)
    assert e.message == actions.ANSWER_LATE_MESSAGE
    assert rig.cao.writes() == [], "an answer whose budget ended before its checks typed"
    # nothing was typed, and the prompt is not counted as answered: the same answer goes through
    assert rig.actions.answer(WAITING, body, within=actions.ANSWER_CHECK_SECONDS)["delivered"]


def test_an_answer_whose_budget_ends_during_its_checks_types_nothing(tmp_path: Path) -> None:
    rig = ActionsRig(tmp_path, "busy", options=HERMES_OPTIONS).warm()
    body = answer_body(rig)
    real = rig.actions._writer
    seen: List[Any] = []

    def writer() -> Any:
        w = real()
        get_terminal, get_output = w.get_terminal, w.get_output

        def slow_terminal(tid: str, **kw: Any) -> Any:
            seen.append(("terminal", kw.get("within")))
            got = get_terminal(tid, **kw)
            rig.mono += actions.ANSWER_CHECK_SECONDS  # the read took the whole budget
            return got

        def output(tid: str, mode: str = "full", **kw: Any) -> Any:
            seen.append(("output", kw.get("within")))
            return get_output(tid, mode, **kw)

        w.get_terminal, w.get_output = slow_terminal, output
        return w

    rig.actions._writer = writer  # type: ignore[method-assign]
    e = err(lambda: rig.actions.answer(WAITING, body, within=actions.ANSWER_CHECK_SECONDS))
    assert e.code == "cao_timeout" and e.not_sent and e.message == actions.ANSWER_LATE_MESSAGE
    assert seen == [("terminal", actions.ANSWER_CHECK_SECONDS)], "a read was made with no time"
    assert rig.cao.writes() == []


def test_an_answer_whose_budget_ends_during_its_last_read_types_nothing(tmp_path: Path) -> None:
    rig = ActionsRig(tmp_path, "busy", options=HERMES_OPTIONS).warm()
    body = answer_body(rig)
    real = rig.actions._writer

    def writer() -> Any:
        w = real()
        get_output = w.get_output

        def slow_output(tid: str, mode: str = "full", **kw: Any) -> Any:
            got = get_output(tid, mode, **kw)
            rig.mono += actions.ANSWER_CHECK_SECONDS
            return got

        w.get_output = slow_output
        return w

    rig.actions._writer = writer  # type: ignore[method-assign]
    e = err(lambda: rig.actions.answer(WAITING, body, within=actions.ANSWER_CHECK_SECONDS))
    assert e.code == "cao_timeout" and e.not_sent and e.message == actions.ANSWER_LATE_MESSAGE
    assert rig.cao.writes() == []


def test_each_check_of_an_answer_with_a_budget_ends_by_it(tmp_path: Path) -> None:
    rig = ActionsRig(tmp_path, "busy", options=HERMES_OPTIONS).warm()
    body = answer_body(rig)
    real = rig.actions._writer
    seen: List[Any] = []

    def writer() -> Any:
        w = real()
        get_terminal, get_output = w.get_terminal, w.get_output

        def terminal(tid: str, **kw: Any) -> Any:
            seen.append(("terminal", kw.get("within")))
            rig.mono += 1
            return get_terminal(tid, **kw)

        def output(tid: str, mode: str = "full", **kw: Any) -> Any:
            seen.append(("output", kw.get("within")))
            return get_output(tid, mode, **kw)

        w.get_terminal, w.get_output = terminal, output
        return w

    rig.actions._writer = writer  # type: ignore[method-assign]
    assert rig.actions.answer(WAITING, body, within=actions.ANSWER_CHECK_SECONDS)["delivered"]
    budget = actions.ANSWER_CHECK_SECONDS
    assert seen == [("terminal", budget), ("output", budget - 1)]


def test_an_answer_without_a_budget_waits_for_another_answer_as_before(tmp_path: Path) -> None:
    """REST and Kiro Crew: no deadline, so the answer waits for the lock and is then typed."""
    rig = ActionsRig(tmp_path, "busy", options=HERMES_OPTIONS).warm()
    body = answer_body(rig)
    _, release, other = _held(rig)
    threading.Timer(0.2, release.set).start()
    try:
        assert rig.actions.answer(WAITING, body)["delivered"]
    finally:
        release.set()
        other.join(10)
    assert len(rig.cao.writes()) == 1


def test_the_answer_budget_fits_in_the_pages_deadline() -> None:
    """The page's answer deadline (ui/src/rpc.ts) is this budget, the input and a margin."""
    assert actions.ANSWER_CHECK_SECONDS == 24.0


# ------------------------------------ Copilot 5071389570: the answer's deadline goes to the input
def _paused_input(rig: ActionsRig, seconds: float) -> List[Any]:
    """The answer's input waits ``seconds`` after its last check, before its send (a thread
    descheduled there). Returns each input's ``within``."""
    real = rig.actions._writer
    withins: List[Any] = []

    def writer() -> Any:
        w = real()
        post = w.post_input

        def paused(*a: Any, **kw: Any) -> Any:
            withins.append(kw.get("within"))
            rig.mono += seconds
            return post(*a, **kw)

        w.post_input = paused  # type: ignore[method-assign]
        return w

    rig.actions._writer = writer  # type: ignore[method-assign]
    return withins


def test_a_pause_past_the_answer_deadline_before_the_input_types_nothing(tmp_path: Path) -> None:
    """A deadline and no expiry: the checks end in time, and a pause after the last check takes
    the answer past the deadline: nothing is typed, the refusal is the answer's late text (not
    sent), and the prompt is not counted as answered."""
    rig = ActionsRig(tmp_path, "busy", options=HERMES_OPTIONS).warm()
    body = answer_body(rig)
    _paused_input(rig, actions.ANSWER_CHECK_SECONDS + 1)
    e = err(lambda: rig.actions.answer(WAITING, body, within=actions.ANSWER_CHECK_SECONDS))
    assert (e.code, e.message, e.not_sent) == ("cao_timeout", actions.ANSWER_LATE_MESSAGE, True)
    assert rig.cao.writes() == [], "the answer was typed after its check deadline"
    assert not rig.actions._recently_answered(WAITING, body["prompt_token"], rig.actions._clock())


def test_an_input_in_time_keeps_its_answer_wait(tmp_path: Path) -> None:
    """The deadline bounds only the start of the input: CAO's answer may come after it (no
    expiry: no bound, the socket's own wait), and the cutoff is cleared after the input."""
    rig = ActionsRig(tmp_path, "busy", options=HERMES_OPTIONS).warm()
    body = answer_body(rig)
    withins = _paused_input(rig, actions.ANSWER_CHECK_SECONDS - 1)
    rig.opener.timeouts.clear()
    real = rig.actions._writer
    used: List[Any] = []

    def writer() -> Any:
        w = real()
        used.append(w)
        post = w.post_input

        def slow(*a: Any, **kw: Any) -> Any:
            got = post(*a, **kw)
            rig.mono += 5  # CAO answered the input 5 s later: past the check deadline
            return got

        w.post_input = slow  # type: ignore[method-assign]
        return w

    rig.actions._writer = writer  # type: ignore[method-assign]
    got = rig.actions.answer(WAITING, body, within=actions.ANSWER_CHECK_SECONDS)
    assert got["delivered"] is True
    assert withins == [None], "the input was given a budget without an expiry"
    assert rig.opener.timeouts[-1] == cao.READ_TIMEOUT
    assert len(rig.cao.writes()) == 1
    assert [w.send_by for w in used] == [None], "the cutoff was left on the writer"


@pytest.mark.parametrize("earlier", ["deadline", "expiry", "expiry, both passed"])
def test_the_input_starts_by_the_earlier_of_the_deadline_and_the_expiry(
    tmp_path: Path, earlier: str
) -> None:
    """RPC (both bounds): the input's send is cut at the earlier of the two, and the refusal is
    that one's (the late text, or ``request_expired``); its answer budget is the expiry's room."""
    from cao_shelf.errors import REQUEST_EXPIRED_MESSAGE

    rig = ActionsRig(tmp_path, "busy", options=HERMES_OPTIONS).warm()
    body = answer_body(rig)
    expired = ("request_expired", REQUEST_EXPIRED_MESSAGE)
    if earlier == "deadline":
        expiry = rig.mono + actions.ANSWER_CHECK_SECONDS + 3 * actions.CALL_SECONDS
        pause, want = actions.ANSWER_CHECK_SECONDS + 1, ("cao_timeout", actions.ANSWER_LATE_MESSAGE)
    elif earlier == "expiry":
        expiry = rig.mono + actions.CALL_SECONDS + 1
        pause, want = actions.CALL_SECONDS + 2, expired
    else:
        expiry = rig.mono + actions.CALL_SECONDS + 1
        pause, want = actions.ANSWER_CHECK_SECONDS + 1, expired
    withins = _paused_input(rig, pause)
    within = actions.ANSWER_CHECK_SECONDS
    e = err(lambda: rig.actions.answer(WAITING, body, within=within, expiry=expiry))
    assert (e.code, e.message, e.not_sent) == (*want, True)
    assert rig.cao.writes() == [], f"the answer was typed after its {earlier}"
    assert withins[0] == pytest.approx(expiry - rig.mono + pause), "the answer budget changed"


def test_a_timeout_after_part_of_the_input_is_not_known(tmp_path: Path) -> None:
    """Past the deadline after the send began (CAO may have part of it): not the late text but
    ``result_unknown``, and the prompt counts as answered."""
    rig = ActionsRig(tmp_path, "busy", options=HERMES_OPTIONS).warm()
    body = answer_body(rig)
    real = rig.actions._writer

    def writer() -> Any:
        w = real()

        def partly(*a: Any, **kw: Any) -> Any:
            rig.mono += actions.ANSWER_CHECK_SECONDS + 1
            raise ShelfError("cao_timeout", "CAO did not answer in time")

        w.post_input = partly  # type: ignore[method-assign]
        return w

    rig.actions._writer = writer  # type: ignore[method-assign]
    e = err(lambda: rig.actions.answer(WAITING, body, within=actions.ANSWER_CHECK_SECONDS))
    assert (e.code, e.message) == ("result_unknown", actions.ANSWER_UNKNOWN_MESSAGE)
    assert rig.actions._recently_answered(WAITING, body["prompt_token"], rig.actions._clock())


def test_without_a_deadline_the_input_has_no_cutoff(tmp_path: Path) -> None:
    """REST and Kiro Crew (default ``HostOptions``): no deadline, no cutoff: the paused answer is
    typed, as on ``main``."""
    rig = ActionsRig(tmp_path, "busy").warm()
    body = answer_body(rig)
    used: List[Any] = []
    real = rig.actions._writer

    def writer() -> Any:
        w = real()
        used.append(w)
        return w

    rig.actions._writer = writer  # type: ignore[method-assign]
    _paused_input(rig, actions.ANSWER_CHECK_SECONDS + 60)
    assert rig.actions.answer(WAITING, body)["delivered"] is True
    assert len(rig.cao.writes()) == 1
    assert all(w.send_by is None and w.end is None for w in used)
