"""Starts that run off the caller's thread (host option ``start_jobs``: Hermes's plugin RPC).

The Hermes gateway runs one connection's plugin calls one after another (its serial lane), so an
RPC Start that waited for CAO's ``POST /sessions`` would hold every other call to that machine
(shelf reads, prompt reads, Ask, Answer, Stop) for the whole Start wait: minutes. Instead the RPC
``start`` hands the Start to a worker thread here and answers at once
(``{"state": "running", "idempotency_key": key}``); the page then asks ``start.result`` with the
key, a short read, until the answer is final:

- ``{"state": "running", ...}`` while the worker runs;
- ``{"state": "done", "result": {...}}``: the Start's own answer (``Actions.start``);
- ``{"state": "failed", "failure": {"status": n, "error": {...}}}``: its refusal, as the route's
  status and error envelope. A key this table does not hold (never sent here, forgotten, or a
  backend that restarted since) is ``result_unknown``: CAO may have it, and the page holds Start
  and reads the shelf as for any Start whose result is not known.

The worker runs the Start with the expiry its RPC call carried, so it makes the create call only
when that call can end by the page's deadline, and the page asks until that deadline.

Bounded: at most ``MAX_START_JOBS`` entries, a finished one kept ``START_JOB_SECONDS``; when the
table is full the oldest finished entry goes, and with every entry still running a new Start is
refused (``too_many``) before anything is sent. A Start sent again with the same key while its
worker runs joins it (no second worker, no second create call); one with the same key and another
body is refused. A finished entry does not stop a new Start with its key: ``Actions.start`` answers
a Start it already made from its own record, and CAO's key answers the rest. ``forget`` (the host's
runtime going away) drops every entry and cancels nothing: a worker whose create call is out still
ends by its expiry, and its answer is dropped.
"""

from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional

from .errors import START_UNKNOWN_MESSAGE, ShelfError

log = logging.getLogger(__name__)

MAX_START_JOBS = 100
START_JOB_SECONDS = 600.0  # how long a finished Start's answer stays readable by its key
TOO_MANY_JOBS_MESSAGE = "Too many Starts are running on this machine. Try again when one ends."
KEY_REUSED_MESSAGE = "A Start with this idempotency key and other values is still running."


@dataclass
class _Job:
    body: str  # the Start's values, so a Start sent again with the key can be compared
    started: float
    finished: Optional[float] = None
    answer: Optional[Dict[str, Any]] = None


def _running(key: str) -> Dict[str, Any]:
    return {"state": "running", "idempotency_key": key}


def _failed(err: ShelfError) -> Dict[str, Any]:
    return {"state": "failed", "failure": {"status": err.http_status, **err.envelope()}}


class StartJobs:
    """The background Starts of one runtime, by idempotency key. ``clock`` is monotonic."""

    def __init__(
        self,
        clock: Callable[[], float],
        *,
        max_jobs: int = MAX_START_JOBS,
        keep_seconds: float = START_JOB_SECONDS,
    ) -> None:
        self._clock = clock
        self._max = max_jobs
        self._keep = keep_seconds
        self._jobs: Dict[str, _Job] = {}
        self._lock = threading.Lock()

    def _prune(self, now: float) -> None:
        for key in [
            k
            for k, j in self._jobs.items()
            if j.finished is not None and now - j.finished > self._keep
        ]:
            del self._jobs[key]

    def begin(
        self, key: str, body: Dict[str, Any], run: Callable[[], Dict[str, Any]]
    ) -> Dict[str, Any]:
        """Run ``run`` (the Start of ``body``, keyed ``key``) on a worker thread, or join the one
        that runs with that key; answers ``running`` at once."""
        values = json.dumps(body, sort_keys=True, ensure_ascii=False)
        now = self._clock()
        with self._lock:
            self._prune(now)
            job = self._jobs.get(key)
            if job is not None and job.finished is None:
                if job.body != values:
                    raise ShelfError("invalid_request", KEY_REUSED_MESSAGE)
                return _running(key)
            self._jobs.pop(key, None)
            if len(self._jobs) >= self._max:
                done = [k for k, j in self._jobs.items() if j.finished is not None]
                if not done:
                    raise ShelfError("too_many", TOO_MANY_JOBS_MESSAGE)
                del self._jobs[min(done, key=lambda k: self._jobs[k].started)]
            job = self._jobs[key] = _Job(body=values, started=now)
        threading.Thread(
            target=self._work, args=(job, run), name="cao-shelf-start", daemon=True
        ).start()
        return _running(key)

    def _work(self, job: _Job, run: Callable[[], Dict[str, Any]]) -> None:
        try:
            answer: Dict[str, Any] = {"state": "done", "result": run()}
        except ShelfError as err:
            answer = _failed(err)
        except Exception as exc:  # the envelope, as a route answers it
            log.error("unhandled %s in a background Start", type(exc).__name__)
            answer = _failed(ShelfError("internal", "internal error"))
        with self._lock:
            job.answer = answer
            job.finished = self._clock()

    def result(self, key: str) -> Dict[str, Any]:
        """The Start's answer by its key: running, done, or failed (``result_unknown`` for a key
        this table does not hold)."""
        with self._lock:
            self._prune(self._clock())
            job = self._jobs.get(key)
            if job is None:
                return _failed(ShelfError("result_unknown", START_UNKNOWN_MESSAGE))
            if job.answer is None:
                return _running(key)
            return dict(job.answer)

    def forget(self) -> None:
        """Drop every entry; a running worker is not stopped, and its answer is dropped."""
        with self._lock:
            self._jobs.clear()
