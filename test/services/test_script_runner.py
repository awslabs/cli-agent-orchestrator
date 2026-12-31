"""Tests for U4 ScriptRunner (issue #312, Bolt 3, C1).

The subprocess is MOCKED throughout (fast, hermetic, default matrix) — the
OS-touching proofs live under the ``e2e`` marker in
``test/e2e/script_runner/test_script_runner_e2e.py``. The one exception is
``test_close_pipes_closes_a_real_process_transport``, which spawns a short-lived
real child because ``_close_pipes`` depends on a private attribute of
``asyncio.subprocess.Process`` that the fakes cannot vouch for. Coverage maps
to the code-generation test plan:

- M1 result-shape contract: a script COMPLETED result has the same base fields
  as a YAML run + ``kind=None``/``output``/``warnings=[]`` (INV-5).
- crash lifecycle: nonzero exit -> ``FAILED, kind=error``, stderr tail surfaced,
  orphan sweep fired.
- hang lifecycle: exit never arrives -> ``TimeoutBound`` -> ``_terminate`` ->
  ``FAILED, kind=timeout``; generation bumped on the timeout arm (INV-6).
- cancel lifecycle: signal-first order; a second cancel is a logged no-op.
- resume admission: absent -> 404 (``KeyError``); live -> 409
  (``ResumeNotAllowedError``); non-resumable -> 409; corrupt snapshot -> 422
  (``ResumeCorruptError``); happy resume materializes + execs a temp file and
  deletes it in ``finally``.
- sentinel present/absent/malformed/duplicate (last-match); skipped on FAILED.
- ring-buffer truncation marker.
- orphan sweep off the in-memory ``step_states`` (BR-31 5b).
- pipe-drain no-deadlock: a chatty child (> 1 MiB) drains without deadlock.

Async tests use ``@pytest.mark.asyncio``. The journal points at a temp SQLite
DB via the patched ``DATABASE_FILE`` (same fixture idiom as the U3 tests).
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import logging
import os
import random
import signal
import sqlite3
import string
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Iterator, List, Optional, Tuple
from unittest.mock import AsyncMock

import pytest

from cli_agent_orchestrator.backends.base import TerminalCleanupOutcome, TerminalCleanupResult
from cli_agent_orchestrator.clients.database import (
    _migrate_workflow_run,
    _migrate_workflow_run_step,
)
from cli_agent_orchestrator.models.workflow import StepState
from cli_agent_orchestrator.models.workflow_runtime import RunState, WorkflowRunResult
from cli_agent_orchestrator.services import script_runner, secret_gate, workflow_journal
from cli_agent_orchestrator.services.script_runner import (
    ScriptLintError,
    ScriptRunRecord,
    TimeoutBound,
    _bump,
    _RingBuffer,
    _scan_sentinel,
    build_env,
    cancel_script_run,
    make_step_terminal_recorder,
    record_step_completion,
    resume_script_run,
    run_script_workflow,
    run_script_workflow_prepared,
)
from cli_agent_orchestrator.services.secret_gate import redact_secrets
from cli_agent_orchestrator.services.session_lock import session_lifecycle_lock
from cli_agent_orchestrator.services.workflow_service import (
    ResumeCorruptError,
    ResumeNotAllowedError,
    StepRunState,
)


def _fail_initial_terminal_writes(monkeypatch, failures=2):
    original_update = workflow_journal.update_run_state
    attempts = []

    def flaky(writer):
        def write(run_id, state, finished_at, *args):
            attempts.append(threading.get_ident())
            if len(attempts) <= failures:
                raise sqlite3.OperationalError("transient journal failure")
            return writer(run_id, state, finished_at, *args)

        return write

    monkeypatch.setattr(workflow_journal, "update_run_state", flaky(original_update))
    return attempts


@pytest.mark.asyncio
async def test_terminal_completion_retries_off_loop(monkeypatch, _patched_journal):
    from cli_agent_orchestrator.api.main import get_workflow_run_endpoint
    from cli_agent_orchestrator.services import workflow_service

    run_id = "retry-script-complete"
    _seed_script_run(run_id, generation="1")
    record = _make_record(run_id, process=None, generation="1")
    workflow_service.run_registry[run_id] = record
    loop_thread = threading.get_ident()
    attempts = _fail_initial_terminal_writes(monkeypatch)

    await script_runner._finalize(record, state=RunState.COMPLETED, kind=None)

    assert len(attempts) == 3
    assert all(thread != loop_thread for thread in attempts)
    assert workflow_journal.get_run(run_id).state == "completed"
    assert workflow_service.get_run_status(run_id).state == RunState.COMPLETED
    assert (await get_workflow_run_endpoint(run_id, [])).state == "completed"


@pytest.mark.asyncio
async def test_terminal_cancel_retries_off_loop(monkeypatch, _patched_journal):
    from cli_agent_orchestrator.api.main import get_workflow_run_endpoint
    from cli_agent_orchestrator.services import workflow_service

    run_id = "retry-script-cancel"
    _seed_script_run(run_id, generation="1")
    record = _make_record(run_id, process=None, generation="1")
    workflow_service.run_registry[run_id] = record
    monkeypatch.setattr(script_runner, "_reconcile_orphans", AsyncMock(return_value=None))
    loop_thread = threading.get_ident()
    attempts = _fail_initial_terminal_writes(monkeypatch)

    await cancel_script_run(record)

    assert len(attempts) == 3
    assert all(thread != loop_thread for thread in attempts)
    assert workflow_journal.get_run(run_id).state == "cancelled"
    assert workflow_service.get_run_status(run_id).state == RunState.CANCELLED
    assert (await get_workflow_run_endpoint(run_id, [])).state == "cancelled"


@pytest.mark.asyncio
async def test_terminal_write_exhaustion_logs_and_does_not_raise(
    monkeypatch, caplog, _patched_journal
):
    from cli_agent_orchestrator.services.terminal_run_write import write_terminal_run_state

    run_id = "retry-exhausted"
    _seed_script_run(run_id, generation="1")
    attempts = _fail_initial_terminal_writes(monkeypatch, failures=3)
    loop_thread = threading.get_ident()

    await asyncio.to_thread(write_terminal_run_state, run_id, "failed", "now", script_runner.logger)

    assert len(attempts) == 3
    assert all(thread != loop_thread for thread in attempts)
    assert workflow_journal.get_run(run_id).state == "running"
    assert any(
        record.levelno == logging.ERROR and run_id in record.message and "failed" in record.message
        for record in caplog.records
    )


def _writer_records(caplog, levelno):
    return [
        record
        for record in caplog.records
        if record.name == script_runner.logger.name
        and record.levelno == levelno
        and "terminal journal write" in record.getMessage()
    ]


def test_terminal_write_logs_each_retried_failure(monkeypatch, caplog, _patched_journal):
    from cli_agent_orchestrator.services.terminal_run_write import write_terminal_run_state

    run_id = "retry-warned"
    _seed_script_run(run_id, generation="1")
    attempts = _fail_initial_terminal_writes(monkeypatch, failures=2)
    caplog.set_level(logging.DEBUG, logger=script_runner.logger.name)

    write_terminal_run_state(run_id, "completed", "now", script_runner.logger)

    assert len(attempts) == 3
    assert workflow_journal.get_run(run_id).state == "completed"
    warnings = _writer_records(caplog, logging.WARNING)
    assert len(warnings) == 2
    for number, record in enumerate(warnings, start=1):
        message = record.getMessage()
        assert f"attempt {number} of 3" in message
        assert run_id in message and "'completed'" in message
        assert "transient journal failure" in message
    assert _writer_records(caplog, logging.ERROR) == []


def test_terminal_write_exhaustion_warns_twice_then_errors_once(
    monkeypatch, caplog, _patched_journal
):
    from cli_agent_orchestrator.services.terminal_run_write import write_terminal_run_state

    run_id = "retry-exhausted-logged"
    _seed_script_run(run_id, generation="1")
    attempts = _fail_initial_terminal_writes(monkeypatch, failures=3)
    caplog.set_level(logging.DEBUG, logger=script_runner.logger.name)

    write_terminal_run_state(run_id, "failed", "now", script_runner.logger)

    assert len(attempts) == 3
    assert len(_writer_records(caplog, logging.WARNING)) == 2
    errors = _writer_records(caplog, logging.ERROR)
    assert [record.getMessage() for record in errors] == [
        f"terminal journal write failed for run '{run_id}' state 'failed': "
        "transient journal failure"
    ]


class _FakeClock:
    """A monotonic clock for the terminal writer: sleeps and attempts advance it, nothing waits."""

    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def _timed_terminal_writes(monkeypatch, durations):
    """Patch the writer's clock; attempt ``i`` takes ``durations[i]`` fake seconds and fails."""
    from cli_agent_orchestrator.services import terminal_run_write

    clock = _FakeClock()
    monkeypatch.setattr(
        terminal_run_write,
        "time",
        SimpleNamespace(monotonic=clock.monotonic, sleep=clock.sleep),
    )
    original_update = workflow_journal.update_run_state
    attempts = []

    def timed(run_id, state, finished_at, *args):
        attempts.append(clock.now)
        if len(attempts) <= len(durations):
            clock.now += durations[len(attempts) - 1]
            raise sqlite3.OperationalError("database is locked")
        return original_update(run_id, state, finished_at, *args)

    monkeypatch.setattr(workflow_journal, "update_run_state", timed)
    return clock, attempts


def test_terminal_write_stops_retrying_once_the_budget_is_spent(
    monkeypatch, caplog, _patched_journal
):
    from cli_agent_orchestrator.services.terminal_run_write import write_terminal_run_state

    run_id = "retry-budget-spent"
    _seed_script_run(run_id, generation="1")
    # One attempt that waits out the 5 s busy timeout and fails leaves no budget to retry.
    clock, attempts = _timed_terminal_writes(monkeypatch, durations=[5.0, 5.0, 5.0])
    caplog.set_level(logging.DEBUG, logger=script_runner.logger.name)

    write_terminal_run_state(run_id, "cancelled", "now", script_runner.logger)

    assert len(attempts) == 1
    assert clock.sleeps == []
    assert workflow_journal.get_run(run_id).state == "running"
    assert _writer_records(caplog, logging.WARNING) == []
    assert [record.getMessage() for record in _writer_records(caplog, logging.ERROR)] == [
        f"terminal journal write failed for run '{run_id}' state 'cancelled': database is locked"
    ]


def test_terminal_write_starts_no_retry_after_the_budget(monkeypatch, caplog, _patched_journal):
    from cli_agent_orchestrator.services.terminal_run_write import write_terminal_run_state

    run_id = "retry-budget-second"
    _seed_script_run(run_id, generation="1")
    # A fast failure is retried; the retry then waits 5 s and fails, which spends the budget.
    clock, attempts = _timed_terminal_writes(monkeypatch, durations=[0.1, 5.0, 0.1])
    caplog.set_level(logging.DEBUG, logger=script_runner.logger.name)

    write_terminal_run_state(run_id, "cancelled", "now", script_runner.logger)

    assert len(attempts) == 2
    assert clock.sleeps == [0.01]
    assert len(_writer_records(caplog, logging.WARNING)) == 1
    assert len(_writer_records(caplog, logging.ERROR)) == 1


def test_terminal_write_fast_failures_keep_all_three_attempts(
    monkeypatch, caplog, _patched_journal
):
    from cli_agent_orchestrator.services.terminal_run_write import write_terminal_run_state

    run_id = "retry-budget-fast"
    _seed_script_run(run_id, generation="1")
    clock, attempts = _timed_terminal_writes(monkeypatch, durations=[0.05, 0.05])
    caplog.set_level(logging.DEBUG, logger=script_runner.logger.name)

    write_terminal_run_state(run_id, "cancelled", "now", script_runner.logger)

    assert len(attempts) == 3
    assert clock.sleeps == [0.01, 0.02]
    assert workflow_journal.get_run(run_id).state == "cancelled"
    assert len(_writer_records(caplog, logging.WARNING)) == 2
    assert _writer_records(caplog, logging.ERROR) == []


@pytest.mark.asyncio
async def test_terminal_retry_replaces_stale_settlement(monkeypatch, _patched_journal):
    from cli_agent_orchestrator.services.terminal_run_write import write_terminal_run_state

    run_id = "retry-stale"
    _seed_script_run(run_id, generation="1")
    original_update = workflow_journal.update_run_state
    attempts = []

    def interrupted_update(*args):
        attempts.append(args)
        if len(attempts) == 1:
            original_update(run_id, "cancelled", "newer")
            raise sqlite3.OperationalError("transient journal failure")
        return original_update(*args)

    monkeypatch.setattr(workflow_journal, "update_run_state", interrupted_update)
    await asyncio.to_thread(
        write_terminal_run_state, run_id, "completed", "older", script_runner.logger
    )

    assert len(attempts) == 2
    assert workflow_journal.get_run(run_id).state == "completed"


# ---------------------------------------------------------------------------
# Fixtures + fakes
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _patched_journal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Temp DB + tables; reset the shared registry/active-drives around each test."""
    db_path = tmp_path / "wf.db"
    monkeypatch.setattr("cli_agent_orchestrator.constants.DATABASE_FILE", db_path, raising=True)
    _migrate_workflow_run()
    _migrate_workflow_run_step()
    monkeypatch.setattr(script_runner, "WORKFLOW_SCRIPT_SCRATCH_DIR", tmp_path / "scratch")
    # issue #583 Bolt 3 (``approval-enforcement-default``): the approval gate now defaults ON, and
    # every test in this module drives a script run whose plan is not approved. These are tests of the
    # RUNNER -- spawn, reap, sentinel scanning, resume admission, TOCTOU -- not of approval, so the
    # gate is turned off here through the real setting. Doing it in the fixture rather than per test
    # keeps the runner's own behaviour the only variable, and using the setting rather than patching
    # ``ensure_plan_approved`` out means the gate's disabled path stays genuinely exercised.
    import json as _json

    from cli_agent_orchestrator.services import settings_service as _settings

    _gate_off = tmp_path / "settings.json"
    _gate_off.write_text(_json.dumps({"workflow": {"require_approval": False}}))
    monkeypatch.setattr(_settings, "SETTINGS_FILE", _gate_off)
    monkeypatch.delenv("CAO_WORKFLOW_REQUIRE_APPROVAL", raising=False)
    # Isolate the process-local registry between tests.
    from cli_agent_orchestrator.services import workflow_service

    workflow_service.run_registry.clear()
    workflow_service._active_drives.clear()
    yield db_path
    workflow_service.run_registry.clear()
    workflow_service._active_drives.clear()


class _FakeScriptSpec:
    """Duck-typed stand-in for U5's ScriptSpec (U4 only reads these attrs)."""

    def __init__(self, source: str = "print('hi')", path: str = "/tmp/wf.py", name: str = "wf"):
        self.source = source
        self.path = path
        self.name = name
        self.content_hash = "deadbeef"


class _FakeProcess:
    """A fake ``asyncio.subprocess.Process`` for lifecycle tests.

    ``returncode`` is None until ``exit_rc`` is delivered. ``wait()`` returns
    immediately with ``exit_rc`` unless ``hang=True`` (then it awaits forever,
    exercising the wall-clock reaper). ``terminate``/``kill`` record the signal
    order and settle the returncode so ``_terminate``'s reap completes — UNLESS
    ``uncooperative=True``, in which case ``terminate()`` (SIGTERM) is recorded
    but does NOT settle the process (an uncooperative child that ignores
    SIGTERM), so only ``kill()`` (SIGKILL) releases ``wait()``.
    """

    def __init__(
        self,
        *,
        exit_rc: int = 0,
        stdout: bytes = b"",
        stderr: bytes = b"",
        hang: bool = False,
        uncooperative: bool = False,
    ):
        self._exit_rc = exit_rc
        self.returncode: Optional[int] = None
        self.stdout = _FakeStream(stdout)
        self.stderr = _FakeStream(stderr)
        self._hang = hang
        self._uncooperative = uncooperative
        self.signals: List[str] = []
        self._exited = asyncio.Event()
        if not hang:
            self.returncode = None  # settled by wait()

    async def wait(self) -> int:
        if self._hang and not self._exited.is_set():
            await self._exited.wait()
        if self.returncode is None:
            self.returncode = self._exit_rc
        return self.returncode

    def terminate(self) -> None:
        self.signals.append("SIGTERM")
        if self._uncooperative:
            return  # ignores SIGTERM — only kill() below releases wait()
        # A cooperative child exits on SIGTERM: settle + release wait().
        self.returncode = self._exit_rc
        self._exited.set()

    def kill(self) -> None:
        self.signals.append("SIGKILL")
        self.returncode = -9
        self._exited.set()


class _FakeStream:
    """A fake ``StreamReader`` yielding a fixed payload then EOF, in chunks."""

    def __init__(self, payload: bytes):
        self._payload = payload
        self._pos = 0

    async def read(self, n: int = -1) -> bytes:
        if self._pos >= len(self._payload):
            return b""
        chunk = self._payload[self._pos : self._pos + (n if n > 0 else len(self._payload))]
        self._pos += len(chunk)
        return chunk


class _HeldOpenStream(_FakeStream):
    """A stream that yields its payload and then never reaches EOF.

    This is what the script's pipes look like when a background process it
    started inherited them and is still running.
    """

    async def read(self, n: int = -1) -> bytes:
        chunk = await super().read(n)
        if chunk:
            return chunk
        await asyncio.Event().wait()


class _FakeTransport:
    """Records whether the drive closed the subprocess pipes."""

    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class _HeldPipesProcess:
    """A script that exits while its stdout/stderr stay open.

    ``returncode`` flips from None to ``exit_rc`` after ``exit_after`` seconds,
    as asyncio sets it when the process exits, whether or not anything is in
    ``wait()``. ``wait_holds_for_pipes`` picks the ``wait()`` behaviour: on
    Python 3.10 it returns at the exit, and from 3.11 a ``wait()`` started
    before the exit does not return until the pipes reach EOF, which here is
    never. With ``exit_after=None`` the script runs until it is signalled:
    SIGKILL ends it at once, SIGTERM 0.02s later and only when ``honours_sigterm``.
    """

    def __init__(
        self,
        *,
        stdout: bytes = b"",
        stderr: bytes = b"",
        wait_holds_for_pipes: bool,
        exit_rc: int = 0,
        exit_after: Optional[float] = 0.05,
        honours_sigterm: bool = True,
    ):
        self.returncode: Optional[int] = None
        self.stdout = _HeldOpenStream(stdout)
        self.stderr = _HeldOpenStream(stderr)
        self._wait_holds_for_pipes = wait_holds_for_pipes
        self._honours_sigterm = honours_sigterm
        self._exited = asyncio.Event()
        self._transport = _FakeTransport()
        self.signals: List[str] = []
        if exit_after is not None:
            asyncio.get_running_loop().call_later(exit_after, self._exit, exit_rc)

    def _exit(self, rc: int) -> None:
        self.returncode = rc
        self._exited.set()

    async def wait(self) -> int:
        if self._wait_holds_for_pipes:
            await asyncio.Event().wait()
        await self._exited.wait()
        return self.returncode

    def terminate(self) -> None:
        self.signals.append("SIGTERM")
        if self._honours_sigterm:
            asyncio.get_running_loop().call_later(0.02, self._exit, -15)

    def kill(self) -> None:
        self.signals.append("SIGKILL")
        self._exit(-9)


def _install_fake_spawn(monkeypatch: pytest.MonkeyPatch, process: object) -> dict:
    """Patch ``asyncio.create_subprocess_exec`` to return ``process``; capture args."""
    captured: dict = {}

    async def _fake_exec(*args, **kwargs):
        captured["args"] = args
        captured["env"] = kwargs.get("env")
        captured["cwd"] = kwargs.get("cwd")
        return process

    monkeypatch.setattr(
        "cli_agent_orchestrator.services.script_runner.asyncio.create_subprocess_exec",
        _fake_exec,
    )
    return captured


# ---------------------------------------------------------------------------
# Pure-helper unit tests
# ---------------------------------------------------------------------------
def test_scan_sentinel_absent_returns_null():
    assert _scan_sentinel("no sentinel here\njust logs") == (None, [])


def test_scan_sentinel_last_match_wins():
    text = 'CAO_WORKFLOW_OUTPUT:{"n": 1}\nprogress\nCAO_WORKFLOW_OUTPUT:{"n": 2}'
    output, warnings = _scan_sentinel(text)
    assert output == {"n": 2}
    assert warnings == []


def test_scan_sentinel_malformed_payload_warns_output_null():
    output, warnings = _scan_sentinel("CAO_WORKFLOW_OUTPUT:{not json}")
    assert output is None
    assert len(warnings) == 1 and "malformed sentinel payload" in warnings[0]


def test_ring_buffer_truncation_marker():
    ring = _RingBuffer(cap=16)
    ring.append(b"012\n456789")
    ring.append(b"abcdefghij")  # total 20 > 16 -> drop oldest 4, a whole line
    text = ring.text()
    assert ring.truncated is True
    assert "output truncated" in text
    assert text.endswith("456789abcdefghij")


def test_ring_buffer_no_truncation_under_cap():
    ring = _RingBuffer(cap=100)
    ring.append(b"hello")
    assert ring.truncated is False
    assert ring.text() == "hello"


# ---------------------------------------------------------------------------
# A7: the ring's cut never leaves part of a credential that redaction then misses
# ---------------------------------------------------------------------------
_CHUNK = 65536  # what ``_pump`` reads
_ALNUM = string.ascii_letters + string.digits
_FILLER_LINE = "step ok 0123456789 abcdefghij\n"


def _random_text(length: int, alphabet: str = _ALNUM) -> str:
    rnd = random.Random(length)
    return "".join(rnd.choice(alphabet) for _ in range(length))


