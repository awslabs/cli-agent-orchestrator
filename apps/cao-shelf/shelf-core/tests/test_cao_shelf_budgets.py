"""The ask's check budget and the stop lock (PR #2040 review, round 4).

* 5060796714: the ask's budget for its checks runs on a monotonic clock, injected apart from the
  wall clock that dates caches and plans, so a wall clock set back cannot stretch it.
* 5060796725: the budget is checked before each helper read, and each read waits at most for the
  time left; when it runs out, nothing is sent (the same refusal as after the reads).
* 5060796581: a stop waits for the shared stop lock for a bounded time (a timeout stops nothing),
  and checks its plan's expiry again once it holds the lock, before any DELETE.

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
from cao_shelf_support import ActionsRig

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
    rig = ActionsRig(tmp_path, "busy").warm()
    real = rig.actions._writer

    def writer() -> Any:
        w = real()
        get_session = w.get_session

        def slow(name: str) -> Any:
            rig.mono += actions.ASK_CHECK_SECONDS + 1  # the checks took too long...
            rig.now -= 3600  # ...while the wall clock was set back an hour
            return get_session(name)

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
    rig = ActionsRig(tmp_path, "busy").warm()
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
    rig = ActionsRig(tmp_path, "busy").warm()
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
    rig = ActionsRig(tmp_path, "busy").warm()
    name = wide_session(rig, helpers=3)
    real = rig.actions._writer
    waits: List[Optional[float]] = []

    def writer() -> Any:
        w = real()
        get_terminal = w.get_terminal

        def slow(tid: str, **kw: Any) -> Any:
            waits.append(kw.get("read_timeout"))
            rig.mono += 10
            return get_terminal(tid, **kw)

        w.get_terminal = slow  # type: ignore[method-assign]
        return w

    rig.actions._writer = writer  # type: ignore[method-assign]
    err(rig.actions.ask, name, {"message": "status?", "conductor_id": "c0ffee00"})
    # 24 s in all: 10 (the usual wait), 10, then the 4 s left
    assert waits[:2] == [cao.READ_TIMEOUT, cao.READ_TIMEOUT]
    assert waits[2] == pytest.approx(actions.ASK_CHECK_SECONDS - 20)


def test_a_wide_session_read_in_time_is_asked(tmp_path: Path) -> None:
    rig = ActionsRig(tmp_path, "busy").warm()
    name = wide_session(rig, helpers=6)
    got = rig.actions.ask(name, {"message": "status?", "conductor_id": "c0ffee00"})
    assert got["accepted"] is True
    assert rig.cao.count("POST", "/terminals/c0ffee00" + INBOX) == 1


def test_a_read_timeout_below_the_default_reaches_the_socket(tmp_path: Path) -> None:
    rig = ActionsRig(tmp_path, "busy").warm()
    client = cao.CaoClient("http://127.0.0.1:9889", rig.opener)
    rig.opener.timeouts.clear()
    client.get_terminal("b2ce9908", read_timeout=3.5)
    client.get_terminal("b2ce9908")
    assert rig.opener.timeouts == [3.5, cao.READ_TIMEOUT]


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
    rig = ActionsRig(tmp_path, "quiet").warm()
    body = planned(rig)

    def other_stops_run() -> None:
        rig.now += actions.PLAN_TTL_SECONDS + 1

    rig.actions._stop_lock = _Lock(other_stops_run, free=True)  # type: ignore[assignment]
    e = err(rig.actions.stop_execute, body)
    assert e.code == "plan_expired"
    assert rig.cao.deletes() == [], "a plan that expired during the lock wait still deleted"
    assert rig.actions._stop_lock.held is False  # type: ignore[attr-defined]


def test_the_stop_lock_wait_is_bounded_and_a_timeout_stops_nothing(tmp_path: Path) -> None:
    rig = ActionsRig(tmp_path, "quiet").warm()
    body = planned(rig)
    lock = _Lock(lambda: None, free=False)
    rig.actions._stop_lock = lock  # type: ignore[assignment]
    got = rig.actions.stop_execute(body)
    sup.validate("actions.schema.json", got, "StopExecuteResponse")
    assert lock.timeouts == [actions.STOP_LOCK_WAIT_SECONDS], "the stop waited without a bound"
    [one] = got["results"]
    assert one["outcome"] == "failed" and one["message"].startswith("not stopped")
    assert rig.cao.deletes() == []
    # nothing of the plan was used: the same plan can be sent again once the other stop ends
    rig.actions._stop_lock = threading.Lock()  # type: ignore[assignment]
    again = rig.actions.stop_execute(body)
    assert again["results"][0]["outcome"] == "stopped"


def test_a_stop_waits_for_a_running_one_then_gives_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the real lock: a stop held by another thread makes the next one give up in time."""
    rig = ActionsRig(tmp_path, "quiet").warm()
    body = planned(rig)
    monkeypatch.setattr(actions, "STOP_LOCK_WAIT_SECONDS", 0.05)
    assert rig.actions._stop_lock.acquire()
    try:
        got = rig.actions.stop_execute(body)
    finally:
        rig.actions._stop_lock.release()
    assert got["results"][0]["outcome"] == "failed"
    assert rig.cao.deletes() == []


def test_the_stop_lock_wait_fits_in_the_pages_deadline() -> None:
    """The page's stop deadline (ui/src/rpc.ts) counts the lock wait; this is the backend's part."""
    assert actions.STOP_LOCK_WAIT_SECONDS == 30.0
