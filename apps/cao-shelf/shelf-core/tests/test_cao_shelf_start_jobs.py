"""Starts on a worker thread (host option ``start_jobs``; pr-review F1 on 24d821ff).

The Hermes gateway runs one connection's calls one after another, so its RPC Start answers at once
and the page reads the result by key. These pin the table: a Start sent again with its key joins
the one that runs, the table is bounded in size and time, a key it does not hold is
``result_unknown``, and forgetting it cancels nothing.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List

import pytest
from cao_shelf.errors import START_UNKNOWN_MESSAGE, ShelfError
from cao_shelf.options import HostOptions
from cao_shelf.start_jobs import (
    KEY_REUSED_MESSAGE,
    TOO_MANY_JOBS_MESSAGE,
    StartJobs,
)
from cao_shelf_support import HERMES_OPTIONS, ActionsRig

KEY = "k" * 16


class _Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def _final(jobs: StartJobs, key: str = KEY) -> Dict[str, Any]:
    deadline = time.monotonic() + 10
    while (got := jobs.result(key))["state"] == "running":
        assert time.monotonic() < deadline
        time.sleep(0.01)
    return got


def _held(
    answer: Dict[str, Any],
) -> tuple[threading.Event, Callable[[], Dict[str, Any]], List[int]]:
    """A Start that runs until the test opens the gate, counting its runs."""
    gate = threading.Event()
    runs: List[int] = []

    def run() -> Dict[str, Any]:
        runs.append(1)
        gate.wait(10)
        return answer

    return gate, run, runs


def test_a_start_answers_running_at_once_and_its_result_by_key() -> None:
    jobs = StartJobs(_Clock())
    gate, run, runs = _held({"session": "x", "conductor_id": "c1"})
    assert jobs.begin(KEY, {"a": 1}, run) == {"state": "running", "idempotency_key": KEY}
    assert jobs.result(KEY) == {"state": "running", "idempotency_key": KEY}
    gate.set()
    assert _final(jobs) == {"state": "done", "result": {"session": "x", "conductor_id": "c1"}}
    assert runs == [1]


def test_the_same_start_again_while_it_runs_joins_it() -> None:
    jobs = StartJobs(_Clock())
    gate, run, runs = _held({"session": "x"})
    jobs.begin(KEY, {"a": 1}, run)
    assert jobs.begin(KEY, {"a": 1}, run)["state"] == "running"
    with pytest.raises(ShelfError) as exc:
        jobs.begin(KEY, {"a": 2}, run)  # the key with other values
    assert exc.value.code == "invalid_request" and exc.value.message == KEY_REUSED_MESSAGE
    gate.set()
    _final(jobs)
    assert runs == [1]


def test_a_finished_start_does_not_stop_a_new_one_with_its_key() -> None:
    jobs = StartJobs(_Clock())
    jobs.begin(KEY, {"a": 1}, lambda: {"n": 1})
    assert _final(jobs)["result"] == {"n": 1}
    jobs.begin(KEY, {"a": 2}, lambda: {"n": 2})
    assert _final(jobs)["result"] == {"n": 2}


def test_a_refusal_is_failed_with_the_status_and_envelope() -> None:
    jobs = StartJobs(_Clock())

    def refused() -> Dict[str, Any]:
        raise ShelfError("cao_error", "no", detail={"reason": "name_taken"})

    jobs.begin(KEY, {}, refused)
    assert _final(jobs) == {
        "state": "failed",
        "failure": {
            "status": 502,
            "error": {
                "code": "cao_error",
                "message": "no",
                "retryable": False,
                "detail": {"reason": "name_taken"},
            },
        },
    }


def test_an_unexpected_error_is_internal_and_logged(caplog: pytest.LogCaptureFixture) -> None:
    jobs = StartJobs(_Clock())

    def broken() -> Dict[str, Any]:
        raise RuntimeError("secret text")

    jobs.begin(KEY, {}, broken)
    got = _final(jobs)
    assert got["failure"]["status"] == 500
    assert got["failure"]["error"]["code"] == "internal"
    assert "RuntimeError" in caplog.text and "secret text" not in caplog.text


def test_a_key_the_table_does_not_hold_is_result_unknown() -> None:
    got = StartJobs(_Clock()).result(KEY)
    assert got["state"] == "failed"
    assert got["failure"]["status"] == 502
    assert got["failure"]["error"] == {
        "code": "result_unknown",
        "message": START_UNKNOWN_MESSAGE,
        "retryable": False,
    }


def test_a_finished_start_is_kept_its_time_then_forgotten() -> None:
    clock = _Clock()
    jobs = StartJobs(clock, keep_seconds=60.0)
    jobs.begin(KEY, {}, lambda: {"n": 1})
    _final(jobs)
    clock.now += 60.0
    assert jobs.result(KEY)["state"] == "done"
    clock.now += 0.5
    assert jobs.result(KEY)["failure"]["error"]["code"] == "result_unknown"


def test_a_full_table_drops_its_oldest_finished_start() -> None:
    clock = _Clock()
    jobs = StartJobs(clock, max_jobs=2)
    jobs.begin("a" * 16, {}, lambda: {"n": "a"})
    _final(jobs, "a" * 16)
    clock.now += 1
    jobs.begin("b" * 16, {}, lambda: {"n": "b"})
    _final(jobs, "b" * 16)
    jobs.begin("c" * 16, {}, lambda: {"n": "c"})
    _final(jobs, "c" * 16)
    assert jobs.result("a" * 16)["state"] == "failed"
    assert jobs.result("b" * 16)["state"] == "done"


def test_a_table_full_of_running_starts_refuses_a_new_one_before_it_runs() -> None:
    jobs = StartJobs(_Clock(), max_jobs=2)
    gate, run, runs = _held({})
    jobs.begin("a" * 16, {}, run)
    jobs.begin("b" * 16, {}, run)
    with pytest.raises(ShelfError) as exc:
        jobs.begin("c" * 16, {}, run)
    assert exc.value.code == "too_many" and exc.value.message == TOO_MANY_JOBS_MESSAGE
    gate.set()
    _final(jobs, "a" * 16)
    _final(jobs, "b" * 16)
    assert len(runs) == 2


def test_forget_drops_every_entry_and_cancels_nothing() -> None:
    jobs = StartJobs(_Clock())
    gate, run, runs = _held({"n": 1})
    jobs.begin(KEY, {}, run)
    jobs.forget()
    assert jobs.result(KEY)["failure"]["error"]["code"] == "result_unknown"
    gate.set()  # the worker still ends; its answer is dropped
    for worker in [t for t in threading.enumerate() if t.name == "cao-shelf-start"]:
        worker.join(10)
    assert runs == [1]
    assert jobs.result(KEY)["state"] == "failed"


# ------------------------------------------------------------------------------- through Actions
def _body(**extra: Any) -> Dict[str, Any]:
    return {
        "idempotency_key": KEY,
        "agent_profile": "developer",
        "working_directory": "/w",
        **extra,
    }


def test_actions_run_a_start_in_the_background_with_its_expiry(tmp_path: Path) -> None:
    rig = ActionsRig(tmp_path, options=HERMES_OPTIONS).warm()
    seen: List[Any] = []

    def start(body: Any, *, expiry: Any = None) -> Dict[str, Any]:
        seen.append((body, expiry))
        return {"session": "s", "conductor_id": "c"}

    rig.actions.start = start  # type: ignore[method-assign]
    assert rig.actions.start_begin(_body(), expiry=1234.5)["state"] == "running"
    deadline = time.monotonic() + 10
    while (got := rig.actions.start_result(KEY))["state"] == "running":
        assert time.monotonic() < deadline
        time.sleep(0.01)
    assert got == {"state": "done", "result": {"session": "s", "conductor_id": "c"}}
    assert seen == [(_body(), 1234.5)]
    rig.actions.forget_start_jobs()
    assert rig.actions.start_result(KEY)["state"] == "failed"


@pytest.mark.parametrize(
    "body",
    [
        {"agent_profile": "developer", "working_directory": "/w"},
        _body(working_directory="/w\x07"),
        "not an object",
    ],
)
def test_actions_refuse_a_bad_background_start_before_any_worker(tmp_path: Path, body: Any) -> None:
    rig = ActionsRig(tmp_path, options=HERMES_OPTIONS)
    with pytest.raises(ShelfError) as exc:
        rig.actions.start_begin(body)
    assert exc.value.code == "invalid_request"
    assert rig.actions.start_result(KEY)["failure"]["error"]["code"] == "result_unknown"


@pytest.mark.parametrize("key", ["", "short", "k" * 65, None, 7])
def test_actions_refuse_a_bad_result_key(tmp_path: Path, key: Any) -> None:
    rig = ActionsRig(tmp_path, options=HERMES_OPTIONS)
    with pytest.raises(ShelfError) as exc:
        rig.actions.start_result(key)
    assert exc.value.code == "invalid_request"


def test_a_host_without_the_option_runs_no_start_in_the_background(tmp_path: Path) -> None:
    """Kiro Crew (every option off): both methods refuse, and ``forget`` has nothing to forget."""
    rig = ActionsRig(tmp_path, options=HostOptions())
    for call in (lambda: rig.actions.start_begin(_body()), lambda: rig.actions.start_result(KEY)):
        with pytest.raises(ShelfError) as exc:
            call()
        assert exc.value.code == "invalid_request"
    rig.actions.forget_start_jobs()