def _filler(size: int) -> str:
    """``size`` characters of short lines, the last one ended."""
    return (_FILLER_LINE * (size // len(_FILLER_LINE) + 1))[: size - 1] + "\n"


def _credential(kind: str) -> Tuple[str, str]:
    """``(keyword, secret)``, built at run time so that no token shape is in this file."""
    return {
        "aws": ("", "AK" + "IA" + _random_text(16, string.ascii_uppercase + string.digits)),
        "github": ("", "gh" + "p_" + _random_text(36)),
        "jwt": (
            "",
            ".".join(("ey" + "J" + _random_text(40), "ey" + "J" + _random_text(50), "Zq9" * 9)),
        ),
        "bearer": ("Authorization: Bearer ", _random_text(40)),
        "assignment": ("password=", _random_text(24)),
        "next-line": ("token:\n", _random_text(40)),
        "aws-pair": (
            "AK" + "IA" + _random_text(16, string.ascii_uppercase) + "\n",
            _random_text(40),
        ),
    }[kind]


def _ring_cut_at(
    before: str,
    after: str,
    cap: int = script_runner.WORKFLOW_SCRIPT_LOG_CAP,
    *,
    overlap: int = 0,
):
    """A ring fed ``before + after``, with the cap between the two.

    ``after`` is padded with filler lines to ``cap + overlap`` bytes. With the ring's own
    overlap, the start of the whole buffer falls between the two instead.
    """
    tail = after.encode()
    tail += _filler(cap + overlap - len(tail)).encode()
    assert len(tail) == cap + overlap
    data = (_filler(10_000) + before).encode() + tail
    ring = _RingBuffer(cap)
    for i in range(0, len(data), _CHUNK):
        ring.append(data[i : i + _CHUNK])
    assert ring.truncated is True
    return ring


def _assert_no_part_of(secret: str, text: Optional[str]) -> None:
    assert text is not None
    left = [secret[i : i + 4] for i in range(len(secret) - 3) if secret[i : i + 4] in text]
    assert left == []


@pytest.mark.parametrize(
    "kind", ["aws", "github", "jwt", "bearer", "assignment", "next-line", "aws-pair"]
)
def test_ring_cut_anywhere_in_a_credential_leaves_no_part_of_it(kind: str):
    """Every offset: inside the keyword, between keyword and value, inside the value."""
    keyword, secret = _credential(kind)
    whole = keyword + secret
    _assert_no_part_of(secret, redact_secrets(f"failed: {whole}\n")[0])
    for cut in range(1, len(whole)):
        ring = _ring_cut_at("failed: " + whole[:cut], whole[cut:] + "\n", cap=12_000)
        text = ring.text()
        _assert_no_part_of(secret, redact_secrets(text)[0])
        # The output after the credential is still there.
        assert text.endswith(_filler(12_000 - len(whole[cut:] + "\n"))[-7_000:])


@pytest.mark.parametrize(
    "kind,cut",
    [
        pytest.param("github", 10, id="inside-token-body"),
        pytest.param("bearer", len("Authorization: Bea"), id="inside-keyword"),
        pytest.param(
            "bearer", len("Authorization: Bearer "), id="at-the-boundary-of-keyword-and-value"
        ),
        pytest.param("next-line", len("token:\n"), id="at-a-line-end-before-the-value"),
    ],
)
def test_ring_cut_in_a_credential_at_the_real_cap(kind: str, cut: int):
    keyword, secret = _credential(kind)
    whole = keyword + secret
    ring = _ring_cut_at("failed: " + whole[:cut], whole[cut:] + "\n")
    _assert_no_part_of(secret, redact_secrets(ring.text())[0])


def test_ring_cut_in_a_credential_split_across_two_reads():
    """The end of one read and the ring's cut both fall inside the same token."""
    _, token = _credential("github")
    cap = script_runner.WORKFLOW_SCRIPT_LOG_CAP
    data = _filler(_CHUNK - 10) + token + "\n"  # the first read ends 10 characters into it
    data += _filler(cap + _CHUNK + 5 - len(data))  # the cut falls 15 characters into it
    ring = _RingBuffer(cap)
    for i in range(0, len(data), _CHUNK):
        ring.append(data[i : i + _CHUNK].encode())
    text = ring.text()
    _assert_no_part_of(token, redact_secrets(text)[0])
    assert len(text) > cap - 200


def test_ring_drops_the_rest_of_a_cut_line_whatever_its_length():
    """A value longer than the overlap is dropped to the end of its line, and only that far."""
    value = _random_text(9_000)
    text = _ring_cut_at("password=" + value[:5_000], value[5_000:] + "\n", cap=12_000).text()
    _assert_no_part_of(value, redact_secrets(text)[0])
    assert text.endswith(_filler(12_000 - 4_001))


@pytest.mark.parametrize("newline", ["", "\n"])
def test_ring_keeps_only_the_marker_for_one_line_longer_than_the_cap(newline: str):
    _, token = _credential("github")
    ring = _RingBuffer(2_000)
    ring.append(("x" * 9_000 + token + " " + "y" * 1_970 + newline).encode())
    text = ring.text()
    assert text.startswith("[... output truncated") and text.count("\n") == 1
    assert text.endswith("...]\n")


@pytest.mark.parametrize("line_end", ["\n", "\r", "\r\n"])
def test_ring_keeps_every_whole_line_within_the_cap(line_end: str):
    """The cut costs no line that fits, also for a progress bar that only writes ``\\r``."""
    line = "x" * 50 + line_end
    ring = _RingBuffer(len(line) * 10)
    ring.append((line * 500).encode())
    assert ring.text().split("...]\n", 1)[1] == line * 10


def test_ring_memory_and_redaction_passes_stay_bounded(monkeypatch: pytest.MonkeyPatch):
    passes = []

    def counting(text: str):
        passes.append(len(text))
        # The sum is the bound: it limits the time, because later passes are over less and
        # less text. The count holds for this input only. Other input can need more passes.
        assert len(passes) <= 40 and sum(passes) <= 12 * (cap + 8_192)
        return redact_secrets(text)

    monkeypatch.setattr(secret_gate, "redact_secrets", counting)
    cap = script_runner.WORKFLOW_SCRIPT_LOG_CAP
    ring = _RingBuffer(cap)
    # One match that spans thousands of line ends, so no cut before its value is safe.
    data = b"x" * cap + b"token" + b"=\n" * ((cap - 100) // 2) + b"v" * 90 + b"\n"
    for i in range(0, len(data), _CHUNK):
        ring.append(data[i : i + _CHUNK])
        assert len(ring._buf) <= cap + 8_192
    assert "vvvv" not in redact_secrets(ring.text())[0]
    assert passes


@pytest.mark.parametrize(
    "keyword,separator",
    [
        *((keyword, "\n") for keyword in ("token", "password:", '"Secret' + 'AccessKey" :')),
        *(("token", gap) for gap in (" \n", "\t\r\n", "\r", "=\n", "\u00a0\n", "\u200b\n")),
    ],
    ids=ascii,
)
def test_ring_drops_a_value_whose_keyword_left_the_buffer(keyword: str, separator: str):
    """Any number of separators can stand between the two, so the keyword can be long gone."""
    value = _random_text(40)
    unit = len(separator.encode())
    for size in (4_000, 4_090, 4_096, 4_100, 9_000):
        gap = separator * (size // unit)
        assert value not in redact_secrets(f"{keyword}{gap}{value}\n")[0]
        # One stream with the cut after the gap, one with the cut in the middle of it.
        for before, after in ((gap, ""), (gap, gap[: 1_000 * len(separator)])):
            ring = _ring_cut_at(f"x\n{keyword}{before}", f"{after}{value}\n", cap=20_000)
            text = ring.text()
            _assert_no_part_of(value, redact_secrets(text)[0])
            assert len(text) > 5_000  # the output after it is still there


@pytest.mark.parametrize("kind", ["github", "jwt", "bearer", "assignment", "next-line", "aws-pair"])
def test_ring_buffer_start_anywhere_in_a_credential_leaves_no_part_of_it(kind: str):
    keyword, secret = _credential(kind)
    whole = keyword + secret
    for cut in range(1, len(whole)):
        ring = _ring_cut_at(
            "failed: " + whole[:cut],
            whole[cut:] + "\n",
            cap=12_000,
            overlap=script_runner._RING_OVERLAP,
        )
        text = ring.text()
        _assert_no_part_of(secret, redact_secrets(text)[0])
        assert len(text) > 11_900


@pytest.mark.parametrize("line_end", ["\r", "\r\n"], ids=ascii)
@pytest.mark.parametrize("kind", ["github", "bearer", "next-line"])
def test_ring_cut_in_a_credential_with_other_line_ends(kind: str, line_end: str):
    keyword, secret = _credential(kind)
    whole = keyword.replace("\n", line_end) + secret
    for cut in range(1, len(whole)):
        ring = _ring_cut_at("failed: " + whole[:cut], whole[cut:] + line_end, cap=12_000)
        text = ring.text()
        _assert_no_part_of(secret, redact_secrets(text)[0])
        assert len(text) > 7_000


@pytest.mark.parametrize(
    "before,after",
    [
        pytest.param("\u6f22".encode()[:1], "\u6f22".encode()[1:], id="multi-byte-character"),
        pytest.param(b"\xff\xfe", b"\xc3\x28\x80", id="invalid-utf-8"),
    ],
)
def test_ring_cut_in_bytes_that_do_not_decode(before: bytes, after: bytes):
    _, token = _credential("github")
    kept = b"kept \xff line\n" + b"ok\n" * 1_000
    tail = after + token[5:].encode() + b"\n" + kept
    ring = _RingBuffer(len(tail))
    ring.append(b"start\n" * 2_000 + token[:5].encode() + before + tail)
    assert ring.text().split("...]\n", 1)[1] == kept.decode("utf-8", errors="replace")


@pytest.mark.asyncio
@pytest.mark.parametrize("after", ["", "bye\n"], ids=["last-line", "not-last-line"])
@pytest.mark.parametrize("previous,lost", [("done\n", False), ("refreshing token\n", True)])
async def test_result_line_dropped_with_the_cut_is_a_warning(
    monkeypatch: pytest.MonkeyPatch, previous: str, lost: bool, after: str
):
    """A keyword before a result line of almost the cap makes every cut before it unsafe."""
    prefix = script_runner._SENTINEL_PREFIX
    size = script_runner.WORKFLOW_SCRIPT_LOG_CAP - len(prefix) - len(after) - 5
    result_line = f'{prefix}"{"x" * size}"\n'
    stdout = _filler(300_000) + previous + result_line + after
    _install_fake_spawn(monkeypatch, _FakeProcess(exit_rc=0, stdout=stdout.encode()))

    run_id = f"run-near-cap-{lost}-{bool(after)}"
    result = await run_script_workflow(_FakeScriptSpec(), {}, run_id)

    assert result.state == RunState.COMPLETED
    if lost:
        assert result.output is None
        assert len(result.warnings) == 1 and prefix in result.warnings[0]
    else:
        assert result.output == "x" * size and result.warnings == []


_RESULT_LINE = script_runner._SENTINEL_PREFIX + '{"n": 1}\n'


@pytest.mark.parametrize(
    "stdout,output,warned",
    [
        pytest.param(_RESULT_LINE + _filler(300_000), None, True, id="result-then-log"),
        pytest.param("a\n" + _RESULT_LINE + _filler(900_000), None, True, id="long-gone"),
        pytest.param("a\r" + _RESULT_LINE + _filler(300_000), None, True, id="after-cr"),
        pytest.param("a\u2028" + _RESULT_LINE + _filler(300_000), None, True, id="after-u2028"),
        pytest.param(
            _RESULT_LINE + _filler(300_000) + "saw " + _RESULT_LINE, None, True, id="then-mentioned"
        ),
        pytest.param(
            script_runner._SENTINEL_PREFIX + '"' + "x" * 300_000 + '"\n', None, True, id="too-long"
        ),
        pytest.param(_filler(300_000) + _RESULT_LINE, {"n": 1}, False, id="log-then-result"),
        pytest.param(
            _RESULT_LINE + _filler(300_000) + _RESULT_LINE, {"n": 1}, False, id="first-of-two"
        ),
        pytest.param(
            _filler(300_000) + script_runner._SENTINEL_PREFIX + "null\n", None, False, id="null"
        ),
        pytest.param(_filler(300_000), None, False, id="no-result"),
        pytest.param("x" * 300_000 + "\n", None, False, id="no-result-one-long-line"),
        pytest.param("saw " + _RESULT_LINE + _filler(300_000), None, False, id="only-mentioned"),
    ],
)
def test_only_a_dropped_result_line_is_a_warning(stdout: str, output, warned: bool):
    ring = _RingBuffer(script_runner.WORKFLOW_SCRIPT_LOG_CAP)
    data = stdout.encode()
    for i in range(0, len(data), _CHUNK):
        ring.append(data[i : i + _CHUNK])
    got, warnings = script_runner._read_output(ring)
    assert got == output
    assert [script_runner._SENTINEL_PREFIX in w for w in warnings] == [True] * warned


@pytest.mark.parametrize("start,warned", [("", True), ("log\n", True), ("saw ", False)])
def test_dropped_result_line_split_across_reads(start: str, warned: bool):
    head = (start + _RESULT_LINE).encode()
    for split in range(1, len(head)):
        ring = _RingBuffer(1_000)
        for chunk in (head[:split], head[split:], _filler(9_000).encode()):
            ring.append(chunk)
        assert bool(script_runner._read_output(ring)[1]) is warned
    ring = _RingBuffer(1_000)
    for byte in head + _filler(9_000).encode():
        ring.append(bytes([byte]))
    assert bool(script_runner._read_output(ring)[1]) is warned


def test_ring_marker_says_why_nothing_is_shown():
    ring = _RingBuffer(100)
    ring.append(b"x" * 500 + b"\n")
    assert "nothing shown, because the last line is too long" in ring.text()
    ring.append(b"short\n")
    assert "showing tail only" in ring.text()


def test_ring_cut_does_not_make_a_sentinel_out_of_the_middle_of_a_stdout_line():
    _, token = _credential("github")
    ring = _ring_cut_at("sending ", f'CAO_WORKFLOW_OUTPUT:"{token}"\n')
    assert _scan_sentinel(ring.text()) == (None, [])


@pytest.mark.asyncio
@pytest.mark.parametrize("hang", [False, True], ids=["nonzero-exit", "timeout"])
async def test_failed_run_stores_and_returns_no_part_of_a_cut_credential(
    monkeypatch: pytest.MonkeyPatch, hang: bool
):
    """Through the drive: the journal row, and the response once it is redacted.

    One long redacted value follows the token, so the redacted text is shorter than the
    journal's own 32 KiB bound and that bound does not drop the token by accident.
    """
    monkeypatch.setattr(script_runner, "_reconcile_orphans", _noop_sweep)
    monkeypatch.setattr(script_runner, "WORKFLOW_SCRIPT_TIMEOUT", 0.5)
    read_on = []
    read_text = _RingBuffer.text
    monkeypatch.setattr(
        _RingBuffer,
        "text",
        lambda ring: (read_on.append(threading.get_ident()), read_text(ring))[1],
    )
    _, token = _credential("github")
    after = token[2:] + "\n" + "pass" + "word="
    after += "A" * (script_runner.WORKFLOW_SCRIPT_LOG_CAP - len(after) - 6) + "\nboom\n"
    stderr = _filler(10_000) + "clone failed for " + token[:2] + after
    proc = _FakeProcess(exit_rc=1, stderr=stderr.encode(), hang=hang)
    _install_fake_spawn(monkeypatch, proc)

    run_id = f"run-cut-credential-{hang}"
    result = await run_script_workflow(_FakeScriptSpec(), {}, run_id)

    assert result.kind == ("timeout" if hang else "error")
    assert read_on and threading.get_ident() not in read_on  # it can take seconds
    stored = workflow_journal.get_run(run_id).error
    assert "boom" in stored
    _assert_no_part_of(token[4:], stored)
    returned = result.warnings[-1]
    assert "boom" in returned
    _assert_no_part_of(token[4:], redact_secrets(returned)[0])


def test_bump_increments_integer_generation():
    assert _bump("1") == "2"
    assert _bump("9") == "10"


def test_bump_non_integer_anchors_to_two():
    assert _bump("not-a-number") == "2"


# ---------------------------------------------------------------------------
# Unit A — _build_env delivers CAO_WORKFLOW_INPUTS (FR-A3, BR-A5)
# ---------------------------------------------------------------------------
def test_build_env_exact_six_keys_with_inputs():
    env = script_runner._build_env("run-x", "1", {"topic": "birds", "count": 3})
    assert set(env) == {
        "CAO_WORKFLOW_RUN_ID",
        "CAO_WORKFLOW_GENERATION",
        "CAO_API_BASE_URL",
        "CAO_WORKFLOW_INPUTS",
        "PATH",
        "HOME",
    }
    # Compact JSON, deterministic separators.
    assert env["CAO_WORKFLOW_INPUTS"] == '{"topic":"birds","count":3}'


def test_build_env_two_arg_call_defaults_empty_inputs():
    """The legacy 2-arg call site still works; inputs default to ``{}``."""
    env = script_runner._build_env("run-x", "1")
    assert env["CAO_WORKFLOW_INPUTS"] == "{}"
    assert "CAO_WORKFLOW_RESUME" not in env


def test_build_env_resume_adds_flag_and_keeps_inputs():
    env = script_runner._build_env("run-x", "4", {"a": 1}, resume=True)
    assert env["CAO_WORKFLOW_RESUME"] == "1"
    assert env["CAO_WORKFLOW_INPUTS"] == '{"a":1}'


# ---------------------------------------------------------------------------
# A1 — run_script_workflow lifecycle
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_lint_fail_raises_before_any_spawn(monkeypatch: pytest.MonkeyPatch):
    """BR-1: a lint fail raises ScriptLintError; zero code runs, no journal row."""
    spawned = {"called": False}

    async def _boom(*a, **k):  # pragma: no cover — must never be reached
        spawned["called"] = True
        raise AssertionError("spawn must not happen on lint fail")

    monkeypatch.setattr(
        "cli_agent_orchestrator.services.script_runner.asyncio.create_subprocess_exec", _boom
    )
    # A CAO-internal import is a hard disallowed-import ERROR -> status "fail".
    spec = _FakeScriptSpec(source="import cli_agent_orchestrator\n")
    with pytest.raises(ScriptLintError) as ei:
        await run_script_workflow(spec, {}, "run-lint-fail")
    assert ei.value.findings  # carries U1 findings for U5's 422 body
    assert spawned["called"] is False
    assert workflow_journal.get_run("run-lint-fail") is None


@pytest.mark.asyncio
async def test_happy_completed_result_shape_and_sentinel(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """M1 + A6: exit 0 -> COMPLETED, tier-neutral shape, sentinel output parsed."""
    proc = _FakeProcess(exit_rc=0, stdout=b'log line\nCAO_WORKFLOW_OUTPUT:{"answer": 42}\n')
    captured = _install_fake_spawn(monkeypatch, proc)
    manifest_cwds = []
    monkeypatch.setattr(
        script_runner.manifest_freeze,
        "freeze_manifest",
        lambda **kwargs: script_runner.manifest_freeze.FrozenManifest(
            (lambda **kwargs: manifest_cwds.append(kwargs["cwd"]) or None)(**kwargs)
        ),
    )
    result = await run_script_workflow(
        _FakeScriptSpec(),
        {},
        "run-ok",
        working_directory=str(tmp_path),
    )

    assert isinstance(result, WorkflowRunResult)
    assert result.state == RunState.COMPLETED
    assert result.run_id == "run-ok"
    assert result.workflow_name == "wf"
    assert result.kind is None
    assert result.output == {"answer": 42}
    assert result.warnings == []
    # Journaled with tier=script, generation=1 (additive insert_run kwargs).
    row = workflow_journal.get_run("run-ok")
    assert row is not None and row.tier == "script" and row.generation == "1"
    assert row.state == "completed"
    # F3: the journaled started_at is the SAME timestamp as the record's, not a
    # second independent _now() call.
    assert row.started_at == result.started_at
    assert script_runner.run_registry["run-ok"].working_directory == os.path.realpath(tmp_path)
    assert captured["cwd"] == os.path.realpath(tmp_path)
    assert manifest_cwds == [os.path.realpath(tmp_path)]
    assert json.loads(row.spec_snapshot)["working_directory"] == os.path.realpath(tmp_path)
    # Constructed env is the exact 6-key allowlist (INV-2 + BR-A5), no resume flag.
    env = captured["env"]
    assert set(env) == {
        "CAO_WORKFLOW_RUN_ID",
        "CAO_WORKFLOW_GENERATION",
        "CAO_API_BASE_URL",
        "CAO_WORKFLOW_INPUTS",
        "PATH",
        "HOME",
    }
    assert env["CAO_WORKFLOW_RUN_ID"] == "run-ok"
    assert env["CAO_WORKFLOW_GENERATION"] == "1"


@pytest.mark.asyncio
async def test_blocking_run_persists_launch_guard(monkeypatch, tmp_path):
    monkeypatch.setattr(
        script_runner.launch_guard.settings_service,
        "is_workflow_approval_required",
        lambda: True,
    )
    monkeypatch.setattr(script_runner.approval_gate, "ensure_plan_approved", lambda **kwargs: None)
    monkeypatch.setattr(
        script_runner.launch_guard.agent_profiles,
        "list_agent_profiles",
        lambda: [{"name": "developer"}],
    )
    monkeypatch.setattr(
        script_runner.launch_guard.agent_profiles,
        "_read_agent_profile_source",
        lambda name: "profile source",
    )
    monkeypatch.setattr(
        script_runner.launch_guard.settings_service,
        "is_memory_enabled",
        lambda: True,
    )
    _install_fake_spawn(monkeypatch, _FakeProcess(exit_rc=0))

    await run_script_workflow(
        _FakeScriptSpec(),
        {},
        "run-guard-persisted",
        working_directory=str(tmp_path),
    )

    snapshot = json.loads(workflow_journal.get_run("run-guard-persisted").spec_snapshot)
    assert snapshot["launch_guard"]["memory_enabled"] is True
    assert set(snapshot["launch_guard"]["profiles"]) == {"developer"}


@pytest.mark.asyncio
async def test_run_without_a_terminal_stores_only_admission_digest(monkeypatch, tmp_path):
    from cli_agent_orchestrator.services import execution_manifest, memory_gateway

    content = "<cao-memory>admitted</cao-memory>"
    monkeypatch.setattr(memory_gateway, "memory_context_for_run", lambda root: content)
    _install_fake_spawn(monkeypatch, _FakeProcess(exit_rc=0))
    await run_script_workflow(_FakeScriptSpec(), {}, "no-terminal", working_directory=str(tmp_path))
    row = workflow_journal.get_run("no-terminal")
    assert row.memory_digest == hashlib.sha256(content.encode()).hexdigest()
    manifest = execution_manifest.parse(row.manifest_json)
    assert manifest.memory.source == ""
    assert manifest.memory.content == ""


@pytest.mark.asyncio
async def test_run_script_workflow_clears_the_held_admission_block(monkeypatch, tmp_path):
    from cli_agent_orchestrator.services import frozen_run_memory, memory_gateway

    content = "<cao-memory>admitted</cao-memory>"
    held = []
    original_hold = frozen_run_memory.hold_admission

    def spy_hold(run_id, block):
        held.append(run_id)
        original_hold(run_id, block)

    monkeypatch.setattr(memory_gateway, "memory_context_for_run", lambda root: content)
    monkeypatch.setattr(frozen_run_memory, "hold_admission", spy_hold)
    _install_fake_spawn(monkeypatch, _FakeProcess(exit_rc=0))
    await run_script_workflow(
        _FakeScriptSpec(), {}, "clears-admission", working_directory=str(tmp_path)
    )
    assert held == ["clears-admission"]
    assert "clears-admission" not in frozen_run_memory._admission_blocks


@pytest.mark.asyncio
async def test_resolve_error_at_admission_freezes_empty_block(monkeypatch, tmp_path):
    from cli_agent_orchestrator.services import memory_gateway

    def unavailable(root):
        raise RuntimeError("memory owner unavailable")

    monkeypatch.setattr(memory_gateway, "memory_context_for_run", unavailable)
    _install_fake_spawn(monkeypatch, _FakeProcess(exit_rc=0))
    await run_script_workflow(
        _FakeScriptSpec(), {}, "memory-error", working_directory=str(tmp_path)
    )
    assert workflow_journal.get_run("memory-error").memory_digest == hashlib.sha256(b"").hexdigest()


@pytest.mark.asyncio
async def test_crash_nonzero_exit_failed_kind_error(monkeypatch: pytest.MonkeyPatch):
    """Nonzero exit -> FAILED with a redacted durable diagnostic and a swept worker."""
    swept = {"run": None}
    aws_key = "AKIAIOSFODNN7EXAMPLE"

    async def _fake_sweep(run_id):
        swept["run"] = run_id

    monkeypatch.setattr(script_runner, "_reconcile_orphans", _fake_sweep)
    proc = _FakeProcess(exit_rc=1, stderr=f"Traceback: boom with {aws_key}\n".encode())
    _captured = _install_fake_spawn(monkeypatch, proc)

    result = await run_script_workflow(_FakeScriptSpec(), {}, "run-crash")
    assert result.state == RunState.FAILED
    assert result.kind == "error"
    assert any("boom" in w for w in result.warnings)  # stderr tail surfaced
    assert swept["run"] == "run-crash"
    row = workflow_journal.get_run("run-crash")
    assert row is not None
    assert getattr(row, "error", None) == "Traceback: boom with [REDACTED:aws_access_key]"
    assert aws_key not in getattr(row, "error", "")


@pytest.mark.asyncio
async def test_crash_skips_sentinel_scan_br9a(monkeypatch: pytest.MonkeyPatch):
    """BR-9a: a sentinel printed then nonzero exit yields output=null (scan skipped)."""
    monkeypatch.setattr(script_runner, "_reconcile_orphans", _noop_sweep)
    proc = _FakeProcess(
        exit_rc=2, stdout=b'CAO_WORKFLOW_OUTPUT:{"leaked": true}\n', stderr=b"then crash"
    )
    _install_fake_spawn(monkeypatch, proc)
    result = await run_script_workflow(_FakeScriptSpec(), {}, "run-crash-sentinel")
    assert result.state == RunState.FAILED
    assert result.output is None  # sentinel NOT surfaced on a failed run


@pytest.mark.asyncio
async def test_hang_timeout_reap_bumps_generation(monkeypatch: pytest.MonkeyPatch):
    """Hang -> TimeoutBound -> _terminate -> FAILED,kind=timeout; gen bumped (INV-6)."""
    monkeypatch.setattr(script_runner, "_reconcile_orphans", _noop_sweep)
    # Tiny bound so the reaper fires fast in the test.
    monkeypatch.setattr(script_runner, "WORKFLOW_SCRIPT_TIMEOUT", 0.05)
    monkeypatch.setattr(script_runner, "WORKFLOW_SCRIPT_TERM_GRACE", 0.05)
    proc = _FakeProcess(exit_rc=0, hang=True)
    _install_fake_spawn(monkeypatch, proc)

    result = await run_script_workflow(_FakeScriptSpec(), {}, "run-hang")
    assert result.state == RunState.FAILED
    assert result.kind == "timeout"
    assert "SIGTERM" in proc.signals  # _terminate escalated
    # Generation bumped + persisted on the timeout arm (INV-6, the straggler fence).
    row = workflow_journal.get_run("run-hang")
    assert row is not None and row.generation == "2"
    # F10d: the wall-clock timeout marker is surfaced in warnings for observability.
    assert any("[wall-clock timeout]" in w for w in result.warnings)


@pytest.mark.asyncio
async def test_timeout_with_pipes_held_open_settles_and_closes_them(
    monkeypatch: pytest.MonkeyPatch,
):
    """A timed-out script whose pipes a process it started still holds settles as a timeout.

    The timeout arm cancels the readers, so it has to close the pipes as well,
    or that process blocks on its next write once the buffer fills.
    """
    monkeypatch.setattr(script_runner, "_reconcile_orphans", _noop_sweep)
    monkeypatch.setattr(script_runner, "WORKFLOW_SCRIPT_TIMEOUT", 0.1)
    monkeypatch.setattr(script_runner, "WORKFLOW_SCRIPT_TERM_GRACE", 0.05)
    proc = _HeldPipesProcess(wait_holds_for_pipes=True, exit_after=None)
    _install_fake_spawn(monkeypatch, proc)

    result = await asyncio.wait_for(
        run_script_workflow(_FakeScriptSpec(), {}, "run-timeout-held-pipes"), timeout=5.0
    )
    assert result.state == RunState.FAILED
    assert result.kind == "timeout"
    assert proc.signals == ["SIGTERM"]
    assert proc._transport.closed


@pytest.mark.asyncio
async def test_timeout_bound_helper_raises():
    """_await_exit_within_bound converts the elapsed bound into TimeoutBound."""
    proc = _FakeProcess(exit_rc=0, hang=True)
    with pytest.raises(TimeoutBound):
        await script_runner._await_exit_within_bound(proc, timeout=0.02)


# ---------------------------------------------------------------------------
# A4 — _terminate escalation (F7, Important #2)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_terminate_escalates_to_sigkill_when_uncooperative():
    """An uncooperative child (ignores SIGTERM) is escalated to SIGKILL and reaped."""
    proc = _FakeProcess(exit_rc=0, hang=True, uncooperative=True)
    await script_runner._terminate(proc, grace=0.05)
    assert proc.signals == ["SIGTERM", "SIGKILL"]
    assert proc.returncode == -9  # reaped after kill()


@pytest.mark.asyncio
async def test_terminate_cooperative_never_escalates():
    """A cooperative child settles on SIGTERM alone — kill() is never called."""
    proc = _FakeProcess(exit_rc=0, hang=True)
    await script_runner._terminate(proc, grace=0.05)
    assert proc.signals == ["SIGTERM"]
    assert proc.returncode == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("honours_sigterm", "signals", "rc"),
    [(True, ["SIGTERM"], -15), (False, ["SIGTERM", "SIGKILL"], -9)],
    ids=["honours-sigterm", "ignores-sigterm"],
)
async def test_terminate_settles_on_exit_while_pipes_are_held(
    monkeypatch: pytest.MonkeyPatch, honours_sigterm: bool, signals: List[str], rc: int
):
    """_terminate returns once the script exits, even if a process it started holds the pipes.

    From 3.11 ``wait()`` waits for pipe EOF too, so a ``wait()`` after SIGKILL
    could block for as long as that process lived, and so could cancel. The
    poll interval is stretched past the grace so a SIGTERM exit is only seen
    after the grace elapses, and must still not be followed by SIGKILL.
    """
    monkeypatch.setattr(script_runner, "_EXIT_POLL_INTERVAL", 10.0)
    proc = _HeldPipesProcess(
        wait_holds_for_pipes=True, exit_after=None, honours_sigterm=honours_sigterm
    )
    await asyncio.wait_for(script_runner._terminate(proc, grace=0.05), timeout=2.0)
    assert proc.signals == signals
    assert proc.returncode == rc


@pytest.mark.asyncio
async def test_terminate_does_not_spend_the_grace_after_a_sigterm_exit():
    """A script that exits on SIGTERM is reaped then, not when the grace runs out."""
    proc = _HeldPipesProcess(wait_holds_for_pipes=True, exit_after=None)
    await asyncio.wait_for(script_runner._terminate(proc, grace=5.0), timeout=1.0)
    assert proc.signals == ["SIGTERM"]
    assert proc.returncode == -15


@pytest.mark.asyncio
async def test_spawn_failure_returns_failed_never_raises(monkeypatch: pytest.MonkeyPatch):
    """F4: a spawn-time OSError is caught -> FAILED,kind=error; never raises.

    Module contract: only the lint gate and admission gates raise out of U4 —
    a spawn failure (e.g. the interpreter vanished) is a run failure, not an
    engine invariant violation.
    """
    monkeypatch.setattr(script_runner, "_reconcile_orphans", _noop_sweep)

    async def _boom_exec(*a, **k):
        raise FileNotFoundError("no such file: python3")

    monkeypatch.setattr(
        "cli_agent_orchestrator.services.script_runner.asyncio.create_subprocess_exec",
        _boom_exec,
    )
    result = await run_script_workflow(_FakeScriptSpec(), {}, "run-spawn-fail")
    assert result.state == RunState.FAILED
    assert result.kind == "error"
    assert any("spawn failed" in w for w in result.warnings)


@pytest.mark.asyncio
async def test_chatty_child_no_deadlock(monkeypatch: pytest.MonkeyPatch):
    """M2: a child writing > 1 MiB to stdout drains concurrently without deadlock."""
    big = b"x" * (1024 * 1024 + 500) + b'\nCAO_WORKFLOW_OUTPUT:{"done": true}\n'
    proc = _FakeProcess(exit_rc=0, stdout=big)
    _install_fake_spawn(monkeypatch, proc)
    result = await asyncio.wait_for(
        run_script_workflow(_FakeScriptSpec(), {}, "run-chatty"), timeout=5.0
    )
    assert result.state == RunState.COMPLETED
    # The sentinel is in the tail, so it survives the ring-buffer cap.
    assert result.output == {"done": True}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "wait_holds_for_pipes", [False, True], ids=["wait-returns-at-exit", "wait-holds-for-pipes"]
)
async def test_exit_with_pipes_held_open_completes(
    monkeypatch: pytest.MonkeyPatch, wait_holds_for_pipes: bool
):
    """A script that exits 0 while a process it started keeps stdout open completes.

    Before the fix, the 3.11+ ``wait()`` shape ran out the wall-clock bound and
    settled FAILED,kind=timeout with the output dropped, and the 3.10 shape
    blocked in the unbounded drain for as long as the pipes stayed open.
    """
    monkeypatch.setattr(script_runner, "_reconcile_orphans", _noop_sweep)
    monkeypatch.setattr(script_runner, "WORKFLOW_SCRIPT_TIMEOUT", 1.0)
    monkeypatch.setattr(script_runner, "WORKFLOW_SCRIPT_TERM_GRACE", 0.05)
    proc = _HeldPipesProcess(
        stdout=b'CAO_WORKFLOW_OUTPUT:{"ok": true}\n', wait_holds_for_pipes=wait_holds_for_pipes
    )
    _install_fake_spawn(monkeypatch, proc)

    result = await asyncio.wait_for(
        run_script_workflow(_FakeScriptSpec(), {}, "run-held-pipes"), timeout=5.0
    )
    assert result.state == RunState.COMPLETED
    assert result.kind is None
    assert result.output == {"ok": True}
    assert any("still open" in w for w in result.warnings)
    assert proc.signals == []  # an exited script is never signalled
    assert proc._transport.closed  # the held pipes are not left open in the server


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "wait_holds_for_pipes", [False, True], ids=["wait-returns-at-exit", "wait-holds-for-pipes"]
)
async def test_nonzero_exit_with_pipes_held_open_fails_with_warning(
    monkeypatch: pytest.MonkeyPatch, wait_holds_for_pipes: bool
):
    """A nonzero exit with the pipes held open settles FAILED,kind=error, not timeout."""
    monkeypatch.setattr(script_runner, "_reconcile_orphans", _noop_sweep)
    monkeypatch.setattr(script_runner, "WORKFLOW_SCRIPT_TIMEOUT", 1.0)
    monkeypatch.setattr(script_runner, "WORKFLOW_SCRIPT_TERM_GRACE", 0.05)
    proc = _HeldPipesProcess(stderr=b"boom\n", wait_holds_for_pipes=wait_holds_for_pipes, exit_rc=3)
    _install_fake_spawn(monkeypatch, proc)

    result = await asyncio.wait_for(
        run_script_workflow(_FakeScriptSpec(), {}, "run-held-pipes-rc3"), timeout=5.0
    )
    assert result.state == RunState.FAILED
    assert result.kind == "error"
    assert any("boom" in w for w in result.warnings)  # stderr tail surfaced
    assert any("still open" in w for w in result.warnings)
    assert proc.signals == []
    assert proc._transport.closed


@pytest.mark.asyncio
async def test_missing_transport_is_logged_and_not_reported_as_closed(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    """Without ``_transport`` the run still settles, and nothing claims the pipes were closed."""
    monkeypatch.setattr(script_runner, "_reconcile_orphans", _noop_sweep)
    monkeypatch.setattr(script_runner, "WORKFLOW_SCRIPT_TIMEOUT", 1.0)
    monkeypatch.setattr(script_runner, "WORKFLOW_SCRIPT_TERM_GRACE", 0.05)
    proc = _HeldPipesProcess(
        stdout=b'CAO_WORKFLOW_OUTPUT:{"ok": true}\n', wait_holds_for_pipes=True
    )
    del proc._transport
    _install_fake_spawn(monkeypatch, proc)

    with caplog.at_level(logging.WARNING, logger=script_runner.__name__):
        result = await asyncio.wait_for(
            run_script_workflow(_FakeScriptSpec(), {}, "run-held-pipes-no-transport"), timeout=5.0
        )
    assert result.state == RunState.COMPLETED
    assert result.output == {"ok": True}
    assert any("could not be closed" in w for w in result.warnings)
    assert not any("were closed" in w for w in result.warnings)
    assert any("has no _transport" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_close_pipes_closes_a_real_process_transport():
    """``_close_pipes`` reaches the transport of a real ``asyncio.subprocess.Process``.

    Every other test here hands the drive a fake with a ``_FakeTransport``, so
    they would keep passing if a Python release renamed the private attribute.
    asyncio closes the transport on its own once the child has exited and both
    pipes reach EOF, so the child starts a process that holds them, as a script
    that backgrounds something does.
    """
    holder_code = "import time; time.sleep(30)"
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import subprocess, sys; "
        f"p = subprocess.Popen([sys.executable, '-c', {holder_code!r}]); "
        "print(p.pid, flush=True)",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    holder_pid = int(await asyncio.wait_for(proc.stdout.readline(), timeout=10.0))
    try:
        for _ in range(500):
            if proc.returncode is not None:
                break
            await asyncio.sleep(0.01)
        assert proc.returncode == 0
        assert not proc._transport.is_closing()  # the holder keeps both pipes open

        assert script_runner._close_pipes(proc) is True
        assert proc._transport.is_closing()
    finally:
        try:
            os.kill(holder_pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


@pytest.mark.asyncio
async def test_exit_just_before_the_bound_is_not_a_timeout(monkeypatch: pytest.MonkeyPatch):
    """An exit asyncio recorded before the bound elapsed is not reported as a timeout.

    The poll interval is stretched past the bound so the exit lands while
    ``_wait_for_exit`` is between two ``returncode`` checks.
    """
    monkeypatch.setattr(script_runner, "_EXIT_POLL_INTERVAL", 10.0)
    proc = _HeldPipesProcess(wait_holds_for_pipes=True, exit_after=0.05)

    await script_runner._await_exit_within_bound(proc, timeout=0.3)
    assert proc.returncode == 0


# ---------------------------------------------------------------------------
# A3 — cancel_script_run
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_cancel_signal_first_order(monkeypatch: pytest.MonkeyPatch):
    """Signal-first order: gen bump -> terminate -> sweep -> journal CANCELLED."""
    order: List[str] = []

    async def _fake_sweep(run_id):
        order.append("sweep")

    monkeypatch.setattr(script_runner, "_reconcile_orphans", _fake_sweep)
    proc = _FakeProcess(exit_rc=0)

    orig_terminate = script_runner._terminate

    async def _tracked_terminate(process, grace):
        order.append("terminate")
        await orig_terminate(process, grace)

    monkeypatch.setattr(script_runner, "_terminate", _tracked_terminate)

    _seed_script_run("run-cancel", generation="1")
    record = _make_record("run-cancel", process=proc, generation="1")

    await cancel_script_run(record)
    assert order == ["terminate", "sweep"]
    assert record.state == RunState.CANCELLED
    assert record.finished_at is not None
    # Generation bumped + persisted (DR-11) BEFORE terminate.
    row = workflow_journal.get_run("run-cancel")
    assert row is not None and row.generation == "2"
    assert row.state == "cancelled"  # retained -> resumable for scripts


@pytest.mark.asyncio
async def test_cancel_journals_cancelled_before_settling_the_record(
    monkeypatch: pytest.MonkeyPatch,
):
    """Issue #1514, cancel arm: the record settles only after the journal write.

    The same two-store split applies as in ``_finalize``: a client that polled the
    status route to ``cancelled`` and then fetched ``/result`` could read
    ``running`` for the duration of the journal write. Positional assertion, no
    timing: when the row is written the record still reads RUNNING.
    """
    observed: dict = {}

    async def _fake_sweep(run_id):
        return None

    monkeypatch.setattr(script_runner, "_reconcile_orphans", _fake_sweep)
    real_update = workflow_journal.update_run_state

    def _spy(run_id, state, finished_at, *args, **kwargs):
        observed["state_at_write"] = record.state
        real_update(run_id, state, finished_at, *args, **kwargs)

    monkeypatch.setattr(workflow_journal, "update_run_state", _spy)

    _seed_script_run("run-cancel-publish", generation="1")
    record = _make_record("run-cancel-publish", process=_FakeProcess(exit_rc=0), generation="1")

    await cancel_script_run(record)

    assert observed["state_at_write"] == RunState.RUNNING
    assert record.state == RunState.CANCELLED
    row = workflow_journal.get_run("run-cancel-publish")
    assert row is not None and row.state == "cancelled"


@pytest.mark.asyncio
async def test_cancel_refuses_a_run_whose_finalize_has_started(monkeypatch: pytest.MonkeyPatch):
    """Issue #1514 P1-1: a settling run is terminal for cancel even while RUNNING.

    ``_finalize`` sets ``finished_at`` before awaiting the journal write, so the state
    still reads RUNNING during that write. Accepting a cancel there would overwrite the
    terminal row it just wrote, and a cancelled script run is resumable (BR-18), so a
    resume would run the script a second time.
    """
    from cli_agent_orchestrator.services import workflow_service

    called = []

    async def _sweep(run_id):
        called.append("sweep")

    monkeypatch.setattr(script_runner, "_reconcile_orphans", _sweep)
    _seed_script_run("run-settling", generation="1")
    record = _make_record("run-settling", process=_FakeProcess(exit_rc=0), generation="1")
    record.finished_at = script_runner._now()  # _finalize has begun; state is still RUNNING
    workflow_service.run_registry["run-settling"] = record

    await cancel_script_run(record)

    assert record.state == RunState.RUNNING
    assert called == []
    row = workflow_journal.get_run("run-settling")
    assert row is not None and row.state == "running"


@pytest.mark.asyncio
async def test_cancel_drive_race_drive_yields_to_cancelled(monkeypatch: pytest.MonkeyPatch):
    """F2: cancel wins a race with the drive's own exit interpretation.

    A cancel signals the process; the process then "exits" (rc != 0, as an
    unrelated SIGTERM-adjacent death would look). ``_drive_process`` must check
    ``record.cancelled`` BEFORE interpreting ``rc`` and defer to the CANCELLED
    result cancel_script_run already journaled — never overwrite it with
    FAILED.

    The cancel lands while the script is running: after the spawn, before the
    exit is read. A record that is already cancelled when the drive starts never
    spawns at all and does not reach that check.
    """
    monkeypatch.setattr(script_runner, "_reconcile_orphans", _noop_sweep)
    proc = _FakeProcess(exit_rc=1)  # would-be FAILED if cancel had not already fired
    captured = _install_fake_spawn(monkeypatch, proc)

    _seed_script_run("run-race", generation="1")
    record = _make_record("run-race", process=None, generation="1")
    from cli_agent_orchestrator.services import workflow_service

    workflow_service.run_registry["run-race"] = record
    env = script_runner._build_env("run-race", "1")

    async def _cancel_mid_flight():
        # Simulate cancel_script_run having already fired: signal + journal
        # CANCELLED, set the flag the drive must respect.
        record.cancelled = True
        record.state = RunState.CANCELLED
        record.finished_at = script_runner._now()
        await asyncio.to_thread(
            workflow_journal.update_run_state,
            "run-race",
            RunState.CANCELLED.value,
            record.finished_at,
        )

    process_wait = proc.wait

    async def _wait_while_cancel_lands() -> int:
        if not record.cancelled:
            await _cancel_mid_flight()
        return await process_wait()

    monkeypatch.setattr(proc, "wait", _wait_while_cancel_lands)
    result = await script_runner._drive_process(record, "/tmp/wf.py", env)

    assert "args" in captured, "the script must have been spawned before the cancel landed"
    assert proc.returncode == 1
    assert result.state == RunState.CANCELLED
    assert result.kind == "cancelled"
    row = workflow_journal.get_run("run-race")
    assert row is not None and row.state == "cancelled"  # drive did not overwrite it


@pytest.mark.asyncio
async def test_cancel_idempotent_second_is_noop(monkeypatch: pytest.MonkeyPatch):
    """BR-19: a second cancel on an already-cancelling record is a logged no-op."""
    monkeypatch.setattr(script_runner, "_reconcile_orphans", _noop_sweep)
    _seed_script_run("run-cancel2", generation="1")
    record = _make_record("run-cancel2", process=_FakeProcess(), generation="1")
    record.cancelled = True  # already cancelling
    await cancel_script_run(record)
    # No generation bump happened (the guard returned before step 1).
    row = workflow_journal.get_run("run-cancel2")
    assert row is not None and row.generation == "1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "terminal_state", [RunState.COMPLETED, RunState.FAILED, RunState.CANCELLED]
)
async def test_cancel_terminal_record_is_service_noop(
    monkeypatch: pytest.MonkeyPatch, terminal_state: RunState
):
    """Direct callers cannot rewrite a retained terminal record to CANCELLED."""

    async def _must_not_sweep(run_id):
        raise AssertionError("terminal run must return before cancellation work")

    monkeypatch.setattr(script_runner, "_reconcile_orphans", _must_not_sweep)
    _seed_script_run("run-terminal", state=terminal_state.value, generation="1")
    process = _FakeProcess()
    record = _make_record("run-terminal", process=process, generation="1")
    record.state = terminal_state
    record.finished_at = "2026-07-08T00:00:01Z"

    await cancel_script_run(record)

    row = workflow_journal.get_run("run-terminal")
    assert row is not None and row.state == terminal_state.value
    assert row.generation == "1"
    assert record.state == terminal_state
    assert record.cancelled is False
    assert process.signals == []


# ---------------------------------------------------------------------------
# A2 — resume admission + happy path
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_resume_absent_run_raises_keyerror():
    with pytest.raises(KeyError):
        await resume_script_run("nope")


@pytest.mark.asyncio
async def test_resume_live_run_raises_not_allowed(monkeypatch: pytest.MonkeyPatch):
    """Gate 2: a run made live through the REAL drive path -> ResumeNotAllowedError.

    Regression for b4c1 (double-drive): liveness must be established by the actual
    ``run_script_workflow`` drive registering into ``_active_drives`` — NOT by
    hand-seeding set membership. We spawn a never-exiting (hang) process so the
    run stays mid-drive, wait until the drive marks itself live, then attempt a
    concurrent resume and assert the 409. Finally we release the process so the
    drive task settles and clears the liveness mark.
    """
    from cli_agent_orchestrator.services import workflow_service

    monkeypatch.setattr(script_runner, "_reconcile_orphans", _noop_sweep)
    # Admission freezing is covered separately; avoid timing this liveness proof
    # against filesystem/profile discovery before the drive starts.
    monkeypatch.setattr(
        script_runner.manifest_freeze,
        "freeze_manifest",
        lambda **kwargs: script_runner.manifest_freeze.FrozenManifest(
            (lambda **kw: None)(**kwargs)
        ),
    )
    proc = _FakeProcess(exit_rc=0, hang=True)
    _install_fake_spawn(monkeypatch, proc)

    drive = asyncio.create_task(run_script_workflow(_FakeScriptSpec(), {}, "run-live"))
    try:
        # Wait for the real drive path to register liveness (never hand-seeded).
        for _ in range(200):
            if "run-live" in workflow_service._active_drives:
                break
            await asyncio.sleep(0.005)
        assert "run-live" in workflow_service._active_drives  # established by the drive

        with pytest.raises(ResumeNotAllowedError):
            await resume_script_run("run-live")
    finally:
        # Release the hang so the drive task finalizes and clears the mark.
        proc.terminate()
        await asyncio.wait_for(drive, timeout=5.0)
    assert "run-live" not in workflow_service._active_drives  # cleared on drive exit


@pytest.mark.asyncio
async def test_resume_toctou_second_concurrent_resume_rejected(monkeypatch: pytest.MonkeyPatch):
    """F5: a second concurrent resume is fenced even while the first is pre-spawn.

    Without marking ``_active_drives`` immediately after Gate 2, two resumes for
    the same run_id could both pass Gate 2 before either registers liveness (a
    TOCTOU double-drive). We block the FIRST resume inside a patched
    ``update_run_generation`` (after Gate 2 passes, before spawn — it runs via
    ``asyncio.to_thread``, so blocking with a plain ``threading.Event`` does not
    freeze the event loop) and assert a SECOND concurrent resume attempt hits
    Gate 2 and gets ``ResumeNotAllowedError`` while the first is still blocked.
    """
    import threading

    from cli_agent_orchestrator.services import workflow_service
    from cli_agent_orchestrator.services.workflow_service import update_run_generation

    _seed_script_run("run-toctou", state="failed", generation="1")

    first_blocked = threading.Event()
    release_first = threading.Event()

    def _blocking_update_run_generation(run_id, generation):
        first_blocked.set()
        release_first.wait(timeout=5.0)
        return update_run_generation(run_id, generation)

    monkeypatch.setattr(
        "cli_agent_orchestrator.services.workflow_service.update_run_generation",
        _blocking_update_run_generation,
    )

    first = asyncio.create_task(resume_script_run("run-toctou"))
    try:
        for _ in range(500):
            if first_blocked.is_set():
                break
            await asyncio.sleep(0.01)
        assert first_blocked.is_set()
        # The first resume passed Gate 2 and is now blocked pre-spawn — it must
        # already be marked live so a second concurrent resume is fenced.
        assert "run-toctou" in workflow_service._active_drives
        with pytest.raises(ResumeNotAllowedError):
            await resume_script_run("run-toctou")
    finally:
        release_first.set()
        # Let the first resume's drive (real spawn, mocked below) settle.
        proc = _FakeProcess(exit_rc=0)
        _install_fake_spawn(monkeypatch, proc)
        await asyncio.wait_for(first, timeout=5.0)
    assert "run-toctou" not in workflow_service._active_drives


@pytest.mark.asyncio
async def test_resume_refuses_cancel_already_in_progress(monkeypatch: pytest.MonkeyPatch):
    run_id = "resume-cancel-in-progress"
    _seed_script_run(run_id)
    record = ScriptRunRecord(
        run_id=run_id,
        workflow_name="wf",
        state=RunState.RUNNING,
        cancelled=False,
        current_step_id=None,
        step_states={},
        process=None,
        generation="1",
        started_at="2026-07-08T00:00:00Z",
        finished_at=None,
        tier="script",
    )
    script_runner.run_registry[run_id] = record
    sweeping = asyncio.Event()
    finish_sweep = asyncio.Event()

    async def paused_sweep(*args):
        sweeping.set()
        await finish_sweep.wait()

    async def unexpected_spawn(*args, **kwargs):
        pytest.fail("resume spawned while cancel was in progress")

    monkeypatch.setattr(script_runner, "_reconcile_orphans", paused_sweep)
    monkeypatch.setattr(script_runner.asyncio, "create_subprocess_exec", unexpected_spawn)
    cancel = asyncio.create_task(cancel_script_run(record))
    try:
        await asyncio.wait_for(sweeping.wait(), 5)
        assert record.cancelled and record.state == RunState.RUNNING
        assert workflow_journal.get_run(run_id).state == "running"
        with pytest.raises(ResumeNotAllowedError, match="cancelled or superseded"):
            await asyncio.wait_for(resume_script_run(run_id), 5)
    finally:
        finish_sweep.set()
        await asyncio.wait_for(cancel, 5)
    assert workflow_journal.get_run(run_id).state == "cancelled"


@pytest.mark.asyncio
@pytest.mark.parametrize("iteration", range(50))
async def test_resume_refuses_cancel_while_drive_finalized_and_sweep_pending(
    monkeypatch: pytest.MonkeyPatch, iteration: int
):
    from cli_agent_orchestrator.services import workflow_service

    run_id = f"cancel-sweep-pending-{iteration}"
    _seed_script_run(run_id)
    record = ScriptRunRecord(
        run_id=run_id,
        workflow_name="wf",
        state=RunState.RUNNING,
        cancelled=False,
        current_step_id=None,
        step_states={},
        process=None,
        generation="1",
        started_at="2026-07-08T00:00:00Z",
        finished_at=None,
        tier="script",
    )
    script_runner.run_registry[run_id] = record
    spawned = asyncio.Event()
    cancel_in_sweep = asyncio.Event()
    finish_sweep = asyncio.Event()
    spawns = []
    cancel_task = None

    async def fake_exec(*args, **kwargs):
        process = _FakeProcess(exit_rc=0, stdout=b"CAO_WORKFLOW_OUTPUT:null\n", hang=not spawns)
        spawns.append(process)
        spawned.set()
        return process

    async def paused_sweep(*args):
        if asyncio.current_task() is cancel_task:
            cancel_in_sweep.set()
            await finish_sweep.wait()

    monkeypatch.setattr(script_runner.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(script_runner, "_reconcile_orphans", paused_sweep)
    drive = asyncio.create_task(
        run_script_workflow_prepared(record, source="print('x')\n", env=build_env(run_id, "1", {}))
    )
    try:
        await asyncio.wait_for(spawned.wait(), 5)
        cancel_task = asyncio.create_task(cancel_script_run(record))
        await asyncio.wait_for(cancel_in_sweep.wait(), 5)
        assert (await asyncio.wait_for(drive, 5)).state == RunState.CANCELLED
        assert run_id not in workflow_service._active_drives
        assert record.state == RunState.CANCELLED
        assert workflow_journal.get_run(run_id).state == "cancelled"
        with pytest.raises(ResumeNotAllowedError, match="cancelled or superseded"):
            await asyncio.wait_for(resume_script_run(run_id), 5)
        assert len(spawns) == 1
    finally:
        finish_sweep.set()
        if cancel_task is not None:
            await asyncio.wait_for(cancel_task, 5)
    assert workflow_journal.get_run(run_id).state == "cancelled"
    assert run_id not in script_runner._cancels_in_progress


@pytest.mark.asyncio
@pytest.mark.parametrize("iteration", range(50))
async def test_resume_refuses_cancel_while_final_journal_write_pending(
    monkeypatch: pytest.MonkeyPatch, iteration: int
):
    run_id = f"cancel-journal-pending-{iteration}"
    _seed_script_run(run_id)
    record = ScriptRunRecord(
        run_id=run_id,
        workflow_name="wf",
        state=RunState.RUNNING,
        cancelled=False,
        current_step_id=None,
        step_states={},
        process=None,
        generation="1",
        started_at="2026-07-08T00:00:00Z",
        finished_at=None,
        tier="script",
    )
    script_runner.run_registry[run_id] = record
    monkeypatch.setattr(script_runner, "_reconcile_orphans", _noop_sweep)
    entered = threading.Event()
    release = threading.Event()
    original_update = workflow_journal.update_run_state
    spawned = []

    def paused_cancel_write(updated_run_id, state, finished_at, *args, **kwargs):
        if state == "cancelled" and threading.current_thread() is not threading.main_thread():
            entered.set()
            if not release.wait(5):
                raise TimeoutError("cancel journal write was not released")
        return original_update(updated_run_id, state, finished_at, *args, **kwargs)

    async def unexpected_spawn(*args, **kwargs):
        spawned.append(args)
        pytest.fail("resume spawned before cancellation finished")

    monkeypatch.setattr(workflow_journal, "update_run_state", paused_cancel_write)
    monkeypatch.setattr(script_runner.asyncio, "create_subprocess_exec", unexpected_spawn)
    cancel = asyncio.create_task(cancel_script_run(record))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        # Journal-first (issue #1514): while the cancel's journal write is in flight the
        # live record must still read RUNNING. Publishing CANCELLED first would let the
        # status route advertise a terminal state that /result (journal-authoritative)
        # cannot answer yet. Resume still refuses: it keys on ``cancelled``, not state.
        assert record.state == RunState.RUNNING
        assert workflow_journal.get_run(run_id).state == "running"
        with pytest.raises(ResumeNotAllowedError, match="cancelled or superseded"):
            await asyncio.wait_for(resume_script_run(run_id), 5)
        assert spawned == []
    finally:
        release.set()
        await asyncio.wait_for(cancel, 5)
    assert workflow_journal.get_run(run_id).state == "cancelled"
    assert run_id not in script_runner._cancels_in_progress


@pytest.mark.asyncio
async def test_resume_after_timeout_arm_refuses_a_later_cancel(monkeypatch: pytest.MonkeyPatch):
    from fastapi import HTTPException

    from cli_agent_orchestrator.api import main as api_main
    from cli_agent_orchestrator.services import workflow_service

    run_id = "resume-after-timeout-and-cancel"
    _seed_script_run(run_id)
    record = _make_record(run_id, process=None, generation="1")
    script_runner.run_registry[run_id] = record
    spawned = []
    drive_in_sweep = asyncio.Event()
    release_sweep = asyncio.Event()
    drive = None

    async def fake_exec(*args, **kwargs):
        process = _FakeProcess(exit_rc=0, stdout=b"CAO_WORKFLOW_OUTPUT:null\n", hang=not spawned)
        spawned.append(process)
        return process

    async def paused_drive_sweep(*args):
        if asyncio.current_task() is drive:
            drive_in_sweep.set()
            await release_sweep.wait()

    monkeypatch.setattr(script_runner.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(script_runner, "_reconcile_orphans", paused_drive_sweep)
    monkeypatch.setattr(script_runner, "WORKFLOW_SCRIPT_TIMEOUT", 0.2)
    drive = asyncio.create_task(
        run_script_workflow_prepared(record, source="print('x')\n", env=build_env(run_id, "1", {}))
    )
    try:
        await asyncio.wait_for(drive_in_sweep.wait(), 5)
        with pytest.raises(HTTPException, match="409: .*finishing"):
            await api_main.cancel_workflow_run_endpoint(run_id, [])
    finally:
        release_sweep.set()
    assert (await asyncio.wait_for(drive, 5)).state == RunState.FAILED
    assert not record.cancelled and record.state == RunState.FAILED
    assert workflow_journal.get_run(run_id).state == "failed"
    assert run_id not in script_runner._cancels_in_progress
    assert run_id not in workflow_service._active_drives
    assert (await asyncio.wait_for(resume_script_run(run_id), 5)).state == RunState.COMPLETED
    assert len(spawned) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("interruption", ["raises", "task-cancelled"])
async def test_resume_after_interrupted_cancel(monkeypatch: pytest.MonkeyPatch, interruption: str):
    run_id = f"resume-after-aborted-cancel-{interruption}"
    _seed_script_run(run_id)
    record = _make_record(run_id, process=None, generation="1")
    script_runner.run_registry[run_id] = record
    in_sweep = asyncio.Event()

    async def interrupted_sweep(*args):
        in_sweep.set()
        if interruption == "raises":
            raise RuntimeError("orphan sweep failed")
        await asyncio.Event().wait()

    monkeypatch.setattr(script_runner, "_reconcile_orphans", interrupted_sweep)
    cancel = asyncio.create_task(cancel_script_run(record))
    await asyncio.wait_for(in_sweep.wait(), 5)
    if interruption == "task-cancelled":
        assert run_id in script_runner._cancels_in_progress
        cancel.cancel()
    with pytest.raises((RuntimeError, asyncio.CancelledError)):
        await cancel
    assert record.cancelled and record.state == RunState.RUNNING
    assert run_id not in script_runner._cancels_in_progress
    monkeypatch.setattr(script_runner, "_reconcile_orphans", _noop_sweep)
    spawned = []

    async def fake_exec(*args, **kwargs):
        spawned.append(args)
        return _FakeProcess(exit_rc=0, stdout=b"CAO_WORKFLOW_OUTPUT:null\n")

    monkeypatch.setattr(script_runner.asyncio, "create_subprocess_exec", fake_exec)
    assert (await asyncio.wait_for(resume_script_run(run_id), 5)).state == RunState.COMPLETED
    assert len(spawned) == 1


@pytest.mark.parametrize("state,generation", [("cancelled", "9"), ("running", "2")])
def test_restore_generation_only_for_the_expected_cancelled_bump(state: str, generation: str):
    run_id = f"restore-guard-{state}"
    _seed_script_run(run_id, state=state, generation=generation)
    assert not workflow_journal.restore_generation_if_cancelled(run_id, "1", "2")
    assert workflow_journal.get_run(run_id).generation == generation


@pytest.mark.asyncio
async def test_resume_refuses_journal_fallback_cancel_during_admission(
    monkeypatch: pytest.MonkeyPatch,
):
    from cli_agent_orchestrator.api import main as api_main
    from cli_agent_orchestrator.services import workflow_service

    run_id = "resume-journal-fallback-cancel"
    _seed_script_run(run_id)
    assert run_id not in script_runner.run_registry
    entered = threading.Event()
    release = threading.Event()
    original_update = workflow_service.update_run_generation
    spawned = []

    def paused_update(updated_run_id, generation):
        entered.set()
        if not release.wait(5):
            raise TimeoutError("resume admission was not released")
        return original_update(updated_run_id, generation)

    async def unexpected_spawn(*args, **kwargs):
        spawned.append(args)
        pytest.fail("journal-fallback cancellation did not fence spawn")

    monkeypatch.setattr(workflow_service, "update_run_generation", paused_update)
    monkeypatch.setattr(script_runner.asyncio, "create_subprocess_exec", unexpected_spawn)
    resume = asyncio.create_task(resume_script_run(run_id))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        response = await api_main.cancel_workflow_run_endpoint(run_id, [])
        assert response["success"]
        assert workflow_journal.get_run(run_id).state == "cancelled"
    finally:
        release.set()
    with pytest.raises(ResumeNotAllowedError, match="cancelled or superseded"):
        await asyncio.wait_for(resume, 5)
    assert spawned == []
    assert workflow_journal.get_run(run_id).state == "cancelled"
    assert workflow_journal.get_run(run_id).generation == "1"


@pytest.mark.asyncio
async def test_resume_checks_cancellation_before_persisting_generation(
    monkeypatch: pytest.MonkeyPatch,
):
    from cli_agent_orchestrator.api import main as api_main
    from cli_agent_orchestrator.services import workflow_service

    run_id = "cancel-before-first-fence"
    _seed_script_run(run_id)
    entered = threading.Event()
    release = threading.Event()
    original_steps = workflow_journal.get_steps
    original_update = workflow_service.update_run_generation
    resume_bumps = []

    def paused_steps(updated_run_id):
        entered.set()
        if not release.wait(5):
            raise TimeoutError("resume gate was not released")
        return original_steps(updated_run_id)

    def tracked_update(updated_run_id, generation):
        resume_bumps.append(generation)
        return original_update(updated_run_id, generation)

    monkeypatch.setattr(workflow_journal, "get_steps", paused_steps)
    monkeypatch.setattr(workflow_service, "update_run_generation", tracked_update)
    resume = asyncio.create_task(resume_script_run(run_id))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        assert (await api_main.cancel_workflow_run_endpoint(run_id, []))["success"]
    finally:
        release.set()
    with pytest.raises(ResumeNotAllowedError, match="cancelled or superseded"):
        await asyncio.wait_for(resume, 5)
    assert resume_bumps == []
    assert workflow_journal.get_run(run_id).generation == "1"


@pytest.mark.asyncio
@pytest.mark.parametrize("interleaving", ["cancelled", "identity", "journal-generation"])
async def test_resume_rejects_defensive_admission_changes(
    monkeypatch: pytest.MonkeyPatch, interleaving: str
):
    run_id = f"defensive-fence-{interleaving}"
    _seed_script_run(run_id)
    record = ScriptRunRecord(
        run_id=run_id,
        workflow_name="wf",
        state=RunState.CANCELLED if interleaving == "cancelled" else RunState.RUNNING,
        cancelled=False,
        current_step_id=None,
        step_states={},
        process=None,
        generation="1",
        started_at="2026-07-08T00:00:00Z",
        finished_at=None,
        tier="script",
    )
    script_runner.run_registry[run_id] = record
    original_get_run = workflow_journal.get_run
    changed = []

    def changed_at_fence(updated_run_id):
        row = original_get_run(updated_run_id)
        if updated_run_id == run_id and run_id in script_runner._active_drives:
            if interleaving == "journal-generation":
                return dataclasses.replace(row, generation="9")
            if not changed:
                changed.append(True)
                if interleaving == "cancelled":
                    record.cancelled = True
                else:
                    script_runner.run_registry[run_id] = dataclasses.replace(record)
        return row

    async def unexpected_spawn(*args, **kwargs):
        pytest.fail("admission mutation was not fenced")

    monkeypatch.setattr(workflow_journal, "get_run", changed_at_fence)
    monkeypatch.setattr(script_runner.asyncio, "create_subprocess_exec", unexpected_spawn)
    with pytest.raises(ResumeNotAllowedError, match="cancelled or superseded"):
        await asyncio.wait_for(resume_script_run(run_id), 5)
    assert changed or interleaving == "journal-generation"


@pytest.mark.asyncio
async def test_resume_does_not_yield_between_final_check_and_spawn(monkeypatch: pytest.MonkeyPatch):
    from cli_agent_orchestrator.api import main as api_main
    from cli_agent_orchestrator.services import workflow_service

    run_id = "cancel-at-spawn"
    _seed_script_run(run_id, state="failed")
    original_registry = workflow_service.run_registry
    spawned_after_cancel = []
    cancels = []

    class NotifyingRegistry(dict):
        def __setitem__(self, key, value):
            super().__setitem__(key, value)
            if key == run_id:
                cancels.append(
                    asyncio.create_task(api_main.cancel_workflow_run_endpoint(run_id, []))
                )

    registry = NotifyingRegistry(original_registry)
    monkeypatch.setattr(script_runner, "run_registry", registry)
    monkeypatch.setattr(workflow_service, "run_registry", registry)
    monkeypatch.setattr(script_runner, "_reconcile_orphans", _noop_sweep)

    async def fake_exec(*args, **kwargs):
        spawned_after_cancel.append(registry[run_id].cancelled)
        return _FakeProcess(exit_rc=0, stdout=b"CAO_WORKFLOW_OUTPUT:null\n")

    monkeypatch.setattr(script_runner.asyncio, "create_subprocess_exec", fake_exec)
    try:
        await asyncio.wait_for(resume_script_run(run_id), 5)
        assert len(cancels) == 1
        await asyncio.wait_for(cancels[0], 5)
        assert spawned_after_cancel == [False]
    finally:
        original_registry.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("interleaving", ["cancel", "generation", "uncontested", "cancel-before"])
async def test_resume_admission_does_not_undo_cancel_or_superseding_generation(
    monkeypatch: pytest.MonkeyPatch, interleaving: str
):
    from cli_agent_orchestrator.api import main as api_main
    from cli_agent_orchestrator.services import workflow_service

    run_id = f"resume-admission-{interleaving}"
    _seed_script_run(run_id, state="running")
    record = ScriptRunRecord(
        run_id=run_id,
        workflow_name="wf",
        state=RunState.RUNNING,
        cancelled=False,
        current_step_id=None,
        step_states={},
        process=None,
        generation="1",
        started_at="2026-07-08T00:00:00Z",
        finished_at=None,
        tier="script",
    )
    script_runner.run_registry[run_id] = record
    monkeypatch.setattr(script_runner, "_reconcile_orphans", _noop_sweep)
    spawned = []

    async def fake_exec(*args, **kwargs):
        spawned.append(args)
        return _FakeProcess(exit_rc=0, stdout=b"CAO_WORKFLOW_OUTPUT:null\n")

    monkeypatch.setattr(script_runner.asyncio, "create_subprocess_exec", fake_exec)
    if interleaving == "cancel-before":
        response = await api_main.cancel_workflow_run_endpoint(run_id, [])
        assert response["success"]
        result = await resume_script_run(run_id)
        assert result.state == RunState.COMPLETED
        assert len(spawned) == 1
        return

    entered = threading.Event()
    release = threading.Event()
    original_update = workflow_service.update_run_generation

    def paused_update(updated_run_id, generation):
        entered.set()
        if not release.wait(5):
            raise TimeoutError("resume admission was not released")
        return original_update(updated_run_id, generation)

    monkeypatch.setattr(workflow_service, "update_run_generation", paused_update)
    resume = asyncio.create_task(resume_script_run(run_id))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        if interleaving == "cancel":
            monkeypatch.setattr(workflow_service, "update_run_generation", original_update)
            response = await api_main.cancel_workflow_run_endpoint(run_id, [])
            assert response["success"]
            assert workflow_journal.get_run(run_id).state == "cancelled"
        elif interleaving == "generation":
            with pytest.raises(ResumeNotAllowedError):
                await resume_script_run(run_id)
            record.generation = "3"
            original_update(run_id, "3")
        assert spawned == []
    finally:
        release.set()

    if interleaving == "uncontested":
        result = await asyncio.wait_for(resume, 5)
        assert result.state == RunState.COMPLETED
        assert len(spawned) == 1
    else:
        with pytest.raises(ResumeNotAllowedError, match="cancelled|superseded"):
            await asyncio.wait_for(resume, 5)
        assert spawned == []
        if interleaving == "cancel":
            assert workflow_journal.get_run(run_id).state == "cancelled"
            assert workflow_journal.get_run(run_id).generation == record.generation


@pytest.mark.asyncio
async def test_resume_traversal_run_id_rejected_no_file_written(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """B2: a traversal run_id is rejected (ValueError) before any path/exec use.

    A run_id like ``../../../tmp/evil`` must never reach ``_materialize_snapshot``
    where it would compose ``scratch/resume-{run_id}.py`` and get exec'd (arbitrary
    file write + code exec). The shared key validator rejects it at the top of
    ``resume_script_run`` — no snapshot file is created anywhere.
    """
    # Point the scratch root at an empty temp dir so we can assert nothing landed.
    scratch = tmp_path / "scratch"
    monkeypatch.setattr(script_runner, "WORKFLOW_SCRIPT_SCRATCH_DIR", scratch, raising=True)

    async def _boom_spawn(*a, **k):  # pragma: no cover — must never be reached
        raise AssertionError("spawn must not happen on a traversal run_id")

    monkeypatch.setattr(
        "cli_agent_orchestrator.services.script_runner.asyncio.create_subprocess_exec",
        _boom_spawn,
    )

    evil = "../../../tmp/evil"
    with pytest.raises(ValueError):
        await resume_script_run(evil)

    # No file was written outside (or inside) the scratch root — validation fired
    # before materialize, so the traversal target never exists.
    assert not (tmp_path / "tmp" / "evil").exists()
    assert not (Path("/tmp") / "evil.py").exists()
    if scratch.exists():
        assert list(scratch.iterdir()) == []


@pytest.mark.asyncio
async def test_resume_completed_run_not_resumable():
    """Gate 3: a COMPLETED run is terminal -> ResumeNotAllowedError (409)."""
    _seed_script_run("run-done", state="completed", generation="1")
    with pytest.raises(ResumeNotAllowedError):
        await resume_script_run("run-done")


@pytest.mark.asyncio
async def test_resume_corrupt_snapshot_raises_corrupt():
    """Gate 4: a spec_snapshot with no source -> ResumeCorruptError (422)."""
    workflow_journal.insert_run(
        run_id="run-corrupt",
        workflow_name="wf",
        spec_snapshot="{not valid json",
        inputs_json="{}",
        state="failed",
        started_at="2026-07-08T00:00:00Z",
        tier="script",
        generation="1",
    )
    with pytest.raises(ResumeCorruptError):
        await resume_script_run("run-corrupt")


@pytest.mark.asyncio
async def test_resume_happy_materializes_and_deletes_temp(monkeypatch: pytest.MonkeyPatch):
    """A FAILED script run resumes: bump+persist gen, exec a temp file, delete it."""
    monkeypatch.setattr(script_runner, "_reconcile_orphans", _noop_sweep)
    source = "print('resumed')\n"
    workflow_journal.insert_run(
        run_id="run-resume",
        workflow_name="wf",
        spec_snapshot=json.dumps(
            {"source": source, "path": "/tmp/wf.py", "working_directory": "/recorded/root"}
        ),
        inputs_json="{}",
        state="failed",
        started_at="2026-07-08T00:00:00Z",
        tier="script",
        generation="3",
    )
    proc = _FakeProcess(exit_rc=0, stdout=b"CAO_WORKFLOW_OUTPUT:null\n")
    captured = _install_fake_spawn(monkeypatch, proc)

    result = await resume_script_run("run-resume")
    assert result.state == RunState.COMPLETED
    # Generation bumped BEFORE spawn and persisted (INV-6): 3 -> 4.
    row = workflow_journal.get_run("run-resume")
    assert row is not None and row.generation == "4"
    # Resume env carries CAO_WORKFLOW_RESUME=1 + the bumped generation.
    env = captured["env"]
    assert env["CAO_WORKFLOW_RESUME"] == "1"
    assert env["CAO_WORKFLOW_GENERATION"] == "4"
    assert captured["cwd"] == "/recorded/root"
    assert script_runner.run_registry["run-resume"].working_directory == "/recorded/root"
    # The exec'd path is the engine-owned materialized temp file, NOT the on-disk
    # author file — and it is deleted in the finally after reap (BR-30).
    exec_path = captured["args"][1]
    assert exec_path.endswith("resume-run-resume.py")
    assert not Path(exec_path).exists()


@pytest.mark.asyncio
async def test_cancelled_queued_background_script_never_spawns_and_can_resume(monkeypatch):
    from cli_agent_orchestrator.api import main as api_main

    monkeypatch.setattr(script_runner, "_reconcile_orphans", _noop_sweep)
    semaphore = asyncio.Semaphore(1)
    monkeypatch.setattr(api_main, "_drive_semaphore", semaphore)
    spawned = []

    async def fake_exec(*args, **kwargs):
        spawned.append(args)
        return _FakeProcess(exit_rc=0, stdout=b"CAO_WORKFLOW_OUTPUT:null\n")

    monkeypatch.setattr(script_runner.asyncio, "create_subprocess_exec", fake_exec)
    source = "print('queued')\n"
    spec = SimpleNamespace(source=source)

    def admitted_record(run_id):
        workflow_journal.insert_run(
            run_id=run_id,
            workflow_name="wf",
            spec_snapshot=json.dumps({"source": source, "path": "wf.py"}),
            inputs_json="{}",
            state="running",
            started_at="2026-07-08T00:00:00Z",
            tier="script",
            generation="1",
        )
        record = ScriptRunRecord(
            run_id=run_id,
            workflow_name="wf",
            state=RunState.RUNNING,
            cancelled=False,
            current_step_id=None,
            step_states={},
            process=None,
            generation="1",
            started_at="2026-07-08T00:00:00Z",
            finished_at=None,
        )
        script_runner.run_registry[run_id] = record
        return record

    await semaphore.acquire()
    cancelled_record = admitted_record("queued-cancel")
    cancelled_task = asyncio.create_task(
        api_main._run_in_background(cancelled_record, spec, "queued-cancel", "script", {})
    )
    await asyncio.sleep(0)
    await cancel_script_run(cancelled_record)
    assert workflow_journal.get_run("queued-cancel").state == "cancelled"
    semaphore.release()
    await cancelled_task
    assert spawned == []
    assert workflow_journal.get_run("queued-cancel").state == "cancelled"

    await semaphore.acquire()
    normal_record = admitted_record("queued-normal")
    normal_task = asyncio.create_task(
        api_main._run_in_background(normal_record, spec, "queued-normal", "script", {})
    )
    await asyncio.sleep(0)
    assert spawned == []
    semaphore.release()
    await normal_task
    assert len(spawned) == 1
    assert workflow_journal.get_run("queued-normal").state == "completed"

    result = await resume_script_run("queued-cancel")
    assert result.state == RunState.COMPLETED
    assert len(spawned) == 2
    assert workflow_journal.get_run("queued-cancel").state == "completed"


@pytest.mark.asyncio
async def test_superseded_queued_background_script_does_not_spawn(monkeypatch):
    from cli_agent_orchestrator.api import main as api_main

    monkeypatch.setattr(script_runner, "_reconcile_orphans", _noop_sweep)
    semaphore = asyncio.Semaphore(1)
    monkeypatch.setattr(api_main, "_drive_semaphore", semaphore)
    spawned = []

    async def fake_exec(*args, **kwargs):
        spawned.append(args)
        return _FakeProcess(exit_rc=0, stdout=b"CAO_WORKFLOW_OUTPUT:null\n")

    monkeypatch.setattr(script_runner.asyncio, "create_subprocess_exec", fake_exec)
    run_id = "queued-superseded"
    source = "print('queued')\n"
    workflow_journal.insert_run(
        run_id=run_id,
        workflow_name="wf",
        spec_snapshot=json.dumps({"source": source, "path": "wf.py"}),
        inputs_json="{}",
        state="running",
        started_at="2026-07-08T00:00:00Z",
        tier="script",
        generation="1",
    )
    record = ScriptRunRecord(
        run_id=run_id,
        workflow_name="wf",
        state=RunState.RUNNING,
        cancelled=False,
        current_step_id=None,
        step_states={},
        process=None,
        generation="1",
        started_at="2026-07-08T00:00:00Z",
        finished_at=None,
    )
    script_runner.run_registry[run_id] = record

    await semaphore.acquire()
    queued_task = asyncio.create_task(
        api_main._run_in_background(record, SimpleNamespace(source=source), run_id, "script", {})
    )
    await asyncio.sleep(0)
    resumed = await resume_script_run(run_id)
    assert resumed.state == RunState.COMPLETED
    assert len(spawned) == 1
    semaphore.release()
    await queued_task
    assert len(spawned) == 1
    assert workflow_journal.get_run(run_id).state == "completed"


@pytest.mark.asyncio
async def test_background_drive_clears_the_held_admission_block(monkeypatch):
    from cli_agent_orchestrator.api import main as api_main
    from cli_agent_orchestrator.services import frozen_run_memory

    monkeypatch.setattr(script_runner, "_reconcile_orphans", _noop_sweep)
    spawned = []

    async def fake_exec(*args, **kwargs):
        spawned.append(args)
        return _FakeProcess(exit_rc=0, stdout=b"CAO_WORKFLOW_OUTPUT:null\n")

    monkeypatch.setattr(script_runner.asyncio, "create_subprocess_exec", fake_exec)
    run_id = "queued-held-admission"
    record = ScriptRunRecord(
        run_id=run_id,
        workflow_name="wf",
        state=RunState.RUNNING,
        cancelled=True,
        current_step_id=None,
        step_states={},
        process=None,
        generation="1",
        started_at="2026-07-08T00:00:00Z",
        finished_at=None,
    )
    script_runner.run_registry[run_id] = record
    frozen_run_memory.hold_admission(run_id, "<cao-memory>admitted</cao-memory>")

    await api_main._run_in_background(
        record, SimpleNamespace(source="print('queued')\n"), run_id, "script", {}
    )

    assert spawned == []
    assert run_id not in frozen_run_memory._admission_blocks


@pytest.mark.asyncio
async def test_queued_background_script_does_not_spawn_during_long_resume(monkeypatch, caplog):
    from cli_agent_orchestrator.api import main as api_main
    from cli_agent_orchestrator.services import workflow_service

    monkeypatch.setattr(script_runner, "_reconcile_orphans", _noop_sweep)
    semaphore = asyncio.Semaphore(1)
    monkeypatch.setattr(api_main, "_drive_semaphore", semaphore)
    monkeypatch.setattr(api_main, "_QUEUED_CLAIM_WAIT_SECONDS", 60)
    caplog.set_level(logging.INFO)
    process_started = asyncio.Event()
    release_process = asyncio.Event()
    spawned = []

    async def fake_exec(*args, **kwargs):
        spawned.append(args)
        process_started.set()
        await release_process.wait()
        return _FakeProcess(exit_rc=0, stdout=b"CAO_WORKFLOW_OUTPUT:null\n")

    monkeypatch.setattr(script_runner.asyncio, "create_subprocess_exec", fake_exec)
    run_id = "queued-resume-admission"
    source = "print('queued')\n"
    workflow_journal.insert_run(
        run_id=run_id,
        workflow_name="wf",
        spec_snapshot=json.dumps({"source": source, "path": "wf.py"}),
        inputs_json="{}",
        state="running",
        started_at="2026-07-08T00:00:00Z",
        tier="script",
        generation="1",
    )
    record = ScriptRunRecord(
        run_id=run_id,
        workflow_name="wf",
        state=RunState.RUNNING,
        cancelled=False,
        current_step_id=None,
        step_states={},
        process=None,
        generation="1",
        started_at="2026-07-08T00:00:00Z",
        finished_at=None,
    )
    script_runner.run_registry[run_id] = record
    entered = threading.Event()
    proceed = threading.Event()
    original_update = workflow_service.update_run_generation

    def paused_update(*args):
        entered.set()
        if not proceed.wait(timeout=10):
            raise TimeoutError("resume admission was not released")
        return original_update(*args)

    monkeypatch.setattr(workflow_service, "update_run_generation", paused_update)
    await semaphore.acquire()
    queued_task = asyncio.create_task(
        api_main._run_in_background(record, SimpleNamespace(source=source), run_id, "script", {})
    )
    await asyncio.sleep(0)
    resume_task = asyncio.create_task(resume_script_run(run_id))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        assert run_id in workflow_service._active_drives
        assert script_runner.run_registry[run_id] is record
        assert workflow_journal.get_run(run_id).generation == "1"
        semaphore.release()
        assert not queued_task.done()
        assert spawned == []
    finally:
        proceed.set()
    try:
        await asyncio.wait_for(process_started.wait(), 5)
        await asyncio.wait_for(queued_task, 3)
        queued_finished_first = not resume_task.done()
        row_at_skip = workflow_journal.get_run(run_id).state
        registry_swapped = script_runner.run_registry[run_id] is not record
    finally:
        release_process.set()
    resumed = await asyncio.wait_for(resume_task, 5)
    assert queued_finished_first
    assert registry_swapped
    assert "skipped queued spawn: record superseded" in caplog.text
    assert row_at_skip == "running"
    assert resumed.state == RunState.COMPLETED
    assert len(spawned) == 1


@pytest.mark.asyncio
async def test_queued_background_script_spawns_if_resume_admission_fails(monkeypatch):
    from cli_agent_orchestrator.api import main as api_main

    monkeypatch.setattr(script_runner, "_reconcile_orphans", _noop_sweep)
    semaphore = asyncio.Semaphore(1)
    monkeypatch.setattr(api_main, "_drive_semaphore", semaphore)
    spawned = []

    async def fake_exec(*args, **kwargs):
        spawned.append(args)
        return _FakeProcess(exit_rc=0, stdout=b"CAO_WORKFLOW_OUTPUT:null\n")

    monkeypatch.setattr(script_runner.asyncio, "create_subprocess_exec", fake_exec)
    run_id = "queued-failed-resume"
    source = "print('queued')\n"
    workflow_journal.insert_run(
        run_id=run_id,
        workflow_name="wf",
        spec_snapshot=json.dumps({"source": source, "path": "wf.py"}),
        inputs_json="{}",
        state="running",
        started_at="2026-07-08T00:00:00Z",
        tier="script",
        generation="1",
    )
    record = ScriptRunRecord(
        run_id=run_id,
        workflow_name="wf",
        state=RunState.RUNNING,
        cancelled=False,
        current_step_id=None,
        step_states={},
        process=None,
        generation="1",
        started_at="2026-07-08T00:00:00Z",
        finished_at=None,
    )
    script_runner.run_registry[run_id] = record
    entered = threading.Event()
    proceed = threading.Event()
    original_get_steps = workflow_journal.get_steps

    def paused_get_steps(queried_id):
        entered.set()
        if not proceed.wait(timeout=10):
            raise TimeoutError("resume admission was not released")
        return original_get_steps(queried_id)

    monkeypatch.setattr(workflow_journal, "get_steps", paused_get_steps)
    await semaphore.acquire()
    queued_task = asyncio.create_task(
        api_main._run_in_background(record, SimpleNamespace(source=source), run_id, "script", {})
    )
    await asyncio.sleep(0)
    resume_task = asyncio.create_task(resume_script_run(run_id, {"no-such-step": "rerun"}))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        semaphore.release()
        await asyncio.sleep(0.05)
    finally:
        proceed.set()
    with pytest.raises(ValueError, match="no-such-step"):
        await asyncio.wait_for(resume_task, 5)
    await asyncio.wait_for(queued_task, 5)
    assert len(spawned) == 1
    assert workflow_journal.get_run(run_id).state == "completed"


@pytest.mark.asyncio
async def test_queued_background_script_claim_wait_is_bounded(monkeypatch):
    from cli_agent_orchestrator.api import main as api_main
    from cli_agent_orchestrator.services import workflow_service

    monkeypatch.setattr(api_main, "_QUEUED_CLAIM_WAIT_SECONDS", 0.03, raising=False)
    spawned = []

    async def fake_exec(*args, **kwargs):
        spawned.append(args)
        return _FakeProcess(exit_rc=0, stdout=b"CAO_WORKFLOW_OUTPUT:null\n")

    monkeypatch.setattr(script_runner.asyncio, "create_subprocess_exec", fake_exec)
    run_id = "queued-stuck-claim"
    workflow_journal.insert_run(
        run_id=run_id,
        workflow_name="wf",
        spec_snapshot=json.dumps({"source": "print('queued')\n", "path": "wf.py"}),
        inputs_json="{}",
        state="running",
        started_at="2026-07-08T00:00:00Z",
        tier="script",
        generation="1",
    )
    record = ScriptRunRecord(
        run_id=run_id,
        workflow_name="wf",
        state=RunState.RUNNING,
        cancelled=False,
        current_step_id=None,
        step_states={},
        process=None,
        generation="1",
        started_at="2026-07-08T00:00:00Z",
        finished_at=None,
    )
    script_runner.run_registry[run_id] = record
    entered = threading.Event()
    proceed = threading.Event()
    original_get_steps = workflow_journal.get_steps

    def paused_get_steps(queried_id):
        entered.set()
        if not proceed.wait(timeout=10):
            raise TimeoutError("resume admission was not released")
        return original_get_steps(queried_id)

    monkeypatch.setattr(workflow_journal, "get_steps", paused_get_steps)
    semaphore = asyncio.Semaphore(1)
    monkeypatch.setattr(api_main, "_drive_semaphore", semaphore)
    await semaphore.acquire()
    queued_task = asyncio.create_task(
        api_main._run_in_background(
            record, SimpleNamespace(source="print('queued')\n"), run_id, "script", {}
        )
    )
    await asyncio.sleep(0)
    resume_task = asyncio.create_task(resume_script_run(run_id, {"no-such-step": "rerun"}))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        semaphore.release()
        await asyncio.wait_for(queued_task, 2)
        journal_at_bound = workflow_journal.get_run(run_id).state
        status_at_bound = workflow_service.get_run_status(run_id).state
    finally:
        proceed.set()
    with pytest.raises(ValueError, match="no-such-step"):
        await asyncio.wait_for(resume_task, 5)
    assert spawned == []
    assert journal_at_bound == "running"
    assert status_at_bound == RunState.RUNNING
    assert workflow_service.get_run_status(run_id).state == RunState.RUNNING
    recovered = await resume_script_run(run_id)
    assert recovered.state == RunState.COMPLETED
    assert len(spawned) == 1


@pytest.mark.asyncio
async def test_queued_background_script_claims_without_scheduling_gap(monkeypatch):
    from cli_agent_orchestrator.api import main as api_main

    monkeypatch.setattr(script_runner, "_reconcile_orphans", _noop_sweep)
    spawned = []

    async def fake_exec(*args, **kwargs):
        spawned.append(args)
        return _FakeProcess(exit_rc=0, stdout=b"CAO_WORKFLOW_OUTPUT:null\n")

    monkeypatch.setattr(script_runner.asyncio, "create_subprocess_exec", fake_exec)
    run_id = "queued-no-gap"
    source = "print('queued')\n"
    workflow_journal.insert_run(
        run_id=run_id,
        workflow_name="wf",
        spec_snapshot=json.dumps({"source": source, "path": "wf.py"}),
        inputs_json="{}",
        state="running",
        started_at="2026-07-08T00:00:00Z",
        tier="script",
        generation="1",
    )
    record = ScriptRunRecord(
        run_id=run_id,
        workflow_name="wf",
        state=RunState.RUNNING,
        cancelled=False,
        current_step_id=None,
        step_states={},
        process=None,
        generation="1",
        started_at="2026-07-08T00:00:00Z",
        finished_at=None,
    )
    script_runner.run_registry[run_id] = record
    original_get_run = workflow_journal.get_run
    original_prepared = script_runner.run_script_workflow_prepared
    scheduler_ran = []

    def schedule_competitor(queried_id):
        if not scheduler_ran:
            asyncio.get_running_loop().call_soon(scheduler_ran.append, True)
        return original_get_run(queried_id)

    async def check_prepared(*args, **kwargs):
        assert not scheduler_ran
        return await original_prepared(*args, **kwargs)

    monkeypatch.setattr(workflow_journal, "get_run", schedule_competitor)
    monkeypatch.setattr(script_runner, "run_script_workflow_prepared", check_prepared)
    await asyncio.wait_for(
        api_main._run_in_background(record, SimpleNamespace(source=source), run_id, "script", {}),
        5,
    )
    assert scheduler_ran
    assert len(spawned) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "superseded_by",
    [
        "cancelled",
        "record_state",
        "record_generation",
        "registry",
        "journal_missing",
        "journal_state",
        "journal_generation",
    ],
)
async def test_queued_background_script_rechecks_each_admission_condition(
    monkeypatch, superseded_by
):
    from cli_agent_orchestrator.api import main as api_main
    from cli_agent_orchestrator.services import workflow_service

    semaphore = asyncio.Semaphore(1)
    monkeypatch.setattr(api_main, "_drive_semaphore", semaphore)
    spawned = []

    async def fake_exec(*args, **kwargs):
        spawned.append(args)
        return _FakeProcess(exit_rc=0, stdout=b"CAO_WORKFLOW_OUTPUT:null\n")

    monkeypatch.setattr(script_runner.asyncio, "create_subprocess_exec", fake_exec)
    run_id = "queued-recheck"
    source = "print('queued')\n"
    workflow_journal.insert_run(
        run_id=run_id,
        workflow_name="wf",
        spec_snapshot=json.dumps({"source": source, "path": "wf.py"}),
        inputs_json="{}",
        state="running",
        started_at="2026-07-08T00:00:00Z",
        tier="script",
        generation="1",
    )
    record = ScriptRunRecord(
        run_id=run_id,
        workflow_name="wf",
        state=RunState.RUNNING,
        cancelled=False,
        current_step_id=None,
        step_states={},
        process=None,
        generation="1",
        started_at="2026-07-08T00:00:00Z",
        finished_at=None,
    )
    script_runner.run_registry[run_id] = record
    await semaphore.acquire()
    queued_task = asyncio.create_task(
        api_main._run_in_background(record, SimpleNamespace(source=source), run_id, "script", {})
    )
    await asyncio.sleep(0)
    if superseded_by == "cancelled":
        record.cancelled = True
    elif superseded_by == "record_state":
        record.state = RunState.CANCELLED
    elif superseded_by == "record_generation":
        record.generation = "2"
    elif superseded_by == "registry":
        script_runner.run_registry[run_id] = object()
    elif superseded_by == "journal_missing":
        monkeypatch.setattr(workflow_journal, "get_run", lambda run_id: None)
    elif superseded_by == "journal_state":
        workflow_journal.update_run_state(run_id, "cancelled", None)
    elif superseded_by == "journal_generation":
        workflow_service.update_run_generation(run_id, "2")
    semaphore.release()
    await asyncio.wait_for(queued_task, 5)
    assert spawned == []


@pytest.mark.asyncio
async def test_queued_background_script_journal_recheck_failure_still_spawns(monkeypatch, caplog):
    from cli_agent_orchestrator.api import main as api_main

    semaphore = asyncio.Semaphore(1)
    monkeypatch.setattr(api_main, "_drive_semaphore", semaphore)
    spawned = []

    async def fake_exec(*args, **kwargs):
        spawned.append(args)
        return _FakeProcess(exit_rc=0, stdout=b"CAO_WORKFLOW_OUTPUT:null\n")

    monkeypatch.setattr(script_runner.asyncio, "create_subprocess_exec", fake_exec)
    run_id = "queued-journal-error"
    source = "print('queued')\n"
    workflow_journal.insert_run(
        run_id=run_id,
        workflow_name="wf",
        spec_snapshot=json.dumps({"source": source, "path": "wf.py"}),
        inputs_json="{}",
        state="running",
        started_at="2026-07-08T00:00:00Z",
        tier="script",
        generation="1",
    )
    record = ScriptRunRecord(
        run_id=run_id,
        workflow_name="wf",
        state=RunState.RUNNING,
        cancelled=False,
        current_step_id=None,
        step_states={},
        process=None,
        generation="1",
        started_at="2026-07-08T00:00:00Z",
        finished_at=None,
    )
    script_runner.run_registry[run_id] = record
    original_get_run = workflow_journal.get_run
    calls = 0

    def transient_get_run(queried_id):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("transient journal read failure")
        return original_get_run(queried_id)

    monkeypatch.setattr(workflow_journal, "get_run", transient_get_run)
    await semaphore.acquire()
    queued_task = asyncio.create_task(
        api_main._run_in_background(record, SimpleNamespace(source=source), run_id, "script", {})
    )
    await asyncio.sleep(0)
    semaphore.release()
    with caplog.at_level(logging.WARNING):
        await asyncio.wait_for(queued_task, 5)
    assert "journal recheck failed" in caplog.text
    assert len(spawned) == 1
    assert original_get_run(run_id).state == "completed"


@pytest.mark.asyncio
async def test_resume_reads_inputs_json_and_delivers_verbatim(monkeypatch: pytest.MonkeyPatch):
    """FR-A6/REL-A1: resume reads the journaled inputs_json and delivers it to
    _build_env VERBATIM (byte-identical replay), with NO re-validation."""
    monkeypatch.setattr(script_runner, "_reconcile_orphans", _noop_sweep)
    # The journaled RESOLVED map from the original run.
    journaled = {"topic": "birds", "count": 3}
    workflow_journal.insert_run(
        run_id="run-inputs",
        workflow_name="wf",
        spec_snapshot=json.dumps({"source": "print('x')\n", "path": "/tmp/wf.py"}),
        inputs_json=json.dumps(journaled),
        state="failed",
        started_at="2026-07-08T00:00:00Z",
        tier="script",
        generation="1",
    )
    proc = _FakeProcess(exit_rc=0, stdout=b"CAO_WORKFLOW_OUTPUT:null\n")
    captured = _install_fake_spawn(monkeypatch, proc)

    result = await resume_script_run("run-inputs")
    assert result.state == RunState.COMPLETED
    # The re-delivered CAO_WORKFLOW_INPUTS is the SAME bytes _build_env would emit
    # for the journaled map — deterministic replay (compact json.dumps).
    env = captured["env"]
    assert env["CAO_WORKFLOW_INPUTS"] == json.dumps(journaled, separators=(",", ":"))
    assert env["CAO_WORKFLOW_RESUME"] == "1"


@pytest.mark.asyncio
async def test_resume_malformed_inputs_json_degrades_to_empty(monkeypatch: pytest.MonkeyPatch):
    """A corrupt inputs_json degrades to {} on resume (delivers what it can),
    never aborting the resume — the snapshot source is still valid."""
    monkeypatch.setattr(script_runner, "_reconcile_orphans", _noop_sweep)
    workflow_journal.insert_run(
        run_id="run-badinputs",
        workflow_name="wf",
        spec_snapshot=json.dumps({"source": "print('x')\n", "path": "/tmp/wf.py"}),
        inputs_json="[not, a, dict]",  # non-object -> degrade to {}
        state="failed",
        started_at="2026-07-08T00:00:00Z",
        tier="script",
        generation="1",
    )
    proc = _FakeProcess(exit_rc=0, stdout=b"CAO_WORKFLOW_OUTPUT:null\n")
    captured = _install_fake_spawn(monkeypatch, proc)

    result = await resume_script_run("run-badinputs")
    assert result.state == RunState.COMPLETED
    assert captured["env"]["CAO_WORKFLOW_INPUTS"] == "{}"


# ---------------------------------------------------------------------------
# Resume gate 7 — the working-directory root is still the approved one
# (#827 criterion 2, "a running OR RESUMED script run"; ask 3 on PR #1051)
# ---------------------------------------------------------------------------


def _resumable_run_bound_to(monkeypatch, tmp_path, run_id: str, root) -> None:
    """Seed a resumable, APPROVED script run whose admission record binds ``root``'s real identity.

    Approval enforcement is turned back ON for these tests (the module fixture turns it off), because
    gate 7 only applies while it is on -- and it is turned on through the real setting, so the
    predicate under test is the production one.
    """
    from cli_agent_orchestrator.services import (
        approval_store,
        launch_guard,
        manifest_freeze,
        settings_service,
    )
    from cli_agent_orchestrator.utils import git_baseline

    assert git_baseline.derive_baseline(str(root)).get("repository") is False, (
        "fixture assumption broken: this root must be outside Git so its recorded identity is the "
        "device/inode pair rather than a commit"
    )
    settings_service.SETTINGS_FILE.write_text(json.dumps({"workflow": {"require_approval": True}}))
    monkeypatch.setattr(approval_store, "approval_state", lambda plan: approval_store.APPROVED)
    monkeypatch.setattr(launch_guard.agent_profiles, "list_agent_profiles", lambda: [])
    monkeypatch.setattr(settings_service, "is_memory_enabled", lambda: False)

    frozen = manifest_freeze.freeze_manifest(source_hash="h", inputs={}, cwd=str(root))
    assert frozen.root_identity is not None and frozen.root_identity["bound"] is True
    guard = launch_guard.capture(profile_set=frozen.profile_set, root_identity=frozen.root_identity)
    workflow_journal.insert_run(
        run_id=run_id,
        workflow_name="wf",
        spec_snapshot=json.dumps(
            {
                "source": "print('resumed')\n",
                "path": "/tmp/wf.py",
                "working_directory": str(root),
                "launch_guard": guard,
            }
        ),
        inputs_json="{}",
        state="failed",
        started_at="2026-07-08T00:00:00Z",
        tier="script",
        generation="3",
        manifest_json=frozen.manifest_json,
    )


@pytest.mark.asyncio
async def test_resume_with_a_replaced_root_is_refused_before_anything_is_bumped(
    monkeypatch, tmp_path
):
    """THE DEFECT ask 3 names. Nothing compared the root at resume, so nothing refused this.

    The first root comparison lived in ``run_agent_step``, which a RESUME reaches only when it starts
    a NEW agent step. So a resume into a replacement directory ran the script code before that step
    there, and a resume whose remaining agent steps are ALL REPLAYS ran to completion there -- a
    replayed step returns before ``run_agent_step`` is ever called.

    Gate 6 above cannot catch it: it compares the ``plan_id`` already frozen on the row and never
    recomputes it, so the replaced root's pair is in the identifier the resume REUSES.

    The refusal must also leave nothing behind, which is why the generation and the spawn are both
    asserted: the bump fences out any still-live process for this run, so bumping and then refusing
    would kill a possibly-healthy run on behalf of a resume that was itself rejected.
    """
    monkeypatch.setattr(script_runner, "_reconcile_orphans", _noop_sweep)
    root = tmp_path / "work"
    root.mkdir()
    _resumable_run_bound_to(monkeypatch, tmp_path, "run-root-swapped", root)
    spawned = _install_fake_spawn(monkeypatch, _FakeProcess(exit_rc=0))

    root.rename(tmp_path / "moved-away")
    (tmp_path / "work").mkdir()

    from cli_agent_orchestrator.services.launch_guard import PlanInputsChangedError

    with pytest.raises(PlanInputsChangedError, match="path is unchanged"):
        await resume_script_run("run-root-swapped")

    row = workflow_journal.get_run("run-root-swapped")
    assert row is not None and row.generation == "3", (
        "the generation was bumped by a resume that was then refused, fencing out any still-live "
        "process for this run"
    )
    assert spawned == {}, "a refused resume spawned the script anyway"
    assert "run-root-swapped" not in script_runner._active_drives


@pytest.mark.asyncio
async def test_resume_with_the_root_intact_is_unchanged(monkeypatch, tmp_path):
    """The false-positive direction. Gate 7 must be invisible to every ordinary resume.

    A gate that refused a resume whose directory never moved would be worse than the hole it closes:
    the operator cannot restore an identity that was never lost, and the run is not resumable by any
    other route.
    """
    monkeypatch.setattr(script_runner, "_reconcile_orphans", _noop_sweep)
    root = tmp_path / "work"
    root.mkdir()
    _resumable_run_bound_to(monkeypatch, tmp_path, "run-root-intact", root)
    proc = _FakeProcess(exit_rc=0, stdout=b"CAO_WORKFLOW_OUTPUT:null\n")
    captured = _install_fake_spawn(monkeypatch, proc)

    result = await resume_script_run("run-root-intact")

    assert result.state == RunState.COMPLETED
    row = workflow_journal.get_run("run-root-intact")
    assert row is not None and row.generation == "4"
    assert captured["cwd"] == str(root)
    assert captured["env"]["CAO_WORKFLOW_RESUME"] == "1"


@pytest.mark.asyncio
async def test_resume_preserves_frozen_plan_after_operator_policy_changes(monkeypatch, tmp_path):
    from cli_agent_orchestrator.services import approval_store, manifest_freeze, settings_service

    monkeypatch.setattr(script_runner, "_reconcile_orphans", _noop_sweep)
    root = tmp_path / "work"
    root.mkdir()
    _resumable_run_bound_to(monkeypatch, tmp_path, "run-policy-frozen", root)
    frozen = workflow_journal.get_run("run-policy-frozen")
    assert frozen is not None and frozen.manifest_json is not None
    frozen_plan = json.loads(frozen.manifest_json)["plan_id"]
    settings_service.SETTINGS_FILE.write_text(
        json.dumps(
            {
                "workflow": {"require_approval": True},
                "ephemeral": {"workflow_tool_ceiling": ["fs_read"]},
                "model_tiers": {"claude_code": {"small": "new-model"}},
            }
        )
    )
    monkeypatch.setattr(
        manifest_freeze,
        "freeze_manifest",
        lambda **kwargs: pytest.fail("resume must not recompute a plan"),
    )
    seen = []

    def approved(plan):
        seen.append(plan)
        return approval_store.APPROVED

    monkeypatch.setattr(approval_store, "approval_state", approved)
    _install_fake_spawn(monkeypatch, _FakeProcess(exit_rc=0, stdout=b"CAO_WORKFLOW_OUTPUT:null\n"))
    result = await resume_script_run("run-policy-frozen")
    assert result.state == RunState.COMPLETED
    assert seen == [frozen_plan]
    resumed = workflow_journal.get_run("run-policy-frozen")
    assert resumed is not None and resumed.manifest_json == frozen.manifest_json


@pytest.mark.asyncio
async def test_resume_of_a_record_written_before_the_root_binding_is_not_refused(
    monkeypatch, tmp_path
):
    """Gate 7 carries the SAME migration posture as the launch guard, because it is the same code.

    A ``launch-guard-v2`` record frozen before the root binding has no ``root_identity`` key, and a
    Git-root record from before ask 2 has ``None``. Either must resume: those runs are resumable by
    design (resume reuses the frozen ``plan_id``), and refusing them for a pair they never recorded
    would strand every in-flight run at the upgrade. Two spellings of the comparison would be where
    that posture drifts, which is why resume calls ``_check_root_identity`` rather than restating it.
    """
    monkeypatch.setattr(script_runner, "_reconcile_orphans", _noop_sweep)
    root = tmp_path / "work"
    root.mkdir()
    _resumable_run_bound_to(monkeypatch, tmp_path, "run-pre-binding", root)
    row = workflow_journal.get_run("run-pre-binding")
    assert row is not None
    snapshot = json.loads(row.spec_snapshot)
    del snapshot["launch_guard"]["root_identity"]
    workflow_journal.insert_run(
        run_id="run-pre-binding-2",
        workflow_name="wf",
        spec_snapshot=json.dumps(snapshot),
        inputs_json="{}",
        state="failed",
        started_at="2026-07-08T00:00:00Z",
        tier="script",
        generation="3",
        manifest_json=row.manifest_json,
    )
    proc = _FakeProcess(exit_rc=0, stdout=b"CAO_WORKFLOW_OUTPUT:null\n")
    _install_fake_spawn(monkeypatch, proc)

    root.rename(tmp_path / "moved-away")
    (tmp_path / "work").mkdir()

    result = await resume_script_run("run-pre-binding-2")
    assert result.state == RunState.COMPLETED


# ---------------------------------------------------------------------------
# A5 — orphan sweep off the in-memory step_states (BR-31 5b)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_orphan_sweep_tears_down_in_flight_terminals(monkeypatch: pytest.MonkeyPatch):
    """In-flight step terminals are torn down; a terminal step is left alone."""
    deleted: List[str] = []
    reasons: List[str] = []

    def _fake_delete(terminal_id, registry=None, *, end_reason):
        deleted.append(terminal_id)
        reasons.append(end_reason)
        return True

    monkeypatch.setattr(
        "cli_agent_orchestrator.services.terminal_service.delete_terminal", _fake_delete
    )
    record = _make_record("run-sweep", process=None, generation="1")
    record.step_states = {
        "s1": StepRunState(step_id="s1", state=StepState.RUNNING, terminal_id="term-1"),
        "s2": StepRunState(step_id="s2", state=StepState.COMPLETED, terminal_id="term-2"),
        "s3": StepRunState(step_id="s3", state=StepState.RUNNING, terminal_id=None),
    }
    from cli_agent_orchestrator.services import workflow_service

    workflow_service.run_registry["run-sweep"] = record

    await script_runner._reconcile_orphans("run-sweep")
    # Only s1 (in-flight + has a terminal) is torn down.
    assert deleted == ["term-1"]
    # Issue #1082: an orphan sweep ends the launch as a stale cleanup.
    assert reasons == ["stale_cleanup"]


@pytest.mark.asyncio
async def test_orphan_sweep_runs_the_blocking_teardown_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
):
    """``delete_terminal`` waits for the session lifecycle lock, so it must not run on the loop."""
    on_loop: List[bool] = []

    def _fake_delete(terminal_id, registry=None, *, end_reason):
        try:
            asyncio.get_running_loop()
            on_loop.append(True)
        except RuntimeError:
            on_loop.append(False)
        return True

    monkeypatch.setattr(
        "cli_agent_orchestrator.services.terminal_service.delete_terminal", _fake_delete
    )
    record = _make_record("run-sweep-thread", process=None, generation="1")
    record.step_states = {
        "s1": StepRunState(step_id="s1", state=StepState.RUNNING, terminal_id="term-1"),
    }
    from cli_agent_orchestrator.services import workflow_service

    workflow_service.run_registry["run-sweep-thread"] = record

    await script_runner._reconcile_orphans("run-sweep-thread")
    assert on_loop == [False]


@pytest.mark.asyncio
async def test_orphan_sweep_teardown_failure_never_raises(monkeypatch: pytest.MonkeyPatch):
    """INV-4: a teardown failure is logged, never raised into the drive path."""

    def _boom_delete(terminal_id, registry=None, *, end_reason):
        raise RuntimeError("terminal already gone")

    monkeypatch.setattr(
        "cli_agent_orchestrator.services.terminal_service.delete_terminal", _boom_delete
    )
    record = _make_record("run-sweep-fail", process=None, generation="1")
    record.step_states = {
        "s1": StepRunState(step_id="s1", state=StepState.RUNNING, terminal_id="term-x"),
    }
    from cli_agent_orchestrator.services import workflow_service

    workflow_service.run_registry["run-sweep-fail"] = record
    # Must not raise.
    await script_runner._reconcile_orphans("run-sweep-fail")
    # F10c: the swallowed teardown failure leaves the record's in-flight step
    # untouched — the sweep never mutates state on a failure, it only logs.
    assert record.step_states["s1"].state == StepState.RUNNING
    assert record.step_states["s1"].terminal_id == "term-x"


@pytest.mark.asyncio
async def test_journal_fallback_tears_down_only_a_proven_live_terminal(
    monkeypatch: pytest.MonkeyPatch,
):
    """With no live record, a row's terminal is closed only if its own backend object is live.

    The teardown closes an ordinary terminal by its reusable tmux names, and a
    journal row can be older than this process. So the sweep leaves alone a terminal
    whose names a replacement took over (``ABSENT``), one whose identity is unreadable
    (``UNKNOWN`` or a raising probe), and one with no registry row.
    """
    deleted: List[str] = []

    def _fake_delete(terminal_id, registry=None, *, end_reason):
        deleted.append(terminal_id)
        return True

    monkeypatch.setattr(
        "cli_agent_orchestrator.services.terminal_service._delete_terminal_locked", _fake_delete
    )
    in_flight = ("term-live", "term-replaced", "term-unknown", "term-raises", "term-no-row")
    rows = [SimpleNamespace(terminal_id=tid, state="running") for tid in in_flight]
    rows.append(SimpleNamespace(terminal_id="term-done", state="completed"))
    monkeypatch.setattr(script_runner.workflow_journal, "get_steps", lambda run_id: rows)
    monkeypatch.setattr(
        script_runner,
        "get_terminal_metadata",
        lambda tid: (
            None if tid == "term-no-row" else {"tmux_session": "cao-s", "tmux_window": f"w-{tid}"}
        ),
    )
    outcomes = {
        "term-live": TerminalCleanupOutcome.STILL_PRESENT,
        "term-replaced": TerminalCleanupOutcome.ABSENT,
        "term-unknown": TerminalCleanupOutcome.UNKNOWN,
    }
    probes: List[tuple] = []

    class _Backend:
        def cleanup_terminal_exact(
            self, terminal_id, session_name=None, window_name=None, *, close=True
        ):
            probes.append((terminal_id, session_name, window_name, close))
            if terminal_id == "term-raises":
                raise RuntimeError("tmux listing unreadable")
            return TerminalCleanupResult(outcomes[terminal_id], "test")

    monkeypatch.setattr(script_runner, "get_backend", lambda: _Backend())
    from cli_agent_orchestrator.services import workflow_service

    workflow_service.run_registry.pop("run-journal-sweep", None)

    await script_runner._reconcile_orphans("run-journal-sweep")

    assert deleted == ["term-live"]
    # Only in-flight rows with a registry row are probed, and a probe never closes.
    assert probes == [
        (tid, "cao-s", f"w-{tid}", False) for tid in in_flight if tid != "term-no-row"
    ]


@pytest.mark.asyncio
async def test_journal_fallback_probes_and_closes_under_one_session_lock(
    monkeypatch: pytest.MonkeyPatch,
):
    """The identity probe and the close run inside one hold of the session's lock.

    The close is by names, and a create takes the same session lifecycle lock. So no
    create can take over the names between the probe and the close.
    """
    events: List[Tuple[str, str]] = []

    @contextmanager
    def _recording_lock(session_name: str) -> Iterator[None]:
        with session_lifecycle_lock(session_name):
            events.append(("acquire", session_name))
            try:
                yield
            finally:
                events.append(("release", session_name))

    class _Backend:
        def cleanup_terminal_exact(
            self, terminal_id, session_name=None, window_name=None, *, close=True
        ):
            events.append(("probe", terminal_id))
            return TerminalCleanupResult(TerminalCleanupOutcome.STILL_PRESENT, "test")

    def _close(terminal_id, registry=None, *, end_reason):
        events.append(("close", terminal_id))
        return True

    def _close_that_takes_the_lock_again(terminal_id, registry=None, *, end_reason):
        events.append(("close that takes the lock again", terminal_id))
        return True

    monkeypatch.setattr(script_runner, "session_lifecycle_lock", _recording_lock)
    monkeypatch.setattr(
        "cli_agent_orchestrator.services.terminal_service._delete_terminal_locked", _close
    )
    monkeypatch.setattr(
        "cli_agent_orchestrator.services.terminal_service.delete_terminal",
        _close_that_takes_the_lock_again,
    )
    rows = [SimpleNamespace(terminal_id="term-live", state="running")]
    monkeypatch.setattr(script_runner.workflow_journal, "get_steps", lambda run_id: rows)
    monkeypatch.setattr(
        script_runner,
        "get_terminal_metadata",
        lambda tid: {"tmux_session": "cao-s", "tmux_window": "w-term-live"},
    )
    monkeypatch.setattr(script_runner, "get_backend", lambda: _Backend())
    from cli_agent_orchestrator.services import workflow_service

    workflow_service.run_registry.pop("run-journal-lock", None)

    await script_runner._reconcile_orphans("run-journal-lock")

    assert events == [
        ("acquire", "cao-s"),
        ("probe", "term-live"),
        ("close", "term-live"),
        ("release", "cao-s"),
    ]


# ---------------------------------------------------------------------------
# BR-31 terminal recorder wiring
# ---------------------------------------------------------------------------
def test_terminal_recorder_none_without_script_record():
    """No live ScriptRunRecord -> no recorder (YAML/handoff callers unaffected)."""
    assert make_step_terminal_recorder(None) is None
    assert make_step_terminal_recorder({"CAO_WORKFLOW_RUN_ID": "x"}) is None  # no step id
    # run/step present but no record in the registry.
    assert (
        make_step_terminal_recorder({"CAO_WORKFLOW_RUN_ID": "ghost", "CAO_WORKFLOW_STEP_ID": "s1"})
        is None
    )


def test_terminal_recorder_records_into_step_states():
    """The recorder writes terminal_id into the shared record's step_states (BR-31).

    F9(a) new-StepRunState branch: no ``step_states[step_id]`` entry exists yet,
    so the recorder creates one (RUNNING) before writing ``terminal_id``.
    """
    record = _make_record("run-rec", process=None, generation="1")
    from cli_agent_orchestrator.services import workflow_service

    workflow_service.run_registry["run-rec"] = record
    recorder = make_step_terminal_recorder(
        {"CAO_WORKFLOW_RUN_ID": "run-rec", "CAO_WORKFLOW_STEP_ID": "s1"}
    )
    assert recorder is not None
    recorder("term-created", "v2:" + "0" * 64)
    assert record.step_states["s1"].terminal_id == "term-created"
    assert record.step_states["s1"].state == StepState.RUNNING


def test_terminal_recorder_updates_already_present_step_state():
    """F9(a) already-present branch: an existing StepRunState's terminal_id is
    overwritten rather than the entry being replaced."""
    record = _make_record("run-rec2", process=None, generation="1")
    record.step_states["s1"] = StepRunState(
        step_id="s1", state=StepState.RUNNING, attempts=2, terminal_id="term-old"
    )
    from cli_agent_orchestrator.services import workflow_service

    workflow_service.run_registry["run-rec2"] = record
    recorder = make_step_terminal_recorder(
        {"CAO_WORKFLOW_RUN_ID": "run-rec2", "CAO_WORKFLOW_STEP_ID": "s1"}
    )
    assert recorder is not None
    recorder("term-new", "v2:" + "0" * 64)
    assert record.step_states["s1"].terminal_id == "term-new"
    assert record.step_states["s1"].attempts == 2  # untouched, only terminal_id updates


def test_terminal_recorder_none_for_non_script_record():
    """F9(c) a live but non-``ScriptRunRecord`` (YAML tier) registry entry -> None."""
    from cli_agent_orchestrator.models.workflow import WorkflowSpec
    from cli_agent_orchestrator.services import workflow_service
    from cli_agent_orchestrator.services.workflow_service import RunRecord

    yaml_record = RunRecord(
        run_id="run-yaml",
        workflow_name="wf",
        spec=WorkflowSpec.model_validate(
            {
                "name": "wf",
                "version": 2,
                "mode": "sequential",
                "steps": [
                    {
                        "id": "s1",
                        "provider": "kiro_cli",
                        "agent": "developer",
                        "prompt": "do it",
                        "next": None,
                    }
                ],
            }
        ),
        inputs={},
        state=RunState.RUNNING,
        cancelled=False,
        current_step_id=None,
        step_states={},
        started_at="2026-07-08T00:00:00Z",
        finished_at=None,
    )
    workflow_service.run_registry["run-yaml"] = yaml_record
    assert (
        make_step_terminal_recorder(
            {"CAO_WORKFLOW_RUN_ID": "run-yaml", "CAO_WORKFLOW_STEP_ID": "s1"}
        )
        is None
    )


# ---------------------------------------------------------------------------
# Bug 2 — record_step_completion (RUNNING -> COMPLETED/FAILED transition)
# ---------------------------------------------------------------------------
def _kw(run_id: str, step_id: str) -> dict:
    """The run/step env a genuine script run-step call carries."""
    return {"CAO_WORKFLOW_RUN_ID": run_id, "CAO_WORKFLOW_STEP_ID": step_id}


# ``test_step_call_fingerprint_stable_and_field_separated`` lived here until issue #583's
# ``step-fingerprint`` unit DELETED ``_step_call_fingerprint`` (BR-10/INV-7: two fingerprint
# functions in one codebase is the defect FR-2 exists to prevent). Its two properties —
# determinism and NUL field-boundary separation — are now asserted against the replacement in
# ``test_step_fingerprint.py::TestReturnedForm``, and the journal round-trip it pinned is
# preserved below in ``test_completion_transitions_running_to_completed``.


def test_completion_guard_none_without_script_record():
    """Same BR-31 guard as the recorder: no run/step env or no live script
    record -> None (YAML/handoff callers untouched)."""
    assert record_step_completion(None) is None
    assert record_step_completion({"CAO_WORKFLOW_RUN_ID": "x"}) is None
    # run/step present but no record in the registry.
    assert record_step_completion(_kw("ghost", "s1")) is None


def test_completion_transitions_running_to_completed(_patched_journal):
    """Happy path: a settle with no error flips a seeded RUNNING step to COMPLETED,
    bumps attempts, and journals the completed row (so resume can replay it)."""
    from cli_agent_orchestrator.services import workflow_service

    record = _make_record("run-c", process=None, generation="1")
    record.step_states["s1"] = StepRunState(
        step_id="s1", state=StepState.RUNNING, terminal_id="term-1"
    )
    workflow_service.run_registry["run-c"] = record

    settle = record_step_completion(_kw("run-c", "s1"))
    assert settle is not None
    settle("term-1", None, "the answer")

    st = record.step_states["s1"]
    assert st.state == StepState.COMPLETED
    assert st.attempts == 1
    assert st.error is None
    # The completed step is written through to the journal with its attempts
    # persisted (so a resume's lookup_replay / rebuild sees the real state).
    row = workflow_journal.get_step("run-c", "s1")
    assert row is not None
    assert row.state == "completed"
    assert row.attempts == 1
    # Issue #583's ``settlement-rewire``: one ``settle_step`` write, which carries the result
    # envelope and NEVER the fingerprint (unit 6 BR-9 — ``begin_step`` owns that column). This
    # test drives the settle callback directly with no preceding ``begin_step``, so the row is
    # the documented no-begin RESCUE: settled, with absent provenance.
    assert row.call_fingerprint is None
    assert row.result_json is not None
    assert json.loads(row.result_json)["last_message"] == "the answer"


def test_completion_adopts_validated_structured_output(_patched_journal):
    """A worker that returned schema-valid output via workflow_return has that
    output copied onto the step state and settles COMPLETED."""
    from cli_agent_orchestrator.services import workflow_service
    from cli_agent_orchestrator.services.step_output_store import record_step_output

    record = _make_record("run-out", process=None, generation="1")
    record.step_states["s1"] = StepRunState(step_id="s1", state=StepState.RUNNING)
    workflow_service.run_registry["run-out"] = record
    # Worker emitted a valid output (no schema -> validated=True).
    record_step_output("run-out", "s1", {"answer": 42})

    settle = record_step_completion(_kw("run-out", "s1"))
    settle("term-1", None, "done")

    st = record.step_states["s1"]
    assert st.state == StepState.COMPLETED
    assert st.output is not None and st.output.output == {"answer": 42}
    # The structured output round-trips to the durable row (not NULL), preserving
    # complete status history and the reserved lookup_replay primitive's data.
    row = workflow_journal.get_step("run-out", "s1")
    assert row is not None and row.output_json is not None
    assert json.loads(row.output_json) == {"answer": 42}


def test_completion_unvalidated_output_settles_completed_unvalidated(_patched_journal):
    """Edge case: a present-but-schema-invalid output settles
    COMPLETED_UNVALIDATED (missing==invalid), mirroring the YAML tier."""
    from cli_agent_orchestrator.services import workflow_service
    from cli_agent_orchestrator.services.step_output_store import record_step_output

    record = _make_record("run-inv", process=None, generation="1")
    record.step_states["s1"] = StepRunState(step_id="s1", state=StepState.RUNNING)
    workflow_service.run_registry["run-inv"] = record
    # Output fails its schema -> validated=False, state COMPLETED_UNVALIDATED.
    record_step_output(
        "run-inv",
        "s1",
        {"answer": "not-an-int"},
        {"type": "object", "properties": {"answer": {"type": "integer"}}, "required": ["answer"]},
    )

    settle = record_step_completion(_kw("run-inv", "s1"))
    settle("term-1", None, "done")

    st = record.step_states["s1"]
    assert st.state == StepState.COMPLETED_UNVALIDATED
    assert st.output is not None and st.output.validated is False


def test_completion_error_transitions_running_to_failed(_patched_journal):
    """Edge case: a settle carrying an error flips the step to FAILED, records the
    error string, and journals FAILED."""
    from cli_agent_orchestrator.services import workflow_service

    record = _make_record("run-f", process=None, generation="1")
    record.step_states["s1"] = StepRunState(step_id="s1", state=StepState.RUNNING)
    workflow_service.run_registry["run-f"] = record

    settle = record_step_completion(_kw("run-f", "s1"))
    settle("term-1", "terminal term-1 reached ERROR status", None)

    st = record.step_states["s1"]
    assert st.state == StepState.FAILED
    assert st.error == "terminal term-1 reached ERROR status"
    row = workflow_journal.get_step("run-f", "s1")
    assert row is not None and row.state == "failed"
    # The error string persists durably (append_step hardcodes error=NULL; the
    # update_step second write is what carries it).
    assert row.error == "terminal term-1 reached ERROR status"


def test_completion_creates_step_state_when_missing(_patched_journal):
    """Edge case: if no prior RUNNING seed exists (the terminal-created callback
    never fired), the settle still records the transition rather than KeyError-ing."""
    from cli_agent_orchestrator.services import workflow_service

    record = _make_record("run-m", process=None, generation="1")  # empty step_states
    workflow_service.run_registry["run-m"] = record

    settle = record_step_completion(_kw("run-m", "s1"))
    settle(None, None, "done")

    assert "s1" in record.step_states
    assert record.step_states["s1"].state == StepState.COMPLETED
    assert record.step_states["s1"].attempts == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("caught_kind", "caught_error"),
    (
        ("provider_error", "provider error (api_error)"),
        ("timeout", "readiness timeout while waiting for terminal"),
    ),
)
async def test_caught_step_kind_does_not_override_unrelated_run_failure(
    _patched_journal, caught_kind, caught_error
):
    """A script may catch a typed step failure and later exit for another reason.

    The live terminal kind is ``error`` because the subprocess failed; the cold
    result must retain that run-level verdict even though the durable step still
    carries the kind it caught as diagnostic data.
    """
    from cli_agent_orchestrator.api.main import _resolve_error_kind
    from cli_agent_orchestrator.services import workflow_service

    run_id = f"run-caught-{caught_kind}"
    workflow_journal.insert_run(
        run_id=run_id,
        workflow_name="wf",
        spec_snapshot="{}",
        inputs_json="{}",
        state=RunState.RUNNING.value,
        started_at="2026-07-08T00:00:00Z",
        tier="script",
    )
    record = _make_record(run_id, process=None, generation="1")
    record.step_states["s1"] = StepRunState(step_id="s1", state=StepState.RUNNING)
    workflow_service.run_registry[run_id] = record

    settle = record_step_completion(_kw(run_id, "s1"))
    assert settle is not None
    settle("term-caught", caught_error, None, None, caught_kind)

    result = await script_runner._finalize(
        record,
        state=RunState.FAILED,
        kind="error",
        error="unrelated author-side failure",
    )

    assert result.kind == "error"
    row = workflow_journal.get_run(run_id)
    assert row is not None and row.kind == "error"
    steps = workflow_journal.get_steps(run_id)
    assert steps[0].error_kind == caught_kind
    assert _resolve_error_kind(row, steps) == "error"


@pytest.mark.asyncio
async def test_script_result_preserves_provider_error_kind(_patched_journal):
    """The final script ``WorkflowRunResult`` carries the settled structured kind."""
    from cli_agent_orchestrator.services import workflow_service

    run_id = "run-provider-result"
    workflow_journal.insert_run(
        run_id=run_id,
        workflow_name="wf",
        spec_snapshot="{}",
        inputs_json="{}",
        state=RunState.RUNNING.value,
        started_at="2026-07-08T00:00:00Z",
        tier="script",
    )
    record = _make_record(run_id, process=None, generation="1")
    record.step_states["s1"] = StepRunState(step_id="s1", state=StepState.RUNNING)
    workflow_service.run_registry[run_id] = record

    settle = record_step_completion(_kw(run_id, "s1"))
    assert settle is not None
    settle("term-provider", "provider error (api_error)", None, None, "provider_error")

    result = await script_runner._finalize(
        record, state=RunState.FAILED, kind="provider_error", error="provider error"
    )

    assert len(result.steps) == 1
    assert result.steps[0].state == StepState.FAILED
    assert result.steps[0].error_kind == "provider_error"
    assert record.step_states["s1"].attempts == 1


@pytest.mark.asyncio
async def test_finalize_journals_the_terminal_state_before_settling_the_record(
    monkeypatch, _patched_journal
):
    """Issue #1514: the live record must never lead the journal's terminal write.

    ``GET /workflows/runs/{id}`` answers from the record and
    ``GET /workflows/runs/{id}/result`` from the journal row, so a record settled
    first let a client poll a terminal status and then read ``running`` from the
    result. The assertion is positional, not timing-based: at the moment the
    journal write runs, the record still reads RUNNING, and only afterwards does it
    carry the terminal state.
    """
    run_id = "run-publish-order"
    _seed_script_run(run_id)
    record = _make_record(run_id, process=None, generation="1")
    observed = {}
    real_journal = script_runner._journal_run_state

    def _spy(rec, *args):
        observed["state_at_write"] = rec.state
        real_journal(rec, *args)

    monkeypatch.setattr(script_runner, "_journal_run_state", _spy)

    result = await script_runner._finalize(record, state=RunState.COMPLETED, kind=None)

    assert observed["state_at_write"] == RunState.RUNNING
    assert result.state == RunState.COMPLETED
    assert record.state == RunState.COMPLETED
    row = workflow_journal.get_run(run_id)
    assert row is not None and row.state == "completed"


@pytest.mark.asyncio
async def test_finalize_still_settles_the_record_when_the_journal_write_fails(
    monkeypatch, _patched_journal
):
    """INV-4 survives the #1514 reorder: a failed journal write still settles the record.

    The journal-first order must not turn a best-effort write into a reason the
    live record stays RUNNING forever, which would trade a millisecond race for a
    stuck run. The status route still converges to terminal; only the journal (and
    so the cold-read result) is degraded, which is the pre-existing INV-4 posture.
    """
    from cli_agent_orchestrator.services import workflow_service

    run_id = "run-publish-journal-boom"
    _seed_script_run(run_id)
    record = _make_record(run_id, process=None, generation="1")
    workflow_service.run_registry[run_id] = record

    def _boom(*args, **kwargs):
        raise RuntimeError("db gone")

    # Fail the journal LAYER, not the helper: the helper's own INV-4 swallow is
    # what must keep the record settling, so patching the helper out would test
    # the fake instead of the behaviour.
    monkeypatch.setattr(workflow_journal, "update_run_state", _boom)

    result = await script_runner._finalize(record, state=RunState.COMPLETED, kind=None)

    assert result.state == RunState.COMPLETED
    assert record.state == RunState.COMPLETED
    row = workflow_journal.get_run(run_id)
    assert row is not None and row.state == "running"


def test_completion_journal_failure_never_raises(monkeypatch, _patched_journal):
    """INV-4: a journal write failure during settle is swallowed — the in-memory
    transition still lands, the call never raises."""
    from cli_agent_orchestrator.services import workflow_service

    record = _make_record("run-j", process=None, generation="1")
    record.step_states["s1"] = StepRunState(step_id="s1", state=StepState.RUNNING)
    workflow_service.run_registry["run-j"] = record

    def _boom(*a, **k):
        raise RuntimeError("db gone")

    monkeypatch.setattr(workflow_journal, "settle_step", _boom)

    settle = record_step_completion(_kw("run-j", "s1"))
    settle("term-1", None, "done")  # must not raise
    # In-memory transition still applied despite the journal write failing.
    assert record.step_states["s1"].state == StepState.COMPLETED


def test_get_run_status_script_cold_miss_uses_journal_row_without_yaml_rebuild(
    monkeypatch: pytest.MonkeyPatch,
):
    """A journal-only script run returns its row state and no reconstructed steps."""
    from cli_agent_orchestrator.services import workflow_service

    _seed_script_run("run-cold", state="failed", generation="3")

    def _must_not_rebuild(run_id):
        raise AssertionError("script status must not use the YAML journal rebuild")

    monkeypatch.setattr(workflow_service, "_rebuild_record_from_journal", _must_not_rebuild)

    status = workflow_service.get_run_status("run-cold")

    assert status.run_id == "run-cold"
    assert status.state == RunState.FAILED
    assert status.current_step_id is None
    assert status.steps == []
    assert "run-cold" not in workflow_service.run_registry


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
async def _noop_sweep(run_id):
    return None


def _make_record(run_id: str, *, process, generation: str) -> ScriptRunRecord:
    return ScriptRunRecord(
        run_id=run_id,
        workflow_name="wf",
        state=RunState.RUNNING,
        cancelled=False,
        current_step_id=None,
        step_states={},
        process=process,
        generation=generation,
        started_at="2026-07-08T00:00:00Z",
        finished_at=None,
        tier="script",
    )


def _seed_script_run(run_id: str, *, state: str = "running", generation: str = "1") -> None:
    workflow_journal.insert_run(
        run_id=run_id,
        workflow_name="wf",
        spec_snapshot=json.dumps({"source": "print('x')\n", "path": "/tmp/wf.py"}),
        inputs_json="{}",
        state=state,
        started_at="2026-07-08T00:00:00Z",
        tier="script",
        generation=generation,
    )


# ---------------------------------------------------------------------------
# U2 (issue #505) — public build_env seam + run_script_workflow_prepared (ADR-3)
# ---------------------------------------------------------------------------
def test_build_env_public_alias_is_same_function():
    """ADR-3 F-2: the public seam and the pre-U2 private name are the SAME function
    (single-homed 6-key contract) — no behavior forked by the rename."""
    assert build_env is script_runner._build_env
    assert build_env is script_runner.build_env


def test_public_build_env_exact_six_keys_and_resume_flag():
    """T12: the public seam returns exactly the 6 keys; ``resume=True`` adds the
    7th (guards the rename did not change behavior)."""
    env = build_env("run-x", "1", {"a": 1})
    assert set(env) == {
        "CAO_WORKFLOW_RUN_ID",
        "CAO_WORKFLOW_GENERATION",
        "CAO_API_BASE_URL",
        "CAO_WORKFLOW_INPUTS",
        "PATH",
        "HOME",
    }
    assert env["CAO_WORKFLOW_INPUTS"] == '{"a":1}'
    assert "CAO_WORKFLOW_RESUME" not in env
    resumed = build_env("run-x", "4", {"a": 1}, resume=True)
    assert resumed["CAO_WORKFLOW_RESUME"] == "1"


@pytest.mark.asyncio
async def test_run_script_workflow_prepared_drives_without_reinsert(
    monkeypatch: pytest.MonkeyPatch,
):
    """DR-1/DR-2 + CR-2: the script prepared entry drives an already-journaled,
    already-registered record via ``_drive_process`` WITHOUT re-linting or
    re-inserting the run row. It must not call ``lint_script`` or ``insert_run``."""
    from cli_agent_orchestrator.services import workflow_service

    # C1 already journaled + registered the run before scheduling the drive — seed
    # the real row FIRST, then wire the "must not be called again" guards.
    _seed_script_run("run-prep-script")

    def _fail_lint(*a, **k):
        raise AssertionError("run_script_workflow_prepared must not lint")

    def _fail_insert(*a, **k):
        raise AssertionError("run_script_workflow_prepared must not insert_run")

    monkeypatch.setattr(script_runner, "lint_script", _fail_lint)
    monkeypatch.setattr(workflow_journal, "insert_run", _fail_insert)

    proc = _FakeProcess(exit_rc=0, stdout=b'CAO_WORKFLOW_OUTPUT:{"ok": true}\n')
    captured = _install_fake_spawn(monkeypatch, proc)

    record = _make_record("run-prep-script", process=None, generation="1")
    workflow_service.run_registry["run-prep-script"] = record

    env = build_env("run-prep-script", "1", {})
    result = await run_script_workflow_prepared(
        record, source="print('x')\n", env=env, working_directory="/prepared/root"
    )

    assert result.state == RunState.COMPLETED
    assert result.output == {"ok": True}
    assert captured["cwd"] == "/prepared/root"
    # DR-2: liveness mark cleared on exit.
    assert "run-prep-script" not in workflow_service._active_drives


@pytest.mark.asyncio
async def test_run_script_workflow_prepared_marks_then_clears_active_drive(
    monkeypatch: pytest.MonkeyPatch,
):
    """The run is live in ``_active_drives`` while ``_drive_process`` runs and
    absent after (finally discard) — the liveness truth crash-remnant logic uses."""
    from cli_agent_orchestrator.services import workflow_service

    observed = {"live": None}

    async def _fake_drive(record, script_path, env, *, working_directory=None):
        observed["live"] = record.run_id in workflow_service._active_drives
        return WorkflowRunResult(
            run_id=record.run_id,
            workflow_name="wf",
            state=RunState.COMPLETED,
            started_at=record.started_at,
        )

    monkeypatch.setattr(script_runner, "_drive_process", _fake_drive)
    record = _make_record("run-prep-live", process=None, generation="1")
    await run_script_workflow_prepared(
        record, source="print('x')\n", env=build_env("run-prep-live", "1", {})
    )
    assert observed["live"] is True
    assert "run-prep-live" not in workflow_service._active_drives


@pytest.mark.integration
@pytest.mark.asyncio
async def test_fresh_run_executes_approved_bytes_after_mid_start_update(monkeypatch, tmp_path):
    """Admission, the journal and the interpreter must all use the approved source."""
    import hashlib

    from cli_agent_orchestrator.clients.database import _migrate_workflow_index
    from cli_agent_orchestrator.services import (
        approval_gate,
        approval_store,
        launch_guard,
        settings_service,
        workflow_spec_service,
    )

    _migrate_workflow_index()
    settings_service.SETTINGS_FILE.write_text('{"workflow": {"require_approval": true}}')
    monkeypatch.setattr(approval_store, "DATABASE_FILE", tmp_path / "wf.db")
    monkeypatch.setattr(launch_guard.agent_profiles, "list_agent_profiles", lambda: [])
    monkeypatch.setattr(launch_guard.settings_service, "is_memory_enabled", lambda: False)
    spec_dir = tmp_path / "specs"
    spec_dir.mkdir()
    source_a = 'print(\'CAO_WORKFLOW_OUTPUT:{"ran": "A-approved-é"}\')\r\n'
    source_b = 'print(\'CAO_WORKFLOW_OUTPUT:{"ran": "B-never-approved"}\')\n'
    spec = workflow_spec_service.create_workflow("fresh", source_a, scan_dir=str(spec_dir))
    with pytest.raises(approval_gate.PlanApprovalRequiredError) as refusal:
        await run_script_workflow(spec, {}, "fresh-refused", working_directory=str(tmp_path))
    approval_store.grant(refusal.value.plan_id, "test-operator")

    capture = launch_guard.capture

    def update_in_window(profile_set=None, root_identity=None):
        workflow_spec_service.update_workflow(
            spec.name, source_b, spec.content_hash, scan_dir=str(spec_dir)
        )
        return capture(profile_set=profile_set, root_identity=root_identity)

    monkeypatch.setattr(launch_guard, "capture", update_in_window)
    scratch = tmp_path / "scratch"
    monkeypatch.setattr(script_runner, "WORKFLOW_SCRIPT_SCRATCH_DIR", scratch)
    materialize = script_runner._materialize_snapshot
    staged = {}

    def observe_snapshot(*args, **kwargs):
        path = materialize(*args, **kwargs)
        staged["path"] = path
        staged["hash"] = hashlib.sha256(Path(path).read_bytes()).hexdigest()
        return path

    monkeypatch.setattr(script_runner, "_materialize_snapshot", observe_snapshot)
    result = await run_script_workflow(spec, {}, "fresh-approved", working_directory=str(tmp_path))
    assert result.state == RunState.COMPLETED
    assert result.output == {"ran": "A-approved-é"}
    row = workflow_journal.get_run("fresh-approved")
    snapshot = json.loads(row.spec_snapshot)
    manifest = json.loads(row.manifest_json)
    assert (
        staged["hash"] == manifest["source_hash"] == snapshot["content_hash"] == spec.content_hash
    )
    assert manifest["plan_id"] == refusal.value.plan_id
    assert Path(spec.path).read_text() == source_b
    assert not Path(staged["path"]).exists()


def test_prepared_source_is_keyword_only():
    import inspect

    signature = inspect.signature(run_script_workflow_prepared)
    assert "spec_path" not in signature.parameters
    assert signature.parameters["source"].kind == inspect.Parameter.KEYWORD_ONLY
    with pytest.raises(TypeError):
        run_script_workflow_prepared(
            _make_record("old-caller", process=None, generation="1"), "/tmp/wf.py", {}
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("prepared", [False, True], ids=["blocking", "prepared"])
@pytest.mark.parametrize(
    "outcome", ["success", "failure", "timeout", "cancel", "spawn-failure", "exception"]
)
async def test_fresh_snapshot_lifecycle(monkeypatch, tmp_path, outcome, prepared):
    """Private source exists during the drive and is removed on every exit path."""
    scratch = tmp_path / "scratch"
    monkeypatch.setattr(script_runner, "WORKFLOW_SCRIPT_SCRATCH_DIR", scratch)
    monkeypatch.setattr(script_runner, "WORKFLOW_SCRIPT_TIMEOUT", 0.01)
    monkeypatch.setattr(script_runner, "WORKFLOW_SCRIPT_TERM_GRACE", 0.01)
    spec = _FakeScriptSpec(source="print('approved')\n", path=str(tmp_path / "author.py"))
    Path(spec.path).write_text(spec.source)
    run_id = "snapshot-lifecycle"
    seen = []

    def observe(path):
        staged = Path(path)
        assert staged != Path(spec.path)
        assert staged.read_text() == spec.source
        assert staged.stat().st_mode & 0o777 == 0o600
        assert scratch.stat().st_mode & 0o777 == 0o700
        assert not staged.stem.isidentifier()
        assert staged.name == f"start-{run_id}.py"
        seen.append(staged)

    proc = _FakeProcess(exit_rc=1 if outcome == "failure" else 0, hang=outcome == "timeout")

    async def spawn(*args, **kwargs):
        observe(args[1])
        if outcome == "spawn-failure":
            raise OSError("spawn refused")
        if outcome == "cancel":
            script_runner.run_registry[run_id].cancelled = True
        return proc

    async def raising_drive(record, path, env, *, working_directory=None):
        observe(path)
        raise RuntimeError("drive exception")

    monkeypatch.setattr(script_runner.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(script_runner, "_reconcile_orphans", _noop_sweep)
    if outcome == "exception":
        monkeypatch.setattr(script_runner, "_drive_process", raising_drive)

    async def start():
        if not prepared:
            return await run_script_workflow(spec, {}, run_id)
        _seed_script_run(run_id)
        record = _make_record(run_id, process=None, generation="1")
        script_runner.run_registry[run_id] = record
        return await run_script_workflow_prepared(record, source=spec.source, env={})

    if outcome == "exception":
        with pytest.raises(RuntimeError, match="drive exception"):
            await start()
    else:
        result = await start()
        state = {"success": RunState.COMPLETED, "cancel": RunState.CANCELLED}.get(
            outcome, RunState.FAILED
        )
        kind = {"success": None, "cancel": "cancelled", "timeout": "timeout"}.get(outcome, "error")
        assert result.state == state
        assert result.kind == kind
        assert workflow_journal.get_run(run_id).state == state.value
    assert seen and not seen[0].exists()
    assert run_id not in script_runner._active_drives


@pytest.mark.asyncio
@pytest.mark.parametrize("prepared", [False, True], ids=["blocking", "prepared"])
async def test_fresh_materialize_oserror_settles_failed(monkeypatch, tmp_path, prepared):
    def cannot_stage(*args, **kwargs):
        raise OSError(28, "No space left on device", "/private/engine/source.py")

    async def must_not_drive(*args, **kwargs):
        pytest.fail("materialization failure must not spawn")

    monkeypatch.setattr(script_runner, "_materialize_snapshot", cannot_stage)
    monkeypatch.setattr(script_runner, "_drive_process", must_not_drive)
    run_id = "stage-failure"
    if prepared:
        _seed_script_run(run_id)
        record = _make_record(run_id, process=None, generation="1")
        result = await run_script_workflow_prepared(record, source="print('approved')", env={})
    else:
        result = await run_script_workflow(_FakeScriptSpec(), {}, run_id)
    assert result.state == RunState.FAILED
    assert result.kind == "error"
    assert result.warnings == [
        "could not stage the approved script source: No space left on device"
    ]
    assert workflow_journal.get_run(run_id).state == "failed"
    assert run_id not in script_runner._active_drives


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["fdopen", "write"])
async def test_partial_start_snapshot_deleted_on_materialize_error(monkeypatch, tmp_path, failure):
    scratch = tmp_path / "scratch"
    monkeypatch.setattr(script_runner, "WORKFLOW_SCRIPT_SCRATCH_DIR", scratch)
    fdopen = script_runner.os.fdopen

    class FailingWriter:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.stream.close()

        def write(self, source):
            self.stream.write(source[:5])
            raise OSError(28, "No space left on device")

    def fail_materialize(fd, *args, **kwargs):
        if failure == "fdopen":
            raise OSError(24, "Too many open files")
        return FailingWriter(fdopen(fd, *args, **kwargs))

    monkeypatch.setattr(script_runner.os, "fdopen", fail_materialize)
    result = await run_script_workflow(_FakeScriptSpec(), {}, "partial-stage-failure")
    assert result.state == RunState.FAILED
    assert not (scratch / "start-partial-stage-failure.py").exists()
    assert "partial-stage-failure" not in script_runner._active_drives


@pytest.mark.asyncio
@pytest.mark.parametrize("enforced", [True, False], ids=["enforced", "opt-out"])
async def test_insert_failure_stops_enforced_script_before_spawn(
    monkeypatch, tmp_path, enforced, caplog
):
    from cli_agent_orchestrator.services import approval_store, settings_service

    settings_service.SETTINGS_FILE.write_text(
        json.dumps({"workflow": {"require_approval": enforced}})
    )
    monkeypatch.setattr(approval_store, "approval_state", lambda plan: approval_store.APPROVED)
    monkeypatch.setattr(
        script_runner.launch_guard.agent_profiles, "list_agent_profiles", lambda: []
    )
    monkeypatch.setattr(settings_service, "is_memory_enabled", lambda: False)
    private_path = str(tmp_path / "private-journal-location")

    def insert_failure(*args, **kwargs):
        raise RuntimeError(private_path)

    monkeypatch.setattr(workflow_journal, "insert_run", insert_failure)
    spawned = _install_fake_spawn(monkeypatch, _FakeProcess(exit_rc=0))
    result = await run_script_workflow(
        _FakeScriptSpec(), {}, "insert-failed", working_directory=str(tmp_path)
    )
    warnings = [
        entry
        for entry in caplog.records
        if entry.name == script_runner.logger.name and "insert_run" in entry.getMessage()
    ]
    assert len(warnings) == 1 and warnings[0].levelno == logging.WARNING
    assert "RuntimeError" in warnings[0].getMessage()
    assert private_path not in caplog.text
    if enforced:
        assert spawned == {}, "an approved run without its journal row must never spawn"
        assert result.state == RunState.FAILED
        assert result.kind == "error"
        assert result.warnings == [
            "Could not durably record this script run; no script was started. "
            "Repair the run journal and start a new run."
        ]
        assert private_path not in result.model_dump_json()
        record = script_runner.run_registry["insert-failed"]
        assert record.state == RunState.FAILED and record.finished_at is not None
        assert "insert-failed" not in script_runner._active_drives
    else:
        assert spawned
        assert result.state == RunState.COMPLETED


@pytest.mark.asyncio
@pytest.mark.parametrize("enforced", [True, False], ids=["enforced", "opt-out"])
async def test_duplicate_insert_preserves_winning_live_run(monkeypatch, tmp_path, enforced):
    """A loser at the INSERT boundary must not settle or replace the winner."""
    from cli_agent_orchestrator.services import approval_store, settings_service

    settings_service.SETTINGS_FILE.write_text(
        json.dumps({"workflow": {"require_approval": enforced}})
    )
    monkeypatch.setattr(approval_store, "approval_state", lambda plan: approval_store.APPROVED)
    monkeypatch.setattr(
        script_runner.launch_guard.agent_profiles, "list_agent_profiles", lambda: []
    )
    monkeypatch.setattr(settings_service, "is_memory_enabled", lambda: False)
    run_id = "duplicate-insert"
    winner = _make_record(run_id, process=None, generation="7")
    workflow_journal.insert_run(
        run_id,
        "winning-workflow",
        '{"source":"winner"}',
        '{"owner":"winner"}',
        RunState.RUNNING.value,
        winner.started_at,
        "script",
        "7",
    )
    before = workflow_journal.get_run(run_id)
    script_runner.run_registry[run_id] = winner
    script_runner._active_drives.add(run_id)
    spawned = _install_fake_spawn(monkeypatch, _FakeProcess(exit_rc=0))
    conflict = None
    try:
        # The HTTP availability check can already have passed before the winner
        # inserts. Exercise the real duplicate constraint at the engine boundary.
        await run_script_workflow(_FakeScriptSpec(), {}, run_id, working_directory=str(tmp_path))
    except KeyError as exc:
        conflict = exc

    assert workflow_journal.get_run(run_id) == before, "the winning row must remain untouched"
    assert script_runner.run_registry[run_id] is winner
    assert winner.state == RunState.RUNNING and winner.finished_at is None
    assert run_id in script_runner._active_drives
    assert spawned == {}
    assert conflict is not None and "already exists" in str(conflict)


@pytest.mark.asyncio
async def test_insert_failure_refuses_when_enforcement_turns_on_after_capture(
    monkeypatch, tmp_path
):
    from cli_agent_orchestrator.services import settings_service

    settings_service.SETTINGS_FILE.write_text('{"workflow":{"require_approval":false}}')
    real_capture = script_runner.launch_guard.capture
    captured = []

    def capture(profile_set=None, root_identity=None):
        guard = real_capture(profile_set=profile_set)
        captured.append(guard)
        return guard

    def insert_failure(*args, **kwargs):
        assert json.loads(args[2])["launch_guard"] == {"approval_required": False}
        settings_service.SETTINGS_FILE.write_text('{"workflow":{"require_approval":true}}')
        raise RuntimeError(str(tmp_path / "private-journal-location"))

    monkeypatch.setattr(script_runner.launch_guard, "capture", capture)
    monkeypatch.setattr(workflow_journal, "insert_run", insert_failure)
    spawned = _install_fake_spawn(monkeypatch, _FakeProcess(exit_rc=0))
    result = await run_script_workflow(
        _FakeScriptSpec(), {}, "posture-flipped", working_directory=str(tmp_path)
    )
    assert captured == [{"approval_required": False}]
    assert spawned == {}, "the current posture must be re-read before any spawn"
    assert result.state == RunState.FAILED and result.kind == "error"
    assert script_runner.run_registry["posture-flipped"].finished_at is not None
    assert "posture-flipped" not in script_runner._active_drives


@pytest.mark.asyncio
@pytest.mark.parametrize("returncode", [0, 1])
async def test_cancel_refuses_exited_process_before_drive_observes_exit(returncode):
    process = _FakeProcess(exit_rc=returncode)
    process.returncode = returncode
    record = _make_record("exited-before-poll", process=process, generation="1")
    await script_runner.cancel_script_run(record)
    assert not record.cancelled
    assert record.generation == "1"
    assert process.signals == []


@pytest.mark.asyncio
async def test_cancel_wins_when_admission_insert_fails(monkeypatch, tmp_path):
    from cli_agent_orchestrator.services import approval_store, settings_service

    settings_service.SETTINGS_FILE.write_text(json.dumps({"workflow": {"require_approval": True}}))
    monkeypatch.setattr(approval_store, "approval_state", lambda plan: approval_store.APPROVED)
    monkeypatch.setattr(
        script_runner.launch_guard.agent_profiles, "list_agent_profiles", lambda: []
    )
    monkeypatch.setattr(settings_service, "is_memory_enabled", lambda: False)
    loop = asyncio.get_running_loop()
    run_id = "cancel-failed-insert"

    def fail_insert(*args, **kwargs):
        record = script_runner.run_registry[run_id]
        asyncio.run_coroutine_threadsafe(script_runner.cancel_script_run(record), loop).result(
            timeout=5
        )
        raise RuntimeError("journal unavailable")

    monkeypatch.setattr(workflow_journal, "insert_run", fail_insert)
    spawned = _install_fake_spawn(monkeypatch, _FakeProcess(exit_rc=0))
    result = await run_script_workflow(
        _FakeScriptSpec(), {}, run_id, working_directory=str(tmp_path)
    )
    assert result.state == RunState.CANCELLED and result.kind == "cancelled"
    assert script_runner.run_registry[run_id].state == RunState.CANCELLED
    assert spawned == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("timing", ["before-commit", "after-commit"])
@pytest.mark.parametrize("enforced", [False, True], ids=["opt-out", "enforced"])
async def test_cancel_during_insert_is_honoured_before_spawn(
    monkeypatch, tmp_path, timing, enforced
):
    """Cancel on the real loop while INSERT's worker has not returned to it."""
    from fastapi import HTTPException

    from cli_agent_orchestrator.api import main as api_main
    from cli_agent_orchestrator.services import approval_store, settings_service

    settings_service.SETTINGS_FILE.write_text(
        json.dumps({"workflow": {"require_approval": enforced}})
    )
    monkeypatch.setattr(approval_store, "approval_state", lambda plan: approval_store.APPROVED)
    monkeypatch.setattr(
        script_runner.launch_guard.agent_profiles, "list_agent_profiles", lambda: []
    )
    monkeypatch.setattr(settings_service, "is_memory_enabled", lambda: False)
    loop = asyncio.get_running_loop()
    insert_run = workflow_journal.insert_run
    run_id = "cancel-during-insert"
    replies = []
    errors = []
    writes = []
    update_run_state = workflow_journal.update_run_state

    def track_state(run_id, state, *args, **kwargs):
        writes.append(state)
        return update_run_state(run_id, state, *args, **kwargs)

    monkeypatch.setattr(workflow_journal, "update_run_state", track_state)

    def cancel():
        future = asyncio.run_coroutine_threadsafe(
            api_main.cancel_workflow_run_endpoint(run_id, []), loop
        )
        try:
            replies.append(future.result(timeout=5))
        except HTTPException as exc:
            errors.append(exc.status_code)

    def insert_then_cancel(*args, **kwargs):
        if timing == "before-commit":
            cancel()
        insert_run(*args, **kwargs)
        if timing == "after-commit":
            cancel()

    monkeypatch.setattr(workflow_journal, "insert_run", insert_then_cancel)
    spawned = _install_fake_spawn(monkeypatch, _FakeProcess(exit_rc=0))
    result = await run_script_workflow(
        _FakeScriptSpec(), {}, run_id, working_directory=str(tmp_path)
    )
    assert errors == [], "an admission cancel must not return 404"
    assert replies == [{"success": True, "run_id": run_id}]
    assert result.state == RunState.CANCELLED and result.kind == "cancelled"
    assert spawned == {}, "an acknowledged admission cancel must prevent spawning"
    row = workflow_journal.get_run(run_id)
    assert row.state == RunState.CANCELLED.value and row.generation == "2"
    assert RunState.COMPLETED.value not in writes
    record = script_runner.run_registry[run_id]
    assert record.cancelled and record.state == RunState.CANCELLED
    assert record.process is None and record.generation == "2"
    assert run_id not in script_runner._active_drives


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement", [False, True], ids=["own-entry", "winner-entry"])
async def test_duplicate_insert_removes_only_its_own_publication(
    monkeypatch, tmp_path, replacement
):
    run_id = "duplicate-publication"
    winner = _make_record(run_id, process=None, generation="7")
    insert_run = workflow_journal.insert_run
    insert_run(
        run_id,
        "winner",
        '{"source":"winner"}',
        "{}",
        RunState.RUNNING.value,
        winner.started_at,
        "script",
        "7",
    )
    before = workflow_journal.get_run(run_id)
    publications = []

    def duplicate(*args, **kwargs):
        publications.append(script_runner.run_registry.get(run_id))
        if replacement:
            script_runner.run_registry[run_id] = winner
            script_runner._active_drives.add(run_id)
        return insert_run(*args, **kwargs)  # the real duplicate constraint

    monkeypatch.setattr(workflow_journal, "insert_run", duplicate)
    spawned = _install_fake_spawn(monkeypatch, _FakeProcess(exit_rc=0))
    with pytest.raises(KeyError, match="already exists"):
        await run_script_workflow(_FakeScriptSpec(), {}, run_id, working_directory=str(tmp_path))
    assert len(publications) == 1 and isinstance(publications[0], ScriptRunRecord)
    assert publications[0] is not winner
    assert workflow_journal.get_run(run_id) == before
    assert spawned == {}
    if replacement:
        assert script_runner.run_registry[run_id] is winner
        assert run_id in script_runner._active_drives
    else:
        assert run_id not in script_runner.run_registry
        assert run_id not in script_runner._active_drives


@pytest.mark.asyncio
async def test_active_drive_without_registry_rejects_new_admission(monkeypatch):
    run_id = "active-without-record"
    script_runner._active_drives.add(run_id)
    spawned = _install_fake_spawn(monkeypatch, _FakeProcess(exit_rc=0))
    with pytest.raises(KeyError, match="already exists"):
        await run_script_workflow(_FakeScriptSpec(), {}, run_id)
    assert run_id not in script_runner.run_registry
    assert workflow_journal.get_run(run_id) is None
    assert run_id in script_runner._active_drives
    assert spawned == {}


# ---------------------------------------------------------------------------
# Issue #641 — gate(): a script run that stops for a person. Most tests fake the script by
# its stdout and exit code; the last ones run a real one.
# ---------------------------------------------------------------------------
_GATE = '{"gate": "plan", "summary": "3 files", "artifacts": ["plan.md"]}'


def _gate_line(run_id: str, payload: str = _GATE) -> bytes:
    return f"CAO_WORKFLOW_GATE:{run_id}:1:{payload}\n".encode()


async def _drive_stdout(
    monkeypatch: pytest.MonkeyPatch,
    run_id: str,
    stdout: Optional[bytes] = None,
    sweep=_noop_sweep,
) -> WorkflowRunResult:
    stdout = _gate_line(run_id) if stdout is None else stdout
    monkeypatch.setattr(script_runner, "_reconcile_orphans", sweep)
    _install_fake_spawn(
        monkeypatch, _FakeProcess(exit_rc=script_runner._GATE_EXIT_CODE, stdout=stdout)
    )
    return await run_script_workflow(_FakeScriptSpec(), {}, run_id)


@pytest.mark.asyncio
async def test_gate_settles_awaiting_approval_and_stores_the_gate(monkeypatch: pytest.MonkeyPatch):
    """Neither completed nor failed, even if the script printed an output too."""
    from cli_agent_orchestrator.services import gate_store
    from cli_agent_orchestrator.services.workflow_service import _is_resumable_for_tier

    stdout = _gate_line("run-gate") + b'CAO_WORKFLOW_OUTPUT:{"done": true}\n'
    result = await _drive_stdout(monkeypatch, "run-gate", stdout)

    assert (result.state, result.kind, result.output, result.warnings) == (
        RunState.AWAITING_APPROVAL,
        None,
        None,
        [],
    )
    row = workflow_journal.get_run("run-gate")
    assert row is not None
    assert (row.state, row.kind, row.error) == ("awaiting_approval", None, None)
    (gate,) = gate_store.get_gates("run-gate")
    assert (gate.gate, gate.summary, gate.artifacts) == ("plan", "3 files", ["plan.md"])
    assert gate.approved_at is None
    assert _is_resumable_for_tier(row) is True
    assert _is_resumable_for_tier(dataclasses.replace(row, tier="yaml")) is False


@pytest.mark.asyncio
async def test_gate_line_survives_a_cut_that_hides_the_shown_tail(monkeypatch: pytest.MonkeyPatch):
    """``text()`` shows nothing when a cut could expose a credential. The run must still stop."""
    monkeypatch.setattr(script_runner, "redactable_tail", lambda *args, **kwargs: "")
    stdout = b"x" * (script_runner.WORKFLOW_SCRIPT_LOG_CAP + 1) + b"\n"
    stdout += _gate_line("run-gate-cut")

    result = await _drive_stdout(monkeypatch, "run-gate-cut", stdout)

    assert result.state == RunState.AWAITING_APPROVAL


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        "{not json}",
        '["plan"]',
        '{"summary": null, "artifacts": []}',
        '{"gate": "../up", "summary": null, "artifacts": []}',
        '{"gate": "g", "summary": 7, "artifacts": []}',
        '{"gate": "g", "summary": null, "artifacts": "plan.md"}',
    ],
)
async def test_a_bad_gate_line_fails_the_run_instead_of_completing_it(
    monkeypatch: pytest.MonkeyPatch, payload: str
):
    result = await _drive_stdout(monkeypatch, "run-gate-bad", _gate_line("run-gate-bad", payload))

    assert (result.state, result.kind) == (RunState.FAILED, "error")
    assert any("gate error" in w for w in result.warnings)


@pytest.mark.asyncio
async def test_a_gate_that_cannot_be_stored_fails_the_run(monkeypatch: pytest.MonkeyPatch):
    """Without a stored gate there would be nothing to approve, ever."""
    from cli_agent_orchestrator.services import gate_store

    def _broken(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(gate_store, "record_reached", _broken)

    assert (await _drive_stdout(monkeypatch, "run-gate-unstored")).state == RunState.FAILED


@pytest.mark.asyncio
async def test_gate_text_is_redacted_before_it_is_stored(monkeypatch: pytest.MonkeyPatch):
    from cli_agent_orchestrator.services import gate_store

    secret = "AKIA" + "ABCDEFGHIJKLMNOP"
    line = json.dumps({"gate": "g", "summary": f"key {secret}", "artifacts": [f"{secret}.md"]})

    await _drive_stdout(monkeypatch, "run-gate-secret", _gate_line("run-gate-secret", line))

    (gate,) = gate_store.get_gates("run-gate-secret")
    assert gate.summary is not None and secret not in gate.summary + gate.artifacts[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("restarted", [False, True])
async def test_a_waiting_run_can_be_cancelled(monkeypatch: pytest.MonkeyPatch, restarted: bool):
    """The same answer with the live record and after a server restart, from every surface."""
    from cli_agent_orchestrator.api.main import (
        cancel_workflow_run_endpoint,
        get_workflow_run_endpoint,
    )
    from cli_agent_orchestrator.services import gate_store

    await _drive_stdout(monkeypatch, "run-gate-cancel")
    if restarted:
        script_runner.run_registry.clear()
    assert (await get_workflow_run_endpoint("run-gate-cancel", [])).state == "awaiting_approval"

    assert (await cancel_workflow_run_endpoint("run-gate-cancel", []))["success"] is True

    assert (await get_workflow_run_endpoint("run-gate-cancel", [])).state == "cancelled"
    row = workflow_journal.get_run("run-gate-cancel")
    assert row is not None and (row.state, row.kind) == ("cancelled", "cancelled")
    # An approval that comes after the cancel is refused, so it cannot be left behind.
    assert gate_store.approve("run-gate-cancel", "plan") is False


@pytest.mark.asyncio
@pytest.mark.parametrize("restarted", [False, True])
async def test_a_cancel_during_resume_admission_stops_the_resume(
    monkeypatch: pytest.MonkeyPatch, restarted: bool
):
    """Approved and resumed, then cancelled before the script starts: the cancel wins."""
    from cli_agent_orchestrator.api.main import cancel_workflow_run_endpoint
    from cli_agent_orchestrator.services import gate_store, workflow_service

    run_id = "run-gate-race"
    await _drive_stdout(monkeypatch, run_id)
    assert gate_store.approve(run_id, "plan") is True
    if restarted:
        script_runner.run_registry.clear()
    captured = _install_fake_spawn(monkeypatch, _FakeProcess(exit_rc=0, stdout=b""))
    loop = asyncio.get_running_loop()
    real_bump = workflow_service.update_run_generation

    def _bump_then_cancel(*args):
        real_bump(*args)
        asyncio.run_coroutine_threadsafe(cancel_workflow_run_endpoint(run_id, []), loop).result(5)

    monkeypatch.setattr(workflow_service, "update_run_generation", _bump_then_cancel)
    with pytest.raises(ResumeNotAllowedError, match="cancelled or superseded"):
        await resume_script_run(run_id)

    assert captured == {}
    row = workflow_journal.get_run(run_id)
    assert row is not None and row.state == "cancelled"


async def _run_real_script(monkeypatch: pytest.MonkeyPatch, tmp_path, run_id: str, source: str):
    monkeypatch.setattr(script_runner, "WORKFLOW_SCRIPT_SCRATCH_DIR", tmp_path / "scratch")
    return await run_script_workflow(_FakeScriptSpec(source=source), {}, run_id)


@pytest.mark.asyncio
async def test_real_script_waits_at_its_gate_until_it_is_approved(monkeypatch, tmp_path):
    from cli_agent_orchestrator.services import gate_store

    run_id = "run-gate-real"
    source = 'from cao_workflow import emit_output, gate\ngate("plan")\nemit_output("done")\n'
    first = await _run_real_script(monkeypatch, tmp_path, run_id, source)
    assert first.state == RunState.AWAITING_APPROVAL

    script_runner.run_registry.clear()  # a restart leaves only the database
    assert (await resume_script_run(run_id)).state == RunState.AWAITING_APPROVAL

    assert gate_store.approve(run_id, "plan") is True
    result = await resume_script_run(run_id)
    assert (result.state, result.output) == (RunState.COMPLETED, "done")


@pytest.mark.asyncio
async def test_printed_text_that_looks_like_a_gate_is_only_text(monkeypatch, tmp_path):
    """A script may print what an agent wrote, before a real gate and in a run that completes."""
    from cli_agent_orchestrator.services import gate_store

    run_id = "run-gate-text"
    source = (
        "import os\nfrom cao_workflow import emit_output, gate\n"
        f"print('CAO_WORKFLOW_GATE:' + {_GATE!r})\n"
        f"print('CAO_WORKFLOW_GATE:another-run:1:' + {_GATE!r})\n"
        # A resumed script can print the log of its own first attempt.
        "if os.environ.get('CAO_WORKFLOW_RESUME'):\n"
        f"    print('CAO_WORKFLOW_GATE:{run_id}:1:' + {_GATE!r})\n"
        "gate('real')\nemit_output('done')\n"
    )
    first = await _run_real_script(monkeypatch, tmp_path, run_id, source)
    assert first.state == RunState.AWAITING_APPROVAL, first.warnings
    assert [g.gate for g in gate_store.get_gates(run_id)] == ["real"]

    assert gate_store.approve(run_id, "real") is True
    result = await resume_script_run(run_id)
    assert (result.state, result.output) == (RunState.COMPLETED, "done"), result.warnings


@pytest.mark.asyncio
async def test_a_waiting_run_refuses_steps_from_a_process_the_script_left(
    monkeypatch: pytest.MonkeyPatch,
):
    """The process still has the generation of the script, and the live record is still there.
    The sweep comes after the fence, or a step could start behind it."""
    from fastapi.testclient import TestClient

    from cli_agent_orchestrator.api.main import app
    from cli_agent_orchestrator.plugins import PluginRegistry

    run_id = "run-gate-leftover"
    at_sweep = []

    async def _sweep(run_id):
        at_sweep.append(workflow_journal.get_run(run_id).generation)

    await _drive_stdout(monkeypatch, run_id, sweep=_sweep)
    assert at_sweep == ["2"]
    assert run_id in script_runner.run_registry

    env_vars = {
        "CAO_WORKFLOW_RUN_ID": run_id,
        "CAO_WORKFLOW_GENERATION": "1",
        "CAO_WORKFLOW_STEP_ID": "late",
    }
    app.state.plugin_registry = PluginRegistry()
    response = TestClient(app).post(
        "/terminals/run-step",
        json={"provider": "kiro_cli", "agent": "dev", "prompt": "late work", "env_vars": env_vars},
        headers={"Host": "localhost"},
    )
    assert response.status_code == 409
    assert "generation" in response.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body, reason",
    [
        pytest.param("raise SystemExit(75)\n", "no gate line was found", id="own-exit-75"),
        pytest.param(
            "import contextlib, io\n"
            "with contextlib.redirect_stdout(io.StringIO()):\n"
            "    gate('plan')\n",
            "no gate line was found",
            id="redirected-stdout",
        ),
        pytest.param(
            "try:\n    gate('plan')\nfinally:\n    print('x\\n' * 150_000)\n",
            "no gate line was found",
            id="300-kb-in-a-finally",
        ),
        pytest.param(
            "try:\n    gate('plan')\nexcept:\n    pass\nprint('later work')\n",
            "went on",
            id="bare-except",
        ),
        pytest.param(
            "try:\n    gate('plan')\nexcept:\n    pass\ngate('next')\n",
            "went on",
            id="bare-except-then-another-gate",
        ),
        pytest.param(
            "import multiprocessing\n"
            "child = multiprocessing.get_context('fork').Process(target=gate, args=('plan',))\n"
            "child.start()\nchild.join()\nprint('later work')\n",
            "went on",
            id="child-process",
        ),
        pytest.param(
            "import subprocess, sys\n"
            "code = 'from cao_workflow import gate; gate(\"plan\")'\n"
            "subprocess.run([sys.executable, '-c', code], env={})\nprint('later work')\n",
            "went on",
            id="child-process-without-the-env",
        ),
        pytest.param(
            "import os, subprocess, sys\n"
            "env = {'CAO_WORKFLOW_RUN_ID': os.environ['CAO_WORKFLOW_RUN_ID']}\n"
            "code = 'from cao_workflow import gate; gate(\"plan\")'\n"
            "subprocess.run([sys.executable, '-c', code], env=env)\nprint('later work')\n",
            "went on",
            id="child-process-with-half-the-env",
        ),
    ],
)
async def test_real_script_that_does_not_stop_cleanly_at_its_gate_fails(
    monkeypatch, tmp_path, body, reason
):
    """Never completed without the approval, and nobody is asked to approve what already ran."""
    from cli_agent_orchestrator.services import gate_store

    source = "from cao_workflow import gate\n" + body
    result = await _run_real_script(monkeypatch, tmp_path, "run-gate-unclean", source)

    assert (result.state, result.kind) == (RunState.FAILED, "error")
    row = workflow_journal.get_run("run-gate-unclean")
    assert row is not None and row.error is not None
    assert "gate error" in row.error and reason in row.error
    assert gate_store.get_gates("run-gate-unclean") == []
