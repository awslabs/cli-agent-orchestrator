"""Subprocess-lifecycle engine for the script tier (issue #312, Bolt 3 / U4, C1).

Owns the ONLY component that spawns and signals an OS process. Composes five
algorithms + two helpers, driven from the single blocking POST /workflows/runs.
Never runs a script in-process (INV-1); constructed env only (INV-2); terminals
only via terminal_service (INV-3); best-effort teardown/journal never raise into
the drive path (INV-4); one tier-neutral result shape (INV-5); generation
monotonic through every (re)spawn/cancel/timeout (INV-6).

The five algorithms + two helpers (business-logic-model A1-A7):

- A1 ``run_script_workflow`` — lint gate -> journal row -> spawn -> serve
  run-step calls while awaiting exit -> grace-bounded drain of the pipes ->
  sentinel scan -> ``WorkflowRunResult``.
- A2 ``resume_script_run`` — typed admission (delegated to U3) -> generation
  bump -> materialize frozen snapshot -> re-spawn with ``CAO_WORKFLOW_RESUME=1``.
- A3 ``cancel_script_run`` — signal-first -> sweep -> journal CANCELLED,
  idempotent, never raises into the caller.
- A4 ``_terminate`` — shared SIGTERM -> grace -> SIGKILL escalation.
- A5 ``_reconcile_orphans`` — best-effort teardown of in-flight terminals.
- A6 ``_scan_sentinel`` — last-match ``CAO_WORKFLOW_OUTPUT:`` scan (exit 0 only).
- A7 ``_pump`` / ``_RingBuffer`` — bounded, concurrent pipe drain (no deadlock).

U4 raises typed admission errors (``ScriptLintError``, ``ResumeNotAllowedError``,
``ResumeCorruptError``, ``KeyError``) for U5 to map to HTTPException; a run
FAILURE/timeout/cancel is NEVER an exception — it returns a FAILED/CANCELLED
``WorkflowRunResult`` (base discipline).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple, cast

from cli_agent_orchestrator.backends.base import TerminalCleanupOutcome
from cli_agent_orchestrator.backends.registry import get_backend
from cli_agent_orchestrator.clients.database import get_terminal_metadata
from cli_agent_orchestrator.constants import (
    API_BASE_URL,
    WORKFLOW_JOURNAL_RESULT_MAX_BYTES,
    WORKFLOW_SCRIPT_LOG_CAP,
    WORKFLOW_SCRIPT_SCRATCH_DIR,
    WORKFLOW_SCRIPT_TERM_GRACE,
    WORKFLOW_SCRIPT_TIMEOUT,
)
from cli_agent_orchestrator.models.workflow_runtime import (
    RunState,
    StepResult,
    StepState,
    WorkflowRunResult,
)
from cli_agent_orchestrator.security import run_tokens
from cli_agent_orchestrator.security.auth import is_auth_enabled
from cli_agent_orchestrator.services import (
    approval_gate,
    gate_store,
    launch_guard,
    manifest_freeze,
    terminal_service,
    workflow_journal,
)
from cli_agent_orchestrator.services.script_lint import lint_script
from cli_agent_orchestrator.services.secret_gate import (
    redact_json_leaves,
    redact_secrets,
    redactable_tail,
)
from cli_agent_orchestrator.services.session_lock import session_lifecycle_lock
from cli_agent_orchestrator.services.step_output_store import _validate_key_part, step_output_store
from cli_agent_orchestrator.services.step_result import build_envelope, serialise_envelope
from cli_agent_orchestrator.services.workflow_service import (
    ResumeCorruptError,
    ResumeNotAllowedError,
    StepRunState,
    _active_drives,
    _is_resumable_for_tier,
    bound_caller,
    run_registry,
)

logger = logging.getLogger(__name__)

# The stdout sentinel prefix a script prints to return a run-level output value
# (ADR-4, BR-7). Last-match-wins on exit 0 (A6).
_SENTINEL_PREFIX = "CAO_WORKFLOW_OUTPUT:"
_SENTINEL_BYTES = _SENTINEL_PREFIX.encode()
# Every line boundary of ``str.splitlines``, which ``_scan_sentinel`` uses.
_LINE_BREAKS = tuple(c.encode() for c in "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029")

# What ``cao_workflow.gate()`` prints, the code it then exits with, and the env key that tells
# a resumed script which gates are approved (issue #641). The shim has its own copies.
_GATE_PREFIX = "CAO_WORKFLOW_GATE:"
_GATE_EXIT_CODE = 75
_APPROVED_GATES_VAR = "CAO_WORKFLOW_APPROVED_GATES"

# Terminal step states — a step in one of these is NOT in-flight and its terminal
# has already been released, so the orphan sweep skips it (A5, BR-14).
_TERMINAL_STEP_STATES = {"completed", "failed", "skipped", "completed_unvalidated"}

# How often ``_wait_for_exit`` checks ``returncode`` while ``wait()`` is still
# blocked on the pipes.
_EXIT_POLL_INTERVAL = 0.1
_cancels_in_progress: Set[str] = set()


class ScriptLintError(Exception):
    """The pre-spawn lint gate failed (BR-1) — U5 maps this to 422 with findings.

    The ONLY exception ``run_script_workflow`` raises: it fires BEFORE any journal
    row or subprocess exists, so zero script code ran (BR-1). Carries the U1
    ``findings`` list so U5 can render the 422 body.
    """

    def __init__(self, findings: List[Any]) -> None:
        super().__init__("workflow script failed lint; run rejected before execution")
        self.findings = findings


class TimeoutBound(Exception):
    """Raised by ``_await_exit_within_bound`` when the wall-clock bound elapses.

    Internal control-flow signal only — never crosses the U4 boundary. The
    timeout arm converts it to a FAILED ``WorkflowRunResult`` (kind=timeout).
    """


# ---------------------------------------------------------------------------
# E1 — ScriptRunRecord (in-memory registry entry, Q6=A). NEVER persisted.
# ---------------------------------------------------------------------------
@dataclass
class ScriptRunRecord:
    """The live, in-memory record for a running script (domain-entities E1).

    Registered in the SAME tier-tagged ``run_registry`` YAML runs use (Q6=A). It
    holds a live ``Process`` handle so it is never persisted; the journal (U3) is
    the sole durable truth. Carries the FULL attribute surface the base
    ``get_run_status`` snapshot + cancel dispatch read (``state``, ``cancelled``,
    ``current_step_id``, ``step_states``, timestamps) so those work unmodified on
    a script record. NO persistent ``source``/``path`` field (BR-30) — the durable
    source lives in the journal's ``spec_snapshot``.
    """

    run_id: str
    workflow_name: str
    state: RunState
    cancelled: bool
    current_step_id: Optional[str]
    step_states: Dict[str, StepRunState]
    process: Optional[asyncio.subprocess.Process]
    generation: str
    started_at: str
    finished_at: Optional[str]
    tier: str = "script"
    working_directory: Optional[str] = None
    # The terminal that started (or resumed) this run, when an agent did
    # (``WorkflowRunRequest.caller_id``). The run-step handler reads it from THIS
    # record for every step the script dispatches and passes it to
    # ``run_agent_step`` as ``delegating_terminal_id``, so script-tier workers are
    # bounded by that terminal's recorded delegation ceiling exactly like YAML
    # steps (utils/delegation.py). The script subprocess asserts nothing: the
    # record, keyed by the generation-fenced run id, is the source. None for an
    # operator-started run.
    caller_id: Optional[str] = None
    # Inspection may use a terminal row only after any resume has reopened it.
    journal_reopened: bool = True


def run_root_for(env: Optional[Dict[str, str]]) -> Optional[str]:
    """Return the recorded root for the script run named by a step environment."""
    run_id = (env or {}).get("CAO_WORKFLOW_RUN_ID")
    record = run_registry.get(run_id) if isinstance(run_id, str) else None
    return record.working_directory if isinstance(record, ScriptRunRecord) else None


def build_script_snapshot(
    spec: Any,
    *,
    working_directory: str,
    launch_guard: Optional[Dict[str, Any]],
) -> str:
    """Serialize the durable source snapshot and its launch-time drift guard."""
    return json.dumps(
        {
            "source": spec.source,
            "path": spec.path,
            "content_hash": getattr(spec, "content_hash", None),
            "working_directory": working_directory,
            "launch_guard": launch_guard,
        }
    )


def step_delegating_terminal_id(env_vars: Optional[Dict[str, str]]) -> Optional[str]:
    """The terminal whose delegation ceiling bounds a script-tier run-step call.

    Same guard as ``make_step_terminal_recorder``: returns ``None`` (operator
    path, unchanged) unless the call names a live ``ScriptRunRecord`` through
    ``CAO_WORKFLOW_RUN_ID``; then it is that record's ``caller_id``. The
    generation fence has already run by the time the handler calls this, so a
    stale or forged run id never reaches the lookup.
    """
    if not env_vars:
        return None
    run_id = env_vars.get("CAO_WORKFLOW_RUN_ID")
    if not run_id:
        return None
    record = run_registry.get(run_id)
    if not isinstance(record, ScriptRunRecord):
        return None
    return record.caller_id


def fields_refused_under_run_token(
    run_id: str,
    *,
    caller_id: Optional[str],
    caller_ceiling: Optional[List[str]],
    handoff_fields: Mapping[str, Any],
) -> List[str]:
    """Name the run-step body fields a run-token caller may not set (issue #829).

    A run token serves its own run and nothing else, and the server knows which
    run that is. So, unlike an operator bearer, it can check what the body
    asserts about the caller:

    * ``caller_id`` may be absent or repeat the run's recorded starter
      (``ScriptRunRecord.caller_id``). ``create_terminal`` bounds a new terminal
      by ``caller_id`` ahead of the run's own starter, so any other value would
      let a script pick the delegation ceiling, supervisor and working
      directory of a terminal it does not run under. With no live record there
      is no starter to repeat, and any ``caller_id`` is refused.
    * ``caller_ceiling`` is refused when the run has a starter. It is the
      ceiling of a caller with no row on this node; a run with a starter is
      bounded by that starter's row.
    * ``handoff_fields`` (``orchestration_type``, ``delegation_message``,
      ``claim_id``, ``job_id``) belong to a handoff, which a script step is not.
      Any that is set is refused.

    Returns the offending field names, empty when the body is acceptable. Names
    only: no value from the request is put in the result.
    """
    record = run_registry.get(run_id)
    starter = record.caller_id if isinstance(record, ScriptRunRecord) else None
    refused: List[str] = []
    if caller_id is not None and caller_id != starter:
        refused.append("caller_id (other than the run's own starter)")
    if caller_ceiling is not None and starter is not None:
        refused.append("caller_ceiling")
    refused.extend(name for name, value in handoff_fields.items() if value is not None)
    return refused


class OrphanedScriptRunError(Exception):
    """A script-tier run-step call names a journaled script run with no live record.

    The in-memory ``ScriptRunRecord`` carries the run's caller binding; after a
    server restart it is gone while the script subprocess may still be running
    and its generation still matches the journal. Launching such a step would
    bound it by nothing. Refused at the route (403); ``cao workflow resume``
    rebuilds the record from the journal, including the original caller.
    """


def require_live_script_run(run_id: Optional[str]) -> None:
    """Refuse a script-tier run-step whose run is journaled but not live.

    No-op when ``run_id`` is None, names a live ``ScriptRunRecord``, or names a
    run the journal does not know as ``tier='script'`` (YAML and handoff callers
    never reach here with a script row). Only the orphan shape raises.
    """
    if not run_id:
        return
    if isinstance(run_registry.get(run_id), ScriptRunRecord):
        return
    try:
        row = workflow_journal.get_run(run_id)
    except Exception:  # noqa: BLE001 — an unreadable journal cannot prove liveness
        row = None
    if row is not None and row.tier == "script":
        raise OrphanedScriptRunError(
            f"run '{run_id}' is a script-tier run with no live record on this server "
            f"(the server restarted since it started, or it was never started here), so "
            f"its caller binding and delegation ceiling cannot be evaluated; the step is "
            f"refused rather than launched unbounded. Resume the run with "
            f"`cao workflow resume {run_id}` to rebuild it from the journal."
        )


# ---------------------------------------------------------------------------
# A7 — bounded ring-buffer capture (Q7=A, NFR-REL-1 intent)
# ---------------------------------------------------------------------------
_RING_OVERLAP = 4096  # bytes kept beyond the cap, only to choose a safe cut
_NOTHING_KEPT = (
    "nothing shown, because the last line is too long or a cut could expose part of a credential"
)


class _RingBuffer:
    """A bounded, tail-retaining byte buffer for one subprocess stream (E3).

    Appends chunks; once the accumulated size exceeds ``cap`` the oldest bytes
    are dropped and ``truncated`` latches True. ``text()`` decodes the retained
    tail and, when truncated, prepends a one-line marker so a reader (sentinel
    scan / error field) knows the head was dropped. Bounding memory this way is
    what stops a chatty/runaway child from OOMing the single API process.

    The text is redacted later, by its consumers, so the cut must not split a
    credential: the rest of it would no longer match a pattern. The buffer holds
    ``_RING_OVERLAP`` bytes more than ``cap`` for ``redactable_tail`` to see what
    the cut would separate.

    ``sentinel_seen`` latches when a line of the stream starts with the sentinel
    prefix, so that a result line dropped later is still known.
    """

    __slots__ = ("_buf", "_cap", "sentinel_seen", "truncated")

    def __init__(self, cap: int) -> None:
        self._buf = bytearray()
        self._cap = cap
        self.sentinel_seen = False
        self.truncated = False

    def append(self, chunk: bytes) -> None:
        # Start early enough to find a prefix that began in an earlier chunk.
        search_from = max(0, len(self._buf) - len(_SENTINEL_BYTES) + 1)
        self._buf.extend(chunk)
        while not self.sentinel_seen:
            at = self._buf.find(_SENTINEL_BYTES, search_from)
            if at < 0:
                break
            # 0 is the start of the stream: the buffer never shrinks below the overlap.
            self.sentinel_seen = at == 0 or self._buf.endswith(_LINE_BREAKS, 0, at)
            search_from = at + 1
        if len(self._buf) > self._cap:
            self.truncated = True
            # Drop the oldest bytes, keep the last ``cap`` plus the overlap (tail).
            del self._buf[: -(self._cap + _RING_OVERLAP)]

    def text(self) -> str:
        """The retained text. Slow once truncated: call it off the event loop."""
        if self.truncated:
            # Once the buffer is full, bytes before it may be gone as well.
            dropped = len(self._buf) >= self._cap + _RING_OVERLAP
            tail = redactable_tail(bytes(self._buf), len(self._buf) - self._cap, dropped=dropped)
            shown = "showing tail only" if tail else _NOTHING_KEPT
            return f"[... output truncated: exceeded {self._cap} bytes; {shown} ...]\n{tail}"
        return self.raw_text()

    def raw_text(self) -> str:
        """Everything retained, uncut. It can start inside a credential: never show it."""
        return self._buf.decode("utf-8", errors="replace")


async def _pump(stream: Optional[asyncio.StreamReader], ring: _RingBuffer) -> None:
    """Drain one subprocess pipe into a bounded ring buffer (A7, M2 no-deadlock).

    Runs as a dedicated asyncio reader task for the life of the process, so both
    pipes are drained CONCURRENTLY with the exit await. A literal ``await exit;
    then read`` deadlocks: once the ~64KB OS pipe buffer fills, the child blocks
    on write while U4 waits for an exit that can never arrive. Reads in bounded
    chunks (never ``.read()`` unbounded) so the ring cap actually bounds memory.
    """
    if stream is None:
        return
    while True:
        chunk = await stream.read(65536)
        if not chunk:  # EOF — the write end closed
            return
        ring.append(chunk)


# ---------------------------------------------------------------------------
# A6 — sentinel last-match scan (Q2=A, ADR-4)
# ---------------------------------------------------------------------------
def _scan_sentinel(stdout_text: str) -> Tuple[Optional[Any], List[str]]:
    """Extract the run-level ``output`` from the captured stdout tail (A6).

    Last-match-wins over lines prefixed ``CAO_WORKFLOW_OUTPUT:`` (robust to a
    script that prints progress then a final result). Zero matches -> ``(None,
    [])`` (absent -> null, ADR-4). A last line whose payload is not valid JSON
    keeps the run COMPLETED (exit 0 already succeeded — the author's encoding bug
    is not a run failure) but records ``output=None`` + a warnings note so the bug
    stays visible (BR-9). Only ever reached on exit 0 (BR-9a).
    """
    matches = [line for line in stdout_text.splitlines() if line.startswith(_SENTINEL_PREFIX)]
    if not matches:
        return (None, [])
    payload = matches[-1][len(_SENTINEL_PREFIX) :]
    try:
        return (json.loads(payload), [])
    except (json.JSONDecodeError, ValueError):
        return (
            None,
            [
                "malformed sentinel payload: CAO_WORKFLOW_OUTPUT: line present but "
                "not valid JSON — output recorded as null"
            ],
        )


def _read_output(stdout_ring: _RingBuffer) -> Tuple[Optional[Any], List[str]]:
    """``_scan_sentinel`` over the captured stdout, with a warning if the cut lost the result."""
    text = stdout_ring.text()
    output, warnings = _scan_sentinel(text)
    if stdout_ring.sentinel_seen and not any(
        line.startswith(_SENTINEL_PREFIX) for line in text.splitlines()
    ):
        warnings.append(
            f"the {_SENTINEL_PREFIX} line was dropped, because stdout exceeded "
            f"{WORKFLOW_SCRIPT_LOG_CAP} bytes and only its end is kept; output recorded as null"
        )
    return output, warnings


def _record_gate(record: ScriptRunRecord, rc: int, stdout_ring: _RingBuffer) -> bool:
    """Store the gate the script stopped at, if any (issue #641). ``rc`` is 0 or the gate's code.

    The script stopped at a gate only if its exit code and ONE gate line both say so. Raises
    when they disagree, on a malformed line and on a store fault, so that the caller settles
    neither COMPLETED nor AWAITING_APPROVAL. Reads the uncut tail, because ``text()`` can drop
    the gate line to protect a credential printed before it.

    A gate line names this run and generation, or neither if ``gate()`` ran in a process that the
    script started without its environment. Any other line with the prefix is only text that the
    script printed, for example the output of an agent. The cost of the second form: printed text
    with a line that starts with the prefix and ``::`` fails a run that would have completed.
    """
    prefixes = (f"{_GATE_PREFIX}{record.run_id}:{record.generation}:", f"{_GATE_PREFIX}::")
    lines = [x for x in stdout_ring.raw_text().splitlines() if x.startswith(prefixes)]
    if rc == 0 and not lines:
        return False
    if not lines:
        raise ValueError(f"{rc} is the exit code of gate(), but no gate line was found")
    if rc == 0 or len(lines) > 1:
        raise ValueError("the script went on after a gate that is not approved")
    payload = json.loads(lines[-1].split(":", 3)[3])
    name, summary, artifacts = payload["gate"], payload["summary"], payload["artifacts"]
    _validate_key_part(name, "gate name")
    if not isinstance(summary, (str, type(None))):
        raise ValueError("the gate summary must be a string")
    if not isinstance(artifacts, list) or not all(isinstance(a, str) for a in artifacts):
        raise ValueError("the gate artifacts must be a list of strings")
    gate_store.record_reached(
        record.run_id,
        name,
        redact_secrets(summary)[0] if summary else summary,
        [redact_secrets(a)[0] for a in artifacts],
    )
    return True


# ---------------------------------------------------------------------------
# Env construction (INV-2) — constructed allowlist, nothing inherited-and-extended
# ---------------------------------------------------------------------------
def build_env(
    run_id: str,
    generation: str,
    inputs: Optional[Dict[str, Any]] = None,
    *,
    resume: bool = False,
    approved_gates: Sequence[str] = (),
) -> Dict[str, str]:
    """Build the exact 6-key constructed spawn env (INV-2, NFR-SEC-2, BR-26, BR-A5).

    U2 (issue #505) promotes this from the module-private ``_build_env`` to a
    PUBLIC seam (ADR-3): the async submission path's background task in
    ``api/main.py`` constructs the script env here rather than reaching into a
    leading-underscore name, and the 6-key env-construction contract stays
    single-homed in this module. ``_build_env`` remains as a backward-compat alias
    (below) so existing internal/test callers are byte-identical (CR-1).

    The spawn env is CONSTRUCTED, never ``os.environ`` inherited-and-extended:
    exactly ``{CAO_WORKFLOW_RUN_ID, CAO_WORKFLOW_GENERATION, CAO_API_BASE_URL,
    CAO_WORKFLOW_INPUTS, PATH, HOME}`` (+ ``CAO_WORKFLOW_RESUME=1`` on resume). No
    secret in the API process environment can leak into the child. The one
    credential the child does get, its own run token (issue #829), is not built
    here: ``_drive_process`` adds it at spawn, because it lives exactly as long
    as that process's drive. ``PATH``/
    ``HOME`` are the OS floor a Python subprocess needs to exec + resolve its
    interpreter/home; they are deliberately NOT in U2's forwarded allowlist (a
    script that tries to forward them on a run-step call is 422'd — the two-clause
    fence, B1).

    Unit A (FR-A3, ADR-2): ``CAO_WORKFLOW_INPUTS`` carries the compact-JSON
    RESOLVED inputs map (defaults filled, types checked at the route). ``inputs``
    defaults to ``{}`` so the two-arg legacy call site (no inputs) still yields
    ``"{}"``. NO cap check here — the 32KiB cap is enforced at the run route
    BEFORE any journal write (ADR-5), not on this delivery seam.

    ``approved_gates`` adds its key only when a person approved a gate (issue #641).
    """
    inputs = inputs or {}
    env = {
        "CAO_WORKFLOW_RUN_ID": run_id,
        "CAO_WORKFLOW_GENERATION": generation,
        "CAO_API_BASE_URL": API_BASE_URL,
        "CAO_WORKFLOW_INPUTS": json.dumps(inputs, separators=(",", ":")),
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
    }
    if resume:
        env["CAO_WORKFLOW_RESUME"] = "1"
    if approved_gates:
        env[_APPROVED_GATES_VAR] = json.dumps(approved_gates)
    return env


# Backward-compat alias for the pre-U2 module-private name. The 6-key env contract
# is single-homed in ``build_env`` (above); this alias keeps existing internal
# callers and tests byte-identical (CR-1) — it is the SAME function object.
_build_env = build_env


def _now() -> str:
    """ISO-8601 Z timestamp (bookkeeping only — never an ordering key)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _bump(generation: str) -> str:
    """Monotonically bump a string generation (INV-6). Non-int -> restart at '1'->'2'."""
    try:
        return str(int(generation) + 1)
    except (ValueError, TypeError):
        # A corrupt/non-integer generation must still advance so a straggler is
        # fenced; anchor to "2" (one past the "1" default) rather than raising.
        return "2"


# ---------------------------------------------------------------------------
# A4 — _terminate (shared SIGTERM -> grace -> SIGKILL escalation, Q3=A)
# ---------------------------------------------------------------------------
async def _terminate(process: asyncio.subprocess.Process, grace: float) -> None:
    """Escalate a subprocess to exit within ``grace`` (A4, BR-10/11/12).

    Signals the OS PROCESS (``record.process``), NOT the process group: a group
    kill could reach the API server's own session (Q3=A). Child agent terminals
    are torn down explicitly by the sweep (A5), not by a group signal. Cooperative
    SIGTERM first, then a hard SIGKILL if the child does not exit within ``grace``.
    Used identically by the timeout reaper and cancel, so the observable total
    bound stays the single value ``WORKFLOW_SCRIPT_TIMEOUT + TERM_GRACE``.
    Both waits use ``_wait_for_exit``: a process the script started can hold its
    pipes, and a plain ``wait()`` would then block until that process exits.
    """
    if process.returncode is not None:
        return  # already exited — nothing to signal or reap
    try:
        process.terminate()  # SIGTERM — cooperative
    except ProcessLookupError:
        return  # raced to exit between the check and the signal
    try:
        await asyncio.wait_for(_wait_for_exit(process), timeout=grace)
    except asyncio.TimeoutError:
        if process.returncode is not None:
            return  # exited on SIGTERM between two returncode polls
        try:
            process.kill()  # SIGKILL — hard stop
        except ProcessLookupError:
            return
        await _wait_for_exit(process)  # reap the zombie


async def _wait_for_exit(process: asyncio.subprocess.Process) -> None:
    """Return once the process itself has exited, pipes closed or not (A1 Step 3 reaper).

    ``process.wait()`` alone is not that signal. From Python 3.11 a ``wait()``
    that starts before the exit also waits for stdout and stderr to reach EOF,
    and a background process the script started inherits both pipes, so it can
    hold ``wait()`` open long after the script is gone. ``returncode`` is set
    when the script exits, on every supported version, so it is checked
    alongside the ``wait()``.
    """
    waiter = asyncio.ensure_future(process.wait())
    try:
        while process.returncode is None and not waiter.done():
            await asyncio.wait({waiter}, timeout=_EXIT_POLL_INTERVAL)
    finally:
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)


async def _await_exit_within_bound(process: asyncio.subprocess.Process, timeout: float) -> None:
    """Await the process exit under the wall-clock bound (A1 Step 3 reaper).

    A thin ``asyncio.wait_for(_wait_for_exit(process))`` wrapper that converts the
    elapsed bound into a ``TimeoutBound`` the caller's timeout arm handles (reap ->
    sweep -> FAILED,kind=timeout). Any other exit (natural, signal) returns.
    """
    try:
        await asyncio.wait_for(_wait_for_exit(process), timeout=timeout)
    except asyncio.TimeoutError as e:
        if process.returncode is not None:
            # The exit landed between two returncode polls just before the bound
            # elapsed. asyncio has already recorded it, so it is not a timeout.
            return
        raise TimeoutBound(
            f"script subprocess did not exit within {timeout}s wall-clock bound"
        ) from e


# ---------------------------------------------------------------------------
# A5 — orphan reconciliation sweep (_reconcile_orphans, Q4=A, FR-1.5)
# ---------------------------------------------------------------------------
def _close_journal_terminal(run_id: str, terminal_id: str) -> bool:
    """Close the terminal of a journal row only if its own backend object is live (blocking).

    A journal row can be older than this process, and the teardown closes an
    ordinary terminal by its tmux session and window names, which a later terminal
    can reuse. The exact-identity probe reads the terminal's own identity instead
    (on tmux, the ``@cao_terminal_id`` stamped at creation), so a replacement that
    took over the names is never closed.
    A live terminal keeps the names in its row, because the tmux client reverts a
    window rename. So a replacement gets the names only after this terminal is gone.
    The probe and the teardown run under one ``session_lifecycle_lock``. A create
    takes the same lock, so no terminal can take over the names between them.
    Anything not proven fails closed: the sweep leaves that terminal alone. On herdr
    the probe cannot yet prove a CAO terminal live (#1565), so this closes nothing.
    Returns whether this call closed the terminal.
    """
    metadata = get_terminal_metadata(terminal_id)
    session_name = metadata.get("tmux_session") if metadata else None
    if not session_name:
        return False  # no registry row, so there is no window to close
    with session_lifecycle_lock(str(session_name)):
        try:
            # Another teardown can remove the row while this one waits for the lock.
            metadata = get_terminal_metadata(terminal_id)
            if not metadata:
                return False
            outcome = (
                get_backend()
                .cleanup_terminal_exact(
                    terminal_id,
                    metadata.get("tmux_session"),
                    metadata.get("tmux_window"),
                    close=False,
                )
                .outcome
            )
        except Exception as exc:  # noqa: BLE001 — an unreadable identity is not proof
            reason = f"identity check failed: {exc}"
        else:
            if outcome == TerminalCleanupOutcome.STILL_PRESENT:
                # The lock is not reentrant, so use the teardown that takes none.
                return terminal_service._delete_terminal_locked(
                    terminal_id, end_reason="stale_cleanup"
                )
            reason = outcome.value
    logger.info(
        "orphan sweep: run '%s' leaves journal terminal '%s' (its own backend object is "
        "not proven live: %s)",
        run_id,
        terminal_id,
        reason,
    )
    return False


async def _reconcile_orphans(run_id: str) -> None:
    """Tear down in-flight step terminals on any abnormal end (A5, best-effort).

    Keyed off the IN-FLIGHT step set (not a single ``current_step_id``) so
    concurrent fan-out terminals are all reclaimed (Q4=A, BR-14). The live source
    of ``terminal_id`` is the in-memory ``ScriptRunRecord.step_states`` (BR-31
    fallback 5b, code-generation-plan CONTRADICTION #5). Falls back to the journal's
    step rows if no live record is present. A terminal can outlive the API process,
    so such a row can still name a live terminal. The fallback therefore tears down
    only a terminal whose own backend object is proven live under the session
    lifecycle lock (``_close_journal_terminal``).

    Honors the project non-blocking Mandate: every failure is logged + swallowed
    (``# noqa: BLE001``) — a teardown failure NEVER fails the run (INV-4).
    """
    try:
        terminal_ids: List[str] = []
        record = run_registry.get(run_id)
        if isinstance(record, ScriptRunRecord):
            for st in record.step_states.values():
                if st.terminal_id is not None and st.state.value not in _TERMINAL_STEP_STATES:
                    terminal_ids.append(st.terminal_id)
        else:
            # No live record (e.g. rebuilt-then-discarded) — best-effort journal read.
            steps = await asyncio.to_thread(workflow_journal.get_steps, run_id)
            closed = 0
            for srow in steps:
                # The durable source (5a): the script tier records each step's
                # terminal on its row through begin_step and settle_step.
                tid = getattr(srow, "terminal_id", None)
                if tid is None or srow.state in _TERMINAL_STEP_STATES:
                    continue
                try:
                    # Blocking: it waits for the session lifecycle lock, so not on the loop.
                    if await asyncio.to_thread(_close_journal_terminal, run_id, tid):
                        closed += 1
                except (
                    Exception
                ) as exc:  # noqa: BLE001 — teardown is best-effort; never fail the run (INV-4)
                    logger.warning(
                        "orphan sweep: run '%s' failed to tear down terminal '%s': %s",
                        run_id,
                        tid,
                        exc,
                    )
            if not closed:
                # Log it so operators aren't misled into thinking the sweep closed
                # a terminal.
                logger.info(
                    "orphan sweep: run '%s' has no live record, and the journal "
                    "fallback closed no terminal",
                    run_id,
                )

        for terminal_id in terminal_ids:
            try:
                # Blocking: it waits for the session lifecycle lock, so not on the loop.
                await asyncio.to_thread(
                    terminal_service.delete_terminal, terminal_id, end_reason="stale_cleanup"
                )
            except (
                Exception
            ) as exc:  # noqa: BLE001 — teardown is best-effort; never fail the run (INV-4)
                logger.warning(
                    "orphan sweep: run '%s' failed to tear down terminal '%s': %s",
                    run_id,
                    terminal_id,
                    exc,
                )
    except (
        Exception
    ):  # noqa: BLE001 — non-blocking Mandate: the sweep never raises into the drive path
        logger.warning(
            "orphan reconciliation for run '%s' failed (best-effort)", run_id, exc_info=True
        )


# ---------------------------------------------------------------------------
# BR-31 in-memory terminal recorder — wired into the server-side run-step path
# ---------------------------------------------------------------------------
def script_step_of(env_vars: Optional[Mapping[str, str]]) -> Optional[Tuple[str, str]]:
    """Identify a marked step of a live server-side script run."""
    if not env_vars:
        return None
    run_id = env_vars.get("CAO_WORKFLOW_RUN_ID")
    step_id = env_vars.get("CAO_WORKFLOW_STEP_ID")
    if not run_id or not step_id or not isinstance(run_registry.get(run_id), ScriptRunRecord):
        return None
    return run_id, step_id


def workflow_step_of_terminal(terminal_id: str) -> Optional[Tuple[str, str]]:
    """Advisory match of a recorded live YAML or script step; never inspect env vars."""
    from cli_agent_orchestrator.services import workflow_service

    for run_id, record in list(workflow_service.run_registry.items()):
        if record.state != RunState.RUNNING:
            continue
        for step_id, step in list(record.step_states.items()):
            if step.state == StepState.RUNNING and step.terminal_id == terminal_id:
                return run_id, step_id
    return None


def make_step_terminal_recorder(
    env_vars: Optional[Dict[str, str]],
) -> Optional[Callable[[str, str], None]]:
    """Build the ``on_step_terminal_ready`` callback for a script-tier run-step call.

    Returns ``None`` (no-op) unless the call carries both ``CAO_WORKFLOW_RUN_ID``
    and ``CAO_WORKFLOW_STEP_ID`` AND that run is a live ``ScriptRunRecord`` in the
    registry — i.e. only genuine script run-step calls record a terminal for the
    sweep, so YAML and handoff callers are wholly unaffected and reach no journal
    write and no redaction at all (BR-9/SR-9).

    The returned callback takes ``(terminal_id, call_fingerprint)`` and does four
    things, in order, for the terminal this step will run on — whether
    ``run_agent_step`` made it or reused one (issue #583, unit
    ``settlement-rewire`` BR-3):

    1. records ``terminal_id`` into the shared record's ``step_states[step_id]``
       (BR-31, unchanged), seeding a RUNNING ``StepRunState`` if the key is not
       yet present so a mid-flight call is visible even before its first journal
       write;
    2. PUBLISHES ``call_fingerprint`` onto that same ``StepRunState`` (BR-2). The
       value is computed by ``run_agent_step`` in the one window
       ``step-fingerprint``'s BR-5 permits and cannot be published there:
       ``workflow_service`` — which owns ``StepRunState`` and ``run_registry`` —
       imports ``run_agent_step``, so the reverse import would be circular. It
       therefore arrives as this callback's second argument;
    3. clears the structured output that an earlier attempt at this step returned,
       before the agent has its prompt;
    4. writes the durable RUNNING row via ``workflow_journal.begin_step``, so a
       crash in the execution window leaves the row ``running`` rather than
       absent (FR-4 guard 1 / INV-2). The row also names ``terminal_id``, because
       the run view and the step screen and transcript routes read a step's
       terminal from its row only.

    The journal write is BEST-EFFORT (BR-10/INV-4): ``begin_step`` raises and this
    caller catches, because failing to record a RUNNING row degrades resumability
    and must never fail a step that is about to run.
    """
    step = script_step_of(env_vars)
    if step is None:
        return None
    run_id, step_id = step
    record = cast(ScriptRunRecord, run_registry[run_id])

    def _record(terminal_id: str, call_fingerprint: str) -> None:
        from cli_agent_orchestrator.models.workflow import StepState

        st = record.step_states.get(step_id)
        if st is None:
            st = StepRunState(step_id=step_id, state=StepState.RUNNING)
            record.step_states[step_id] = st
        st.terminal_id = terminal_id
        # BR-2: in-memory publication. The durable column is begin_step's to write.
        st.call_fingerprint = call_fingerprint
        # The store is keyed by step, not attempt. Cleared here and not when a step fails,
        # because the agent of a timed-out attempt can return its output after the failure.
        step_output_store.delete(run_id, step_id)

        try:
            workflow_journal.begin_step(
                run_id, step_id, _now(), call_fingerprint, terminal_id=terminal_id
            )
        except (
            Exception
        ) as e:  # noqa: BLE001 — journal write is best-effort; resumability degraded only (INV-4)
            # The fingerprint is NEVER echoed into this line (SR-7) — a digest in a
            # log is noise, and the habit of logging "the value that failed" is what
            # would eventually put a prompt there.
            logger.warning(
                "journal: script step '%s/%s': failed to write the running row "
                "(resumability degraded; the run view lacks this terminal until the "
                "step settles): %s",
                run_id,
                step_id,
                e,
            )

    return _record


# ---------------------------------------------------------------------------
# In-memory recorder for a REPLAYED step (PR #628 review, Copilot F4)
# ---------------------------------------------------------------------------
def record_step_replay(env_vars: Optional[Dict[str, str]]) -> Optional[Callable[[], None]]:
    """Build the callback that makes a REPLAYED step visible in the run's result.

    THE THIRD SIBLING OF ``make_step_terminal_recorder`` AND ``record_step_completion``, with
    the identical guard (both env vars AND a live ``ScriptRunRecord``), and the one that only
    the replay path calls. It exists because the replay branch returns BEFORE
    ``run_agent_step``, which is deliberate — that early return is the only way to create no
    terminal, fire neither of the other two callbacks and write no durable row
    (``run-step-replay-branch`` BR-4). The cost was that ``ScriptRunRecord.step_states`` never
    learned the step happened, and ``_finalize`` builds ``WorkflowRunResult.steps`` from that
    map ALONE while ``resume_script_run`` reconstructs the record with ``step_states={}``. A
    fully replayed resume therefore returned ``steps=[]`` with every journal row intact — the
    run reported doing nothing, having correctly done nothing twice.

    IN MEMORY ONLY. It writes NOTHING to the journal, which is what keeps BR-4 true: a replay
    still creates no terminal and issues no ``begin_step``/``settle_step``. The distinction
    matters — "record that the step is settled" and "settle the step" are different acts, and
    only the second would falsify BR-4 (and bump ``attempts`` for work nothing performed).

    HYDRATED FROM THE DURABLE ROW, NOT FROM THE ENVELOPE OR A DEFAULT. The row is authoritative
    about ``state``, ``attempts``, ``output_json`` and ``error``; the envelope carries only
    ``status`` as free text plus the terminal id. Reconstructed with the SAME field binding
    ``workflow_service._rebuild_record_from_journal`` uses for the YAML tier, so the two tiers
    describe a journal-sourced step identically rather than each inventing a shape.

    It costs ONE extra journal read, and only on the replay path. The gate's own
    single-read budget (``replay-gate`` BR-13/NFR-2) is a property of ``decide``, which is
    unchanged; this read is the caller's, taken once per REPLAYED step in exchange for a
    truthful result. ``attempts`` is deliberately NOT incremented: nothing ran.

    BEST-EFFORT (INV-4, the posture every other bookkeeping call here takes). A read failure or
    an unreadable row degrades the run's step LIST — a reporting loss — and must never fail a
    step, so the caller wraps this and the body degrades to a minimal state rather than raising.
    """
    step = script_step_of(env_vars)
    if step is None:
        return None
    run_id, step_id = step
    record = cast(ScriptRunRecord, run_registry[run_id])

    def _record_replay() -> None:
        from cli_agent_orchestrator.models.workflow import StepState
        from cli_agent_orchestrator.services.workflow_service import _record_from_json

        row = workflow_journal.get_step(run_id, step_id)
        if row is None:
            # Not reachable through the gate (a REPLAY verdict requires a row it just read),
            # but this is bookkeeping: recording nothing is strictly better than raising into
            # a step that has already succeeded.
            logger.warning(
                "journal: script step '%s/%s': replayed with no readable row; "
                "the step will be absent from the run result",
                run_id,
                step_id,
            )
            return

        try:
            state = StepState(row.state)
        except ValueError:
            # One unknown state value must not cost the whole entry. The same degradation
            # ``_rebuild_record_from_journal`` takes on a corrupt row, with the same reasoning:
            # a wrong-but-plausible state is worse than an honest fallback, and RUNNING is what
            # the step's own in-memory seed would have said.
            logger.warning(
                "journal: script step '%s/%s': replayed row carries an unrecognised state; "
                "recording it as running",
                run_id,
                step_id,
            )
            state = StepState.RUNNING

        st = StepRunState(
            step_id=step_id,
            state=state,
            attempts=row.attempts,
            output=_record_from_json(row.output_json),
            error=row.error,
            # ``terminal_id`` IS DELIBERATELY LEFT UNSET, and this is the one field where
            # copying the durable value would be a defect rather than a fidelity win. The
            # terminal a replayed step originally ran on NO LONGER EXISTS — that is exactly
            # what ``RunStepResponse.replayed`` was added to tell a consumer (SR-4). This field
            # is read by ``_reconcile_orphans`` to pick terminals to TEAR DOWN, so a dead id
            # here is an instruction to delete something that is gone. Today the sweep would
            # skip it anyway (it also requires a non-terminal step state, and a replayed step
            # is settled), but that is a second condition holding the safety, not this one —
            # and rule 8 of the replay gate is the reminder that a state set can gain members.
            terminal_id=None,
            call_fingerprint=row.call_fingerprint,
        )
        record.step_states[step_id] = st

    return _record_replay


# ---------------------------------------------------------------------------
# Settle-time sanitisation of the two free-content columns (issue #583, unit
# ``settlement-rewire`` SR-1..SR-6). ``settle_step`` persists what it is given and
# ``build_envelope`` sanitises ``last_message`` only, so ``error`` and
# ``output_json`` arrive raw and unbounded — and ``error`` is where a provider's
# failure text lands, the likeliest place in the system for a credential to appear
# verbatim. THE TWO COLUMNS GET DELIBERATELY DIFFERENT TREATMENT (TD-6), because
# they are two kinds of thing: ``error`` is free text where truncation is harmless,
# ``output_json`` is a document both readers ``json.loads`` (``api/main.py``'s
# ``_json_or_none`` and ``workflow_service``'s ``_record_from_json``).
#
# Both transformations are LOSSY BUT TOTAL (SR-6): neither raises, so a verbose
# agent cannot fail a run by talking too much and a settle never strands a step
# that already succeeded.
# ---------------------------------------------------------------------------
_ERROR_TRUNCATION_MARKER = (
    "[... error truncated: {dropped} leading bytes dropped; showing tail ...]\n"
)
"""Prepended to a truncated ``error`` (SR-3).

``error`` has no ``truncated`` flag column — ``StepResultEnvelope`` carries one for
``result_json``, this column carries nothing — so a truncation would otherwise be
invisible. Tail-first truncation makes that actively misleading: the stored text
begins mid-traceback with no ``Traceback (most recent call last):`` header, so a
human sees something that looks MALFORMED rather than TRUNCATED and debugs the
wrong thing. Redaction needs no such marker: ``[REDACTED:<name>]`` is already
inline and announces itself.
"""


def _sanitise_error(error: Optional[str]) -> Optional[str]:
    """Redact, then bound tail-first, then mark. TOTAL — never raises (SR-1/SR-2/SR-3).

    THE ORDER IS A SECURITY REQUIREMENT, not an implementation preference
    (``result-envelope`` SR-1). Bounding first would show the redactor only the kept
    region, so a credential in the dropped head would never be seen — and a
    credential STRADDLING the boundary would be cut in half, defeating the pattern
    match while persisting the surviving fragment. A partial credential is not safe
    for being partial: an AWS key prefix or a PEM header is itself a signal.

    THE KEPT REGION IS THE TAIL, deliberately diverging from ``build_envelope``,
    which keeps the PREFIX of ``last_message`` (SR-2). Not an inconsistency —
    different data. A message's meaning is front-loaded; a Python traceback's is
    back-loaded, with the innermost frames and the actual exception last, so
    truncating a traceback head-first keeps the least useful end. This is also why
    no second byte constant was introduced (TD-2): the problem with 32 KiB for a
    traceback was never the size, it was the direction.

    THE MARKER IS SIZED INTO THE BOUND, NOT ADDED AFTER IT (SR-3) — otherwise the
    rule enforcing the cap is what breaks it. The marker names the dropped byte
    count, so its own length is not a constant and ``cap - len(marker)`` is
    circular. Resolved by reserving the marker's length AT ITS UPPER BOUND (the
    count rendered as the whole input's byte length): the real dropped count can
    never exceed that, so it can never render wider, and
    ``len(marker) + len(kept) <= cap`` holds by construction.
    """
    if error is None:
        return None

    # 1. REDACT FIRST — the whole text, before anything is dropped.
    text, _fired = redact_secrets(error)
    # ``fired`` is deliberately discarded: redaction cascades, so a later pattern can
    # match an earlier ``[REDACTED:<name>]`` marker and the name would be evidence
    # that looks precise and is not (unit 2's SR-4). The inline markers are the record.

    cap = WORKFLOW_JOURNAL_RESULT_MAX_BYTES
    encoded = text.encode("utf-8")
    total = len(encoded)
    if total <= cap:
        # Inclusive boundary: text of exactly the bound is NOT truncated, matching
        # ``build_envelope``. No marker, because nothing was dropped.
        return text

    # 2. BOUND, keeping the TAIL, with the marker's worst-case length reserved.
    reserve = len(_ERROR_TRUNCATION_MARKER.format(dropped=total).encode("utf-8"))
    keep = cap - reserve
    if keep <= 0:
        # Unreachable at the shipped 32 KiB cap (the marker is ~70 bytes) and kept
        # anyway, because a future edit LOWERING the cap is exactly how this becomes
        # reachable — and the one thing that must not happen then is the marker
        # itself breaching the cap it exists to advertise.
        return (
            _ERROR_TRUNCATION_MARKER.format(dropped=total)
            .encode("utf-8")[:cap]
            .decode("utf-8", errors="ignore")
        )
    # Slicing the UTF-8 encoding can split a multi-byte character at the head of the
    # kept region; ``errors="ignore"`` drops that partial sequence rather than
    # raising or emitting U+FFFD (``build_envelope``'s precedent).
    tail = encoded[total - keep :].decode("utf-8", errors="ignore")

    # 3. MARK, with the EXACT dropped count — measured after the decode, so a partial
    # character the decode discarded is counted as dropped rather than as kept.
    dropped = total - len(tail.encode("utf-8"))
    return _ERROR_TRUNCATION_MARKER.format(dropped=dropped) + tail


def _output_placeholder(reason: str, byte_length: int) -> str:
    """A small, VALID JSON document standing in for an ``output_json`` that was dropped.

    Used for both SR-5 (the re-serialised document exceeds the cap) and SR-4's
    unparseable input. Truncating a JSON document at a byte offset almost always
    invalidates it, and both readers parse this column — so the failure would surface
    at READ time, far from the write that caused it. A valid replacement recording the
    drop is the only action consistent with "correct by construction", and it is
    deliberately NOT a prefix of the original.
    """
    return json.dumps(
        {
            "cao_output_dropped": reason,
            "original_bytes": byte_length,
            "detail": (
                "the step's structured output was not persisted; see the run's "
                "result envelope and error for what the step reported"
            ),
        },
        separators=(",", ":"),
    )


def _sanitise_output_json(output_json: Optional[str]) -> Optional[str]:
    """Parse, redact each leaf string, re-serialise. TOTAL — never raises (SR-4/SR-5).

    NEVER A TEXT-LEVEL REDACTION. A ``redact_secrets`` run over the serialised
    document can match ACROSS a structural boundary — a value, its closing quote, part
    of the next key — and corrupt it. Parsing first makes the transformation correct by
    construction: redaction cannot break structure it never sees.

    An input that does not parse was never a valid document, so its shape is unknown
    and guessing at it is exactly what this function refuses to do — it stores the
    placeholder instead. An over-cap re-serialisation likewise becomes a placeholder
    rather than a truncation (SR-5).
    """
    if output_json is None:
        return None
    raw_bytes = len(output_json.encode("utf-8"))
    try:
        document = json.loads(output_json)
    except Exception:  # noqa: BLE001 — totality is the contract (SR-6); see the docstring
        return _output_placeholder("unparseable", raw_bytes)
    try:
        serialised = json.dumps(redact_json_leaves(document), separators=(",", ":"))
    except Exception:  # noqa: BLE001 — a value the walk cannot re-serialise (or a depth
        # limit) must still settle the step, so it degrades to the same placeholder.
        return _output_placeholder("unserialisable", raw_bytes)
    encoded_length = len(serialised.encode("utf-8"))
    if encoded_length > WORKFLOW_JOURNAL_RESULT_MAX_BYTES:
        return _output_placeholder("oversize", encoded_length)
    return serialised


# ---------------------------------------------------------------------------
# Per-step completion transition — wired into the server-side run-step path
# ---------------------------------------------------------------------------
def record_step_completion(
    env_vars: Optional[Dict[str, str]],
) -> Optional[
    Callable[
        [
            Optional[str],
            Optional[str],
            Optional[str],
            Optional[str],
            Optional[str],
            Optional[float],
        ],
        None,
    ]
]:
    """Build the RUNNING->COMPLETED/FAILED transition for a script-tier step.

    Mirrors ``make_step_terminal_recorder``'s guard exactly (BR-31 pattern):
    returns ``None`` (no-op) unless the call carries both ``CAO_WORKFLOW_RUN_ID``
    and ``CAO_WORKFLOW_STEP_ID`` AND that run is a live ``ScriptRunRecord`` in the
    registry — so YAML/handoff callers are wholly unaffected.

    The terminal-ready recorder seeds a step ``RUNNING`` when its terminal appears
    but nothing ever transitions it, so a completed script run would report every
    step frozen at ``running``/``attempts=0``/``output=null``. The returned callback
    settles the step at the end of a run-step call, matching the YAML tier's
    per-step transition (``workflow_service._run_step``):

    - success -> ``COMPLETED`` (or ``COMPLETED_UNVALIDATED`` when the worker's
      structured output is present but failed schema validation — the same
      missing==invalid distinction the YAML tier records), attempts incremented,
      any structured output copied onto the step state;
    - ``StepExecutionError`` (a crashed/timed-out step) -> ``FAILED`` with the
      error string recorded.

    THE CALLBACK TAKES
    ``(terminal_id, error, last_message, response_status=None, error_kind=None,
    waited_seconds=None)``.
    ``terminal_id`` is the settling call's own terminal, or ``None`` when that call
    had none. The run-step route tracks it through the ready hook on every arm, so
    the shared ``StepRunState`` is never the source.
    ``last_message`` is the step's raw text result, needed for the durable result
    envelope: a settled row with no envelope is precisely what FR-4 guard 1 exists
    to prevent, and an envelope built without the step's own output would satisfy
    the guard's letter while making every future replay serve an empty result.
    ``response_status`` is the original successful HTTP response status, which can
    intentionally differ from the journal state when structured output is
    unvalidated; its ``None`` default means no response existed, so FAILED arms
    retain their historical envelope status derived from ``StepState.FAILED``.
    ``last_message`` and ``response_status`` are both ``None`` on every failure arm,
    where the step produced no message — a FAILED step still gets an envelope (unit
    2 BR-1), because envelope ABSENCE must keep meaning *a crash between the
    writes* and never *the step failed*. ``error_kind`` is an additive trailing
    optional argument carrying ``StepExecutionError.kind`` onto a failed step; its
    default preserves every existing four-argument callback call.
    ``waited_seconds`` is the trailing optional the waiting-aware step returns
    (#1249): the seconds the step spent awaiting user answers, recorded onto the
    envelope so a replay reports the same split. Its ``None`` default preserves
    every existing five-argument callback call, and a waiting-unaware call
    passes ``None``, which the envelope serialiser omits from the stored JSON.

    ``provider``/``agent``/``prompt`` WERE PARAMETERS AND ARE GONE (TD-5). They
    existed only to compute the call fingerprint here, and the fingerprint no longer
    comes from here: ``run_agent_step`` computes it in the one window BR-5 permits
    and the terminal-ready hook publishes it onto ``StepRunState``. An inert
    parameter that reads as authoritative is the trap this issue has already hit
    twice (``diverged_fields``, ``attempts``), so they are dropped rather than kept
    and ignored.

    ONE DURABLE WRITE (BR-6). The former ``append_step`` + ``update_step`` pair is
    replaced by a single ``settle_step``, so state, count, envelope, output and
    error land in one statement and no window exists in which the row reads settled
    and carries no result (ADR-583-4). No ``attempts`` argument is passed — the
    count is SQL-owned and the parameter does not exist (unit 6 BR-5/BR-6).

    ``error`` and ``output_json`` are REDACTED AND BOUNDED here, by
    :func:`_sanitise_error` and :func:`_sanitise_output_json` (SR-1..SR-6). Unit 6
    assigned that debt to this unit: ``settle_step`` persists what it is given and
    ``build_envelope`` sanitises ``last_message`` only, so until this call site
    existed a settled row carried a redacted, bounded envelope beside a raw,
    unbounded ``error``.

    A journal failure only degrades durable status; it never fails the step
    (INV-4/BR-10).
    """
    step = script_step_of(env_vars)
    if step is None:
        return None
    run_id, step_id = step
    record = cast(ScriptRunRecord, run_registry[run_id])

    def _settle(
        terminal_id: Optional[str],
        error: Optional[str],
        last_message: Optional[str],
        response_status: Optional[str] = None,
        error_kind: Optional[str] = None,
        waited_seconds: Optional[float] = None,
    ) -> None:
        st = record.step_states.get(step_id)
        if st is None:
            # No prior RUNNING seed (e.g. the terminal-ready callback never fired) —
            # create the state so the transition is still recorded.
            st = StepRunState(step_id=step_id, state=StepState.RUNNING)
            record.step_states[step_id] = st
        # The caller names its own call's terminal, and None means that call had
        # none. The shared ``st`` is never the source: another request that runs
        # the same step again can have put its own terminal there.
        st.terminal_id = terminal_id
        st.attempts += 1

        if error is not None:
            st.state = StepState.FAILED
            st.error = error
            st.error_kind = error_kind
        else:
            # Adopt any structured output the worker returned via
            # ``workflow_return`` (keyed by the same run/step ids). A present but
            # unvalidated record settles COMPLETED_UNVALIDATED, mirroring the YAML
            # tier's _collect_structured_output; absent output stays COMPLETED.
            rec = step_output_store.get(run_id, step_id)
            if rec is not None:
                st.output = rec
                st.state = StepState.COMPLETED if rec.validated else StepState.COMPLETED_UNVALIDATED
            else:
                st.state = StepState.COMPLETED
            st.error = None
            st.error_kind = None

        # ONE best-effort durable write (BR-6): state, attempts, envelope, output and
        # error settle atomically, so the row can never read settled with no result.
        # Never raises into the step (INV-4).
        #
        # The in-memory ``st.error`` above stays RAW on purpose — it is process-local
        # and already surfaced by the existing status read. Sanitisation belongs at
        # the persistence boundary, which is the durable copy this unit is
        # accountable for (INV-5 is a persistence invariant).
        now = _now()
        try:
            raw_output_json = json.dumps(st.output.output) if st.output is not None else None
        except Exception:  # noqa: BLE001 — an unserialisable output must still settle (SR-6)
            raw_output_json = None
            logger.warning(
                "journal: script step '%s/%s': structured output could not be serialised "
                "and was not persisted",
                run_id,
                step_id,
            )
        try:
            existed = workflow_journal.settle_step(
                run_id=run_id,
                step_id=step_id,
                state=st.state.value,
                updated_at=now,
                result_json=serialise_envelope(
                    build_envelope(
                        last_message or "",
                        response_status if response_status is not None else st.state.value,
                        st.terminal_id,
                        waited_seconds=waited_seconds,
                    )
                ),
                output_json=_sanitise_output_json(raw_output_json),
                error=_sanitise_error(st.error),
                error_kind=st.error_kind,
                # The row names the terminal its envelope names: the settling
                # call's own, or ``None`` when that call failed before its terminal
                # existed. Never an earlier attempt's or another request's.
                terminal_id=st.terminal_id,
            )
            if not existed:
                # AN OBSERVATION, NEVER A CONCLUSION (BR-7/SR-8, unit 6 TD-2a). The
                # bool is ASYMMETRIC: ``settle_step``'s pre-upsert SELECT shares no
                # transaction with its upsert, so in a two-process race ``False`` can
                # be reported while the row did exist. A conclusion-shaped message
                # ("the terminal-ready callback never fired") would send a human
                # hunting a callback bug that did not happen, and misleading evidence
                # is worse than none. Two identifiers only.
                logger.warning(
                    "journal: script step '%s/%s': no prior row observed at settle",
                    run_id,
                    step_id,
                )
        except (
            Exception
        ) as e:  # noqa: BLE001 — journal write is best-effort; resumability degraded only (INV-4)
            logger.warning(
                "journal: script step '%s/%s' completion write failed "
                "(resumability degraded): %s",
                run_id,
                step_id,
                e,
            )

    return _settle


# ---------------------------------------------------------------------------
# _materialize_snapshot (BR-30) — engine-owned temp file, 0o600 under 0o700 root
# ---------------------------------------------------------------------------
def _materialize_snapshot(run_id: str, source: str, *, prefix: str = "resume") -> str:
    """Write the frozen ``spec_snapshot.source`` to an engine-owned temp file (BR-30).

    Resume re-drives the FROZEN snapshot, not the author's on-disk file (INV-7),
    so a resumed run executes the same source even if the author edits the file.
    The temp file lives under ``WORKFLOW_SCRIPT_SCRATCH_DIR`` (0o700, created if
    absent) with mode 0o600 so a co-tenant cannot read or swap the source between
    materialize and exec. The filename is derived from the engine-validated
    ``run_id`` (no author-controllable path segment — the scratch path is an
    engine-GENERATED category, distinct from the author-supplied-path validator
    Mandate). The caller deletes it in a ``finally`` after reap.
    """
    scratch = WORKFLOW_SCRIPT_SCRATCH_DIR
    scratch.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(scratch, 0o700)
    except OSError as exc:
        # Non-fatal: the dir exists; log if we could not tighten its mode.
        logger.warning("script scratch dir '%s' chmod 0o700 failed: %s", scratch, exc)
    path = scratch / f"{prefix}-{run_id}.py"
    # Open with O_CREAT|O_EXCL-free write but an explicit restrictive mode: create
    # owner-only, truncating any stale file from a prior aborted resume.
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        fh = os.fdopen(fd, "w", encoding="utf-8")
    except OSError:
        # os.fdopen failed to wrap the fd, so it never took ownership — close the
        # raw fd ourselves to avoid a descriptor leak, then re-raise.
        os.close(fd)
        _delete_temp_file(str(path))
        raise
    try:
        with fh:
            fh.write(source)
    except OSError:
        _delete_temp_file(str(path))
        raise
    # Re-assert 0o600 in case an inherited umask widened O_CREAT's mode.
    try:
        os.chmod(path, 0o600)
    except OSError as exc:
        logger.warning("resume snapshot '%s' chmod 0o600 failed: %s", path, exc)
    return str(path)


def _delete_temp_file(path: Optional[str]) -> None:
    """Best-effort delete of a materialized snapshot temp file (BR-30 lifecycle)."""
    if path is None:
        return
    try:
        os.unlink(path)
    except FileNotFoundError:
        return
    except (
        OSError
    ) as exc:  # noqa: BLE001 — cleanup is best-effort; a leaked temp file must not fail resume
        logger.warning("failed to delete resume snapshot temp file '%s': %s", path, exc)


# ---------------------------------------------------------------------------
# _finalize (INV-5) — construct the tier-neutral WorkflowRunResult
# ---------------------------------------------------------------------------
def _journal_run_state(
    record: ScriptRunRecord, state: RunState, error: Optional[str], kind: Optional[str]
) -> None:
    """Best-effort terminal-state write-through (INV-4/INV-5). Never raises.

    ``state`` is passed explicitly rather than read off ``record``: the journal is
    the authoritative source for ``GET /workflows/runs/{id}/result`` (FR-6.2), so
    this write MUST be able to land before the live record is settled, and taking
    the value as an argument is what removes that ordering temptation from the
    call site.
    """
    from cli_agent_orchestrator.services.terminal_run_write import write_terminal_run_state

    write_terminal_run_state(record.run_id, state.value, record.finished_at, logger, error, kind)


def _build_steps(record: ScriptRunRecord) -> List[StepResult]:
    """Aggregate the record's per-step states into the result's step list."""
    steps: List[StepResult] = []
    for step_id, st in record.step_states.items():
        steps.append(
            StepResult(
                id=step_id,
                state=st.state,
                attempts=st.attempts,
                output=st.output.output if st.output is not None else None,
                error=st.error,
                error_kind=st.error_kind,
            )
        )
    return steps


async def _finalize(
    record: ScriptRunRecord,
    *,
    state: RunState,
    kind: Optional[str],
    output: Optional[Any] = None,
    warnings: Optional[List[str]] = None,
    error: Optional[str] = None,
) -> WorkflowRunResult:
    """Settle the record to a terminal state and build the tier-neutral result (INV-5).

    Writes the terminal run state through U3's write-through (best-effort), sets
    ``finished_at``, leaves the record in the registry for a bounded status
    window, and constructs the SAME ``WorkflowRunResult`` shape a YAML run returns
    plus the additive ``kind``/``output``/``warnings`` fields (E2). A script
    failure/timeout/cancel NEVER raises — it returns a FAILED/CANCELLED result.

    THE JOURNAL WRITE LANDS BEFORE THE LIVE RECORD IS SETTLED, and the order is
    load-bearing (issue #1514). The result route reads the journal row, which is
    authoritative by contract (FR-6.2, A-5). Settling the record first let a CLI
    or MCP client read a terminal status and then fetch a still-running result.
    Status can read the terminal row as soon as it commits, while the live record
    is still settling. Both cancel paths refuse once ``finished_at`` is set.
    """
    record.finished_at = _now()
    await asyncio.to_thread(_journal_run_state, record, state, _sanitise_error(error), kind)
    record.state = state
    from cli_agent_orchestrator.services import frozen_run_memory

    frozen_run_memory.clear_admission(record.run_id)
    record.current_step_id = None
    # ``WorkflowRunResult`` has no top-level ``error`` field (per-step only), so a
    # run-level error (stderr tail on crash/timeout) is surfaced in ``warnings`` —
    # the FAILED state + ``kind`` already carry the failure semantics; the tail is
    # the diagnostic detail (US-B5 observability).
    # The tail goes through the same redaction as the journaled error: a script
    # that printed a credential (its run token, a key from its environment) must
    # not get it back in the response of the route that ran it. It is not bounded
    # here; the stderr ring already is.
    all_warnings = list(warnings or [])
    if error:
        all_warnings.append(redact_secrets(error)[0])
    return WorkflowRunResult(
        run_id=record.run_id,
        workflow_name=record.workflow_name,
        state=state,
        steps=_build_steps(record),
        started_at=record.started_at,
        finished_at=record.finished_at,
        kind=kind,
        output=output,
        warnings=all_warnings,
    )


def _begin_settling(record: ScriptRunRecord) -> None:
    """Refuse any later cancel, because the run has ended without one (issue #1659).

    A cancel, the wall-clock bound, the script's own exit and a failed spawn can each
    end a run, and the first to fire decides its state. The drive calls this as soon as
    one of the last three fires, before the teardown it awaits. ``finished_at`` is the
    marker that ``cancel_script_run`` and the cancel route already refuse. Nothing is
    awaited between the check and the stamp, so ``record.cancelled`` is final once this
    returns: it is set only if a cancel fired first, and the run then settles CANCELLED.
    """
    if not record.cancelled:
        record.finished_at = _now()


def script_run_is_settling(record: ScriptRunRecord) -> bool:
    """Whether the run has ended, so that a cancel comes too late (issue #1659).

    The exit code counts besides ``finished_at``, because the drive can notice an exit one
    ``_EXIT_POLL_INTERVAL`` late while a process the script started holds its pipes. After
    a cancel it says nothing: repeating a cancel stays a no-op that succeeds (BR-19).
    """
    if record.finished_at is not None:
        return True
    process = record.process
    return process is not None and process.returncode is not None and not record.cancelled


def _close_pipes(process: asyncio.subprocess.Process) -> bool:
    """Close the parent's end of both pipes once their readers are cancelled.

    Cancelling ``_pump`` stops the reads but leaves the pipe transports open. A
    process the script started that keeps writing then fills a buffer nobody
    drains, blocks on the write and never exits, and the two read fds stay open
    in the server for good. ``asyncio.subprocess.Process`` has no public close,
    so this goes through its transport. The script has already exited on every
    caller, and ``close()`` only kills a child whose exit has not been recorded
    (on both the stdlib loop and uvloop), so here it closes the pipes without
    signalling.

    Returns whether the pipes were closed. If the private ``_transport`` is
    missing, this logs a warning and returns False instead of raising.
    """
    transport = getattr(process, "_transport", None)
    if transport is None:
        logger.warning(
            "script process %r has no _transport, so its stdout/stderr pipes were left open",
            process,
        )
        return False
    transport.close()
    return True


# ---------------------------------------------------------------------------
# A drive that starts after its run was cancelled or resumed (issue #829)
# ---------------------------------------------------------------------------
_GENERATION_ENV_KEY = "CAO_WORKFLOW_GENERATION"


def _drive_is_stale(record: ScriptRunRecord) -> bool:
    """Whether ``record``'s drive must not start.

    True when the run was cancelled before the drive started, or when the
    registry now holds another record for the run: a cancelled script run is
    resumable, and the resume registers a new record at a new generation. A
    record that is not in the registry at all is not stale.
    """
    current = run_registry.get(record.run_id)
    return record.cancelled or (current is not None and current is not record)


async def _settle_unstarted_drive(record: ScriptRunRecord) -> WorkflowRunResult:
    """Return CANCELLED for a stale drive without spawning anything.

    If another record now owns the run (it was resumed), nothing is written:
    the journal row and the liveness mark belong to that drive. Otherwise the
    run was cancelled, and this settles the record with ``_finalize``, as
    ``run_script_workflow`` does for a cancel before its spawn and as a drive
    does when a cancel arrives while its script runs.
    """
    current = run_registry.get(record.run_id)
    if current is not None and current is not record:
        logger.info(
            "script run '%s': a queued drive found its run resumed and did not start",
            record.run_id,
        )
        return WorkflowRunResult(
            run_id=record.run_id,
            workflow_name=record.workflow_name,
            state=RunState.CANCELLED,
            steps=_build_steps(record),
            started_at=record.started_at,
            finished_at=record.finished_at or _now(),
            kind="cancelled",
            output=None,
            warnings=["this drive was cancelled before it started; the run was resumed since"],
        )
    logger.info(
        "script run '%s': cancelled before its drive started; no script spawned", record.run_id
    )
    return await _finalize(record, state=RunState.CANCELLED, kind="cancelled")


# ---------------------------------------------------------------------------
# Shared drive: spawn -> concurrent drain -> reap -> bounded drain -> exit interp -> finalize
# ---------------------------------------------------------------------------
async def _drive_process(
    record: ScriptRunRecord,
    script_path: str,
    env: Dict[str, str],
    *,
    working_directory: Optional[str] = None,
) -> WorkflowRunResult:
    """Drive one script process, with a run token for as long as the drive lasts.

    THE single execution path for both a fresh run (A1) and a resume (A2) — the
    only difference is the env (``CAO_WORKFLOW_RESUME``). Both execute an
    engine-owned source snapshot. Never ``shell=True`` (C-2).

    Issue #829: with API authentication on, the script's run-step calls need a
    bearer, and the constructed env deliberately carries none of the server's.
    So a run token is minted here, bound to this run and the generation being
    spawned, and passed to the child as ``CAO_WORKFLOW_RUN_TOKEN``. It is
    revoked as soon as the script's exit is observed, before the drive waits
    for the pipes or sweeps, so a process the script left behind cannot launch
    another step with it. When the script reaches its time limit, the token is
    revoked before the script is signalled, so a script that traps the signal
    has no usable token while it is reaped. The ``finally`` covers every other
    way out (a failed spawn, a cancelled task). Minting here, on the one path
    all three callers share, is what keeps the blocking run, the background run
    and the resume from differing. With authentication off no token exists and
    the env is passed through untouched.
    """
    # The check on the one spawn path, for every caller. A drive whose run was
    # cancelled, or cancelled and then resumed, before this point must neither
    # spawn nor mint: minting would leave a live token after the cancel and,
    # because a run has one live token, would take the resumed drive's token
    # away. Today's callers each rule this out before they get here: the
    # background route refuses a queued run in that state (#745), the blocking
    # run checks ``cancelled`` after its insert, and a resume registers its
    # record with nothing awaited before the fork. So this is a backstop: it
    # keeps the rule true if one of them gains an await before the spawn.
    if _drive_is_stale(record):
        return await _settle_unstarted_drive(record)

    # Bound to the generation the script is told it runs at, so the token and
    # the script's own identity cannot differ.
    generation = env.get(_GENERATION_ENV_KEY, record.generation)
    run_token = run_tokens.mint(record.run_id, generation) if is_auth_enabled() else None
    spawn_env = env if run_token is None else {**env, run_tokens.RUN_TOKEN_ENV_VAR: run_token}

    def revoke_run_token() -> None:
        if run_token is not None:
            run_tokens.revoke(run_token)

    try:
        return await _spawn_and_reap(
            record,
            script_path,
            spawn_env,
            working_directory=working_directory,
            on_exit=revoke_run_token,
        )
    finally:
        # The backstop for every path that never observed an exit (a failed
        # spawn, a cancelled task). Revoking twice is a no-op.
        revoke_run_token()


async def _spawn_and_reap(
    record: ScriptRunRecord,
    script_path: str,
    env: Dict[str, str],
    *,
    working_directory: Optional[str] = None,
    on_exit: Optional[Callable[[], None]] = None,
) -> WorkflowRunResult:
    """Spawn, drain both pipes concurrently, reap under the bound, interpret exit.

    ``on_exit`` is called once. For a script that exits, that is as soon as
    its exit is observed. For a script that reaches its time limit, that is
    before it is signalled: it can stay alive for the whole termination grace.
    In both cases the call comes before anything that can wait: the reap, the
    pipe drain, the orphan sweep, the journal write.
    """
    try:
        record.process = await asyncio.create_subprocess_exec(
            sys.executable,
            script_path,
            env=env,
            cwd=working_directory,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except (
        Exception
    ) as exc:  # noqa: BLE001 — spawn failure should not raise past the runner boundary
        # The OS/interpreter refused to spawn (e.g. the executable vanished, or a
        # bad exec argument) — this is a run failure, not an engine invariant
        # violation (module contract: only the lint gate and admission gates
        # raise). Sweep any already-recorded in-flight terminals and settle FAILED,
        # or CANCELLED if a cancel fired before the spawn failed.
        logger.warning("script run '%s' failed to spawn: %s", record.run_id, exc)
        _begin_settling(record)
        await _reconcile_orphans(record.run_id)
        if record.cancelled:
            return await _finalize(record, state=RunState.CANCELLED, kind="cancelled")
        return await _finalize(
            record,
            state=RunState.FAILED,
            kind="error",
            error=f"spawn failed: {exc}",
        )
    process = record.process

    stdout_ring = _RingBuffer(WORKFLOW_SCRIPT_LOG_CAP)
    stderr_ring = _RingBuffer(WORKFLOW_SCRIPT_LOG_CAP)
    # Drain BOTH pipes concurrently for the life of the process (M2 no-deadlock).
    drain = [
        asyncio.create_task(_pump(process.stdout, stdout_ring)),
        asyncio.create_task(_pump(process.stderr, stderr_ring)),
    ]

    try:
        await _await_exit_within_bound(process, WORKFLOW_SCRIPT_TIMEOUT)
    except TimeoutBound:
        # Timeout arm: refuse later cancels -> reap -> sweep -> bump+persist
        # generation (INV-6, the straggler fence a timeout-reaped run needs) ->
        # FAILED,kind=timeout.
        # Revoke the run token before the reap, as cancel_script_run does: a
        # script that traps SIGTERM stays alive for the whole grace, and must
        # not be able to launch a step after its bound (issue #829).
        if on_exit is not None:
            on_exit()
        _begin_settling(record)
        await _terminate(process, WORKFLOW_SCRIPT_TERM_GRACE)
        for task in drain:
            task.cancel()
        await asyncio.gather(*drain, return_exceptions=True)
        _close_pipes(process)
        await _reconcile_orphans(record.run_id)
        if record.cancelled:
            # The cancel fired before the bound. It bumps the generation itself.
            return await _finalize(record, state=RunState.CANCELLED, kind="cancelled")
        record.generation = _bump(record.generation)
        await _persist_generation_best_effort(record)
        stderr_tail = await asyncio.to_thread(stderr_ring.text)
        return await _finalize(
            record,
            state=RunState.FAILED,
            kind="timeout",
            error=(stderr_tail + "\n[wall-clock timeout]").strip(),
            warnings=[f"run exceeded the {WORKFLOW_SCRIPT_TIMEOUT}s wall-clock bound"],
        )

    if on_exit is not None:
        on_exit()
    _begin_settling(record)

    # Flush both tails. The script has exited, but a process it started in the
    # background can still hold its stdout/stderr open, so the drain gets the
    # same grace the reaper uses and then keeps whatever was read by then.
    drain_warnings: List[str] = []
    try:
        await asyncio.wait_for(
            asyncio.gather(*drain, return_exceptions=True), timeout=WORKFLOW_SCRIPT_TERM_GRACE
        )
    except asyncio.TimeoutError:
        closed = _close_pipes(process)
        drain_warnings.append(
            f"stdout/stderr were still open {WORKFLOW_SCRIPT_TERM_GRACE}s after the script "
            "exited, most likely held by a process it started; output read up to then was "
            "kept and the pipes " + ("were closed" if closed else "could not be closed")
        )

    if record.cancelled or record.state == RunState.CANCELLED:
        # A concurrent cancel_script_run already signalled, swept, and journaled
        # CANCELLED (A3) — the drive must not overwrite that with FAILED/COMPLETED
        # just because the process happened to exit after the cancel fired.
        await _reconcile_orphans(record.run_id)
        return await _finalize(record, state=RunState.CANCELLED, kind="cancelled")

    rc = process.returncode
    if rc in (0, _GATE_EXIT_CODE):
        # The gate is stored before the run settles ``awaiting_approval``, so there is
        # always something to approve. If that fails, the run fails and can be resumed.
        gate_error: Optional[str] = None
        try:
            at_gate = await asyncio.to_thread(_record_gate, record, rc, stdout_ring)
        except Exception as exc:  # noqa: BLE001 — a bad gate settles the run, never raises
            logger.warning(
                "script run '%s' could not record its gate: %s", record.run_id, type(exc).__name__
            )
            stderr_tail = await asyncio.to_thread(stderr_ring.text)
            at_gate, gate_error = (
                True,
                f"{stderr_tail}\n[gate error: {exc}]".strip(),
            )
        if at_gate:
            # Fence the processes the script left running (INV-6), so that none of them can
            # start a step while the run waits. Before the sweep, as in a cancel.
            record.generation = _bump(record.generation)
            await _persist_generation_best_effort(record)
            await _reconcile_orphans(record.run_id)
            return await _finalize(
                record,
                state=RunState.FAILED if gate_error else RunState.AWAITING_APPROVAL,
                kind="error" if gate_error else None,
                warnings=drain_warnings,
                error=gate_error,
            )
        output, warnings = await asyncio.to_thread(_read_output, stdout_ring)
        return await _finalize(
            record,
            state=RunState.COMPLETED,
            kind=None,
            output=output,
            warnings=warnings + drain_warnings,
        )
    # Nonzero / signal death -> sweep -> FAILED,kind=error (sentinel SKIPPED, BR-9a).
    await _reconcile_orphans(record.run_id)
    return await _finalize(
        record,
        state=RunState.FAILED,
        kind="error",
        warnings=drain_warnings,
        error=(await asyncio.to_thread(stderr_ring.text)).strip(),
    )


async def _drive_frozen(
    record: ScriptRunRecord,
    source: str,
    env: Dict[str, str],
    *,
    working_directory: Optional[str],
) -> WorkflowRunResult:
    """Execute the admitted source from a private copy, even after a queued start."""
    try:
        path = _materialize_snapshot(record.run_id, source, prefix="start")
    except OSError as exc:
        return await _finalize(
            record,
            state=RunState.FAILED,
            kind="error",
            error=f"could not stage the approved script source: {exc.strerror or 'unknown OS error'}",
        )
    try:
        return await _drive_process(record, path, env, working_directory=working_directory)
    finally:
        _delete_temp_file(path)


async def _persist_generation_best_effort(record: ScriptRunRecord) -> None:
    """Persist a bumped generation while settling a run (best-effort, INV-4/INV-6).

    Used by timeout, gate and admission-cancel finalization. A persist failure degrades
    the generation fence, so it is logged and swallowed rather than preventing
    the run from settling.
    """
    from cli_agent_orchestrator.services.workflow_service import update_run_generation

    try:
        await asyncio.to_thread(update_run_generation, record.run_id, record.generation)
    except Exception as e:  # noqa: BLE001 — generation persist is best-effort (INV-4)
        logger.warning(
            "journal: generation bump persist for run '%s' failed: %s",
            record.run_id,
            e,
        )


# ---------------------------------------------------------------------------
# A1 — run_script_workflow (S1 flow, M1 + M2 run-path gate)
# ---------------------------------------------------------------------------
async def run_script_workflow(
    spec: Any,
    inputs: Dict[str, Any],
    run_id: str,
    caller_id: Optional[str] = None,
    *,
    working_directory: Optional[str] = None,
) -> WorkflowRunResult:
    """Run a script workflow to completion, awaited inline (A1, S1, US-B1/B4/B5).

    ``caller_id`` is the terminal starting the run, if an agent did; it is kept on
    the ``ScriptRunRecord`` so every step the script dispatches is bounded by that
    terminal's delegation ceiling (see ``ScriptRunRecord.caller_id``).

    ``spec`` is the resolved ``ScriptSpec`` (U5/C4) — duck-typed here (U5 owns the
    concrete model): it exposes ``.source`` (script text), ``.path`` (display path
    for lint messages), ``.name``, and optionally ``.content_hash``.

    Steps: (0) lint gate — a ``fail`` raises ``ScriptLintError`` before any journal
    row or subprocess (BR-1); (1) journal the run row (tier=script, gen=1) +
    register the live record; (2) spawn with the constructed env (INV-2); (3) drain
    both pipes concurrently while awaiting exit under the wall-clock bound, then
    give the drain ``WORKFLOW_SCRIPT_TERM_GRACE`` after the exit and close pipes a
    background process still holds; (4) interpret the exit + sentinel scan.
    Lint, approval and duplicate-id admission refusals raise before spawning;
    a run failure/timeout returns a FAILED result instead.
    """
    # --- Step -1: validate the run_id key BEFORE any journal/registry/path use
    # (shared validator, mirrors base start_run at workflow_service.py:713). A
    # traversal run_id would flow into the resume snapshot path and exec — reject
    # at the earliest boundary. Raises ValueError (-> 400) at the U5 boundary. ---
    _validate_key_part(run_id, "run_id")

    # --- Step 0: lint gate (M2 on the run path, US-B4 AC-1, BR-1) ---
    result = lint_script(spec.source, spec.path)
    if result.status == "fail":
        raise ScriptLintError(result.findings)  # ZERO code ran, no journal row yet

    # --- Step 0b: approval gate (issue #583 Bolt 2, ``approval-gate``) ---
    # Built ONCE here and handed to the INSERT below unchanged, so the manifest that is CHECKED is
    # byte-identical to the one STORED — and ADR-583-4's one-write discipline is preserved.
    root = os.path.realpath(working_directory if working_directory is not None else os.getcwd())
    frozen = await asyncio.to_thread(
        manifest_freeze.freeze_manifest,
        source_hash=spec.content_hash,
        inputs=inputs,
        cwd=root,
    )
    # Placed here, and not lower, for two reasons that are both about leaving nothing behind:
    #   * BEFORE the registry write and the journal INSERT, so a refused start leaves no live record
    #     and no ``workflow_run`` row. Every first run of a new plan is refused by design, so
    #     recording them would durably record runs that never happened.
    #   * OUTSIDE the ``try`` around ``insert_run`` below, so an approval refusal
    #     cannot be handled as a journal fault (best-effort when enforcement is off).
    # No-ops entirely when enforcement is disabled through the explicit opt-out.
    # Bind the launch state at admission, before the gate can yield to an edit. The guard is built from
    # the SAME profile-set read the plan_id was computed from, so a profile edited between the freeze
    # and this line cannot be recorded as the approved state (PR #1000, P3-3).
    # Defer a capture refusal until after the gate to preserve its 403/503 precedence.
    capture_error = None
    try:
        # Called inside the lambda, not passed to to_thread as a value, so the call-site lint
        # (test_callsite_lint_rules rule 4) can see the keyword.
        guard = await asyncio.to_thread(
            lambda: launch_guard.capture(
                profile_set=frozen.profile_set,
                root_identity=frozen.root_identity,
            )
        )
    except approval_gate.PlanIdentityUnavailableError as exc:
        capture_error = exc
    from cli_agent_orchestrator.services import frozen_run_memory

    admitted_memory = await asyncio.to_thread(frozen_run_memory.resolve_at_admission, root)
    memory_digest = frozen_run_memory.digest(admitted_memory)
    manifest_json = frozen.manifest_json
    await approval_gate.ensure_plan_approved_recorded(
        tier="script",
        manifest_json=manifest_json,
        unavailable_reason=frozen.unavailable_reason or "internal",
        workflow_name=spec.name,
    )
    if capture_error is not None:
        raise capture_error

    # --- Step 1: publish the live record + journal the durable run row ---
    record = ScriptRunRecord(
        run_id=run_id,
        workflow_name=spec.name,
        state=RunState.RUNNING,
        cancelled=False,
        current_step_id=None,
        step_states={},
        process=None,
        generation="1",
        started_at=_now(),
        finished_at=None,
        tier="script",
        working_directory=root,
        caller_id=caller_id,
    )
    # M3 (traceability): a registered record lives for the process lifetime — it is
    # NOT evicted on finalize, mirroring the base YAML registry, so a bounded
    # post-run status window keeps serving. Registry eviction/TTL is deferred to
    # U5/base scope (no per-tier eviction here).
    # Check and publish without yielding: cancellation must find this record
    # even while the durable INSERT is pending, and a live winner must survive.
    if run_id in run_registry or run_id in _active_drives:
        raise KeyError(f"run_id '{run_id}' already exists")
    run_registry[run_id] = record

    # The durable spec_snapshot carries the frozen source (resume reads it back).
    spec_snapshot = build_script_snapshot(
        spec,
        working_directory=root,
        launch_guard=guard,
    )
    inserted = False
    try:
        await asyncio.to_thread(
            workflow_journal.insert_run,
            run_id,
            spec.name,
            spec_snapshot,
            json.dumps(inputs),
            RunState.RUNNING.value,
            record.started_at,
            "script",
            "1",
            # issue #583 Bolt 2, ``manifest-freeze``: the frozen manifest rides the SAME INSERT as
            # the run row. ADR-583-4's lesson — Bolt 1's critical hazard was two writes for one
            # logical settle, and a crash between them left a state nothing could detect. Here that
            # window would produce a NULL manifest indistinguishable from a YAML run and from a
            # failed freeze. ``build_manifest_json`` is TOTAL and returns None on any failure, which
            # writes NULL and fails CLOSED at the approval gate.
            # ``approval-gate`` (Bolt 2 unit 7) built this value at Step 0b and has already gated on
            # it; reusing it rather than rebuilding is what makes checked-equals-stored true.
            manifest_json,
            **({"caller_id": caller_id} if caller_id else {}),
            memory_digest=memory_digest,
        )
        inserted = True
    except sqlite3.IntegrityError:
        # Remove only our publication; a replacement belongs to the winner.
        # Never finalize or write through the winning run's journal row.
        if run_registry.get(run_id) is record:
            del run_registry[run_id]
        raise KeyError(f"run_id '{run_id}' already exists") from None
    except Exception as e:  # noqa: BLE001 — a failed admission must settle before spawn
        if guard.get("approval_required", True) or approval_gate.is_workflow_approval_required():
            # An enforced run needs the durable guard and frozen-memory state.
            # Never expose the journal exception (which can include local paths).
            logger.warning(
                "journal: script insert_run failed; refusing script spawn (%s)", type(e).__name__
            )
            _begin_settling(record)
            if record.cancelled:
                return await _finalize(record, state=RunState.CANCELLED, kind="cancelled")
            return await _finalize(
                record,
                state=RunState.FAILED,
                kind="error",
                error="Could not durably record this script run; no script was started. "
                "Repair the run journal and start a new run.",
            )
        logger.warning(
            "journal: script insert_run for '%s' failed (run continues): %s",
            run_id,
            type(e).__name__,
        )

    if inserted:
        frozen_run_memory.hold_admission(run_id, admitted_memory)

    if record.cancelled:
        # A cancel before the INSERT could not persist its generation yet. Honour
        # it before spawning and fence callers against the now-durable row.
        await _persist_generation_best_effort(record)
        return await _finalize(record, state=RunState.CANCELLED, kind="cancelled")

    # --- Step 2: spawn (constructed env) + Step 3/4: drive, reap, interpret ---
    # Mark the drive live for the whole spawn->reap window so Gate-2 of a
    # concurrent resume sees this run as executing (b4c1 liveness truth, mirrors
    # base start_run at workflow_service.py:755). The ``finally`` clears it on
    # EVERY exit path (complete, fail, timeout) so a settled run stays resumable.
    # Deliver the RESOLVED inputs (already validated + capped at the route, and
    # journaled above as json.dumps(inputs)) to the child via CAO_WORKFLOW_INPUTS.
    env = build_env(run_id, "1", inputs, resume=False)
    _active_drives.add(run_id)
    try:
        return await _drive_frozen(record, spec.source, env, working_directory=root)
    finally:
        _active_drives.discard(run_id)


async def run_script_workflow_prepared(
    record: ScriptRunRecord,
    *,
    source: str,
    env: Dict[str, str],
    working_directory: Optional[str] = None,
) -> WorkflowRunResult:
    """Drive an already-linted, already-journaled, already-registered script run (U2, ADR-3).

    The DEDICATED prepared entry the async submission path's background task
    (``_run_in_background``) invokes for the script tier. It is the EXACT tail of
    :func:`run_script_workflow` (the ``_active_drives.add`` -> ``_drive_frozen``
    -> ``finally discard`` block) with the pre-drive key-validate, lint gate,
    record build, registration, and durable insert REMOVED — the async handler
    (C1) has already done all of those BEFORE acking with 202.

    Re-entering the blocking :func:`run_script_workflow` here would re-run the lint
    gate and re-``insert_run`` (a plain INSERT -> ``IntegrityError`` on the
    already-journaled id) and would ack a lint-failing script only AFTER a 202 +
    RUNNING row already existed (ADR-3). This drive-only entry re-runs none of that;
    ``_drive_process`` is reused UNCHANGED so the async drive spawns, drains, reaps,
    and settles the terminal state / journal write-throughs identically to a
    blocking run. The ``finally`` clears the ``_active_drives`` liveness mark on
    EVERY exit path so a settled run stays resumable.
    """
    # A backstop, not the owner of this rule. ``_run_in_background`` refuses a
    # queued run that was cancelled or superseded while it waited for a drive
    # slot (#745) and calls this entry with nothing awaited in between, so on
    # that path this never fires. It is here for any other caller, and because
    # it has to come before the liveness mark is touched: a resumed drive holds
    # that mark under the same run id, and the ``finally`` below would clear it.
    # Unlike the route, which returns without a result, this settles the record
    # the way ``run_script_workflow`` does for a cancel before its spawn.
    if _drive_is_stale(record):
        return await _settle_unstarted_drive(record)
    _active_drives.add(record.run_id)
    try:
        return await _drive_frozen(record, source, env, working_directory=working_directory)
    finally:
        _active_drives.discard(record.run_id)


# ---------------------------------------------------------------------------
# A2 — resume_script_run (S2 flow, M3, US-C1/C2)
# ---------------------------------------------------------------------------
async def resume_script_run(
    run_id: str,
    decisions: Optional[Mapping[str, str]] = None,
    caller_id: Optional[str] = None,
) -> WorkflowRunResult:
    """Resume a crashed/failed/cancelled/gated script run from its journal (A2, S2).

    Admission is DELEGATED entirely to U3 (Q8=A, BR-27): U4 open-codes no inline
    liveness/terminal-state/corrupt check. The two-gate admission
    (code-generation-plan CONTRADICTION #1 — reconciled against the REAL code):

    1. ``get_run(run_id)`` is None -> ``KeyError`` -> 404 (run absent).
    2. ``run_id in _active_drives`` -> ``ResumeNotAllowedError`` -> 409 (the live
       registry is the b4c1 liveness truth; ``_is_resumable_for_tier`` documents
       that it does NOT do the liveness check — that is the caller's job).
    3. ``not _is_resumable_for_tier(row)`` -> ``ResumeNotAllowedError`` -> 409
       (terminal-state / tier decision — the single delegated predicate).
    4. A corrupt ``spec_snapshot`` -> ``ResumeCorruptError`` -> 422.

    Execution (only after admission): bump + persist generation BEFORE spawn
    (INV-6); materialize the frozen snapshot to an engine-owned temp file (BR-30);
    re-spawn with ``CAO_WORKFLOW_RESUME=1``; drive as A1; delete the temp file in
    a ``finally`` after reap. Generation fencing is active; U3's replay lookup
    remains a reserved journal primitive and is not wired into this drive.

    ``decisions`` (issue #583, ``recovery-decision-intake``) carries the human's
    per-step answers to a halt — ``step_id`` -> ``rerun``|``skip`` — and is applied
    inside this function on purpose, between admission and the spawn:

    * **BEFORE the spawn** (BR-7), because the replay gate reads journal rows, so a
      decision applied after the spawn would be invisible to the step it was meant
      to resolve.
    * **AFTER admission, and after this resume has claimed the drive** (SC-3, and the
      SR-2 threat class it belongs to). A decision is durable consent to re-execute a
      side-effecting step, so it must never be written by a resume that then reports
      failure. Applied at the ROUTE instead, a second concurrent resume of the same
      run would write its consent, hit gate 2 here and return 409 — leaving that
      consent live under the FIRST resume's drive. Applying it after
      ``_active_drives.add`` closes that window, because gate 2 has already run and
      the claim is held.

    ``None``/empty is the ordinary resume and performs only the re-decision gate's
    journal read; it writes no decision and emits no decision log line. A caller that
    supplies decisions gets a ``ValueError`` for an unknown ``step_id`` or value
    (BR-6), which the resume route's existing bare-``ValueError`` arm maps to 400.
    """
    from cli_agent_orchestrator.services.workflow_service import update_run_generation

    # --- Gate 0: validate the run_id key BEFORE any journal/registry/path use
    # (shared validator, mirrors base resume_from_last_completed at
    # workflow_service.py:1057). A traversal run_id (e.g. "../../../tmp/evil")
    # would otherwise flow into scratch/resume-{run_id}.py and get exec'd —
    # arbitrary file write + code exec. Raises ValueError (-> 400). ---
    _validate_key_part(run_id, "run_id")

    # --- Gate 1: run absent -> 404 ---
    row = await asyncio.to_thread(workflow_journal.get_run, run_id)
    if row is None:
        raise KeyError(f"unknown run_id '{run_id}'")

    # --- Gate 2: liveness (b4c1) -> 409. The shared _active_drives set is the
    # single liveness truth; _is_resumable_for_tier deliberately does NOT check it.
    if run_id in _active_drives:
        raise ResumeNotAllowedError(
            f"run '{run_id}' is currently executing; cannot resume a live run"
        )

    admitted_record = run_registry.get(run_id)
    admitted_generation = getattr(admitted_record, "generation", None)
    admitted_cancelled = getattr(admitted_record, "cancelled", False)

    # Mark the drive live IMMEDIATELY after Gate 2 passes — before the generation
    # bump or any other await — so a second concurrent resume for the SAME run_id
    # hits Gate 2 even while this resume is still pre-spawn (TOCTOU: without this,
    # two resumes could both pass Gate 2 and double-drive). The ``finally`` spans
    # the ENTIRE remainder of the function so the discard (and temp-file delete)
    # still fire on every exit path — including a Gate-3/Gate-4 rejection or an
    # ``update_run_generation`` raise — not just the happy spawn path.
    _active_drives.add(run_id)
    snapshot_path: Optional[str] = None
    record: Optional[ScriptRunRecord] = None
    result: Optional[WorkflowRunResult] = None
    # ``step_id`` -> the state the row held before this resume's decision was applied (PR #628
    # review, F6). Declared BEFORE the ``try`` so the ``finally`` can always read it, empty for
    # the ordinary no-decision resume, which therefore takes no extra read and no extra write.
    granted: Dict[str, str] = {}
    try:
        # --- Gate 3: terminal-state / tier resumability (delegated to U3) -> 409 ---
        if not _is_resumable_for_tier(row):
            raise ResumeNotAllowedError(f"run '{run_id}' is {row.state}; not resumable")

        # --- Gate 4: corrupt snapshot -> 422 (script-tier rebuild, NOT the YAML rebuild) ---
        try:
            snapshot = json.loads(row.spec_snapshot)
            source = snapshot["source"]
            if not isinstance(source, str):
                raise ValueError("spec_snapshot.source is not a string")
            working_directory = snapshot.get("working_directory")
            if working_directory is not None and not isinstance(working_directory, str):
                raise ValueError("spec_snapshot.working_directory is not a string")
        except (ValueError, TypeError, KeyError) as e:
            raise ResumeCorruptError(f"run '{run_id}' snapshot is corrupt: {e}") from e

        # --- Gate 5: recovery consent is scoped to one resume -> 409 ---
        # Read BEFORE apply_decisions: that write turns a fresh decision and a stale,
        # crash-surviving authorisation into the same durable state. The subtraction is
        # per-step so a fresh decision for one step cannot launder consent left on another.
        authorised_states = set(workflow_journal.DECISION_STATES.values())
        for journal_step in await asyncio.to_thread(workflow_journal.get_steps, run_id):
            if journal_step.state in authorised_states and (
                decisions is None or journal_step.step_id not in decisions
            ):
                raise ResumeNotAllowedError(
                    f"run '{run_id}' step '{journal_step.step_id}' has unconsumed recovery consent; "
                    "supply a fresh decision for this step to resume"
                )

        # --- Gate 6: plan approval -> 403 (issue #583 Bolt 2, ``approval-gate``) ---
        # LAST of the admission gates, and that position is the requirement rather than a preference.
        #
        # It was authored as gate 5 against Bolt 2's base and RENUMBERED to 6 when Bolt 2 rebased onto
        # a merged Bolt 1: PR #628's review added the recovery-consent gate above, at the same place,
        # after Bolt 2 had branched. Both gates survive and the ORDERING PRINCIPLE is what decided
        # which goes first — consent is a fact about the RUN, like gates 1-4, while approval is a fact
        # about the PLAN, so approval stays last among admission checks.
        #
        # It must come:
        #   * AFTER gates 1-5, so "unknown run", "already live", "not resumable", "corrupt snapshot"
        #     and "unconsumed consent" keep their own answers — a caller must be able to tell those
        #     from "needs approval", and the concurrent-resume question is settled by the drive claim
        #     above before this gate is ever asked.
        #   * BEFORE ``apply_decisions`` below and BEFORE the generation bump further down. The bump
        #     fences out any still-live process for this run, so bumping and then refusing would kill
        #     a possibly-healthy run on behalf of a resume that was itself rejected — two losses from
        #     one refusal. ``apply_decisions`` writes, and a refused resume must leave nothing behind
        #     OF THE RUN: the run row and its generation stay exactly as they were.
        #   * ONE DELIBERATE EXCEPTION (issue #1669). A refusal for a plan that has no approval is
        #     remembered in ``workflow_plan_request`` (a row per plan, not per run) so ``GET
        #     /needs-you`` can list the plan until someone approves it. That row is written by
        #     ``ensure_plan_approved_recorded`` and touches neither the run row nor the generation.
        # ``plan_id`` comes from the manifest ALREADY on the row and is never recomputed: recomputing
        # would re-read the script from disk, so an edit between start and resume would refuse a run
        # whose approval is perfectly valid for what it actually froze.
        await approval_gate.ensure_plan_approved_recorded(
            tier=row.tier,
            manifest_json=row.manifest_json,
            unavailable_reason="no_recorded_identity",
            workflow_name=row.workflow_name,
        )

        # --- Gate 7: the working-directory root is still the one that was approved -> 409
        # (issue #827 criterion 2, "a running OR RESUMED script run"; ask 3 on PR #1051) ---
        # Gate 6 above answers "is this PLAN approved" from the plan_id already on the row, and is
        # deliberately not recomputed. That is exactly why it cannot answer this: the root's identity
        # is in the plan_id the resume REUSES, so a replaced root passes gate 6 unchanged. The per-run
        # launch-guard record is the only thing that can see it, and until now the first thing to read
        # that record was the next NEW agent launch -- so the script code before that step, and a
        # resume whose remaining steps are all replays, ran in the replacement directory with nothing
        # refusing them.
        #
        # Position: immediately after gate 6, for gate 6's own two reasons. BEFORE ``apply_decisions``,
        # which WRITES, so a refused resume leaves nothing behind. BEFORE the generation bump, which
        # fences out any still-live process for this run -- bumping and then refusing would kill a
        # possibly-healthy run on behalf of a resume that was itself rejected.
        launch_guard.ensure_root_unchanged(snapshot)

        # Without an approval the list is empty and the script stops at its gate again.
        approved_gates = await asyncio.to_thread(gate_store.approved_gates, run_id)

        # --- The human's recovery decisions (issue #583, FR-7). NOT a gate: admission
        # is over, this resume holds the drive claim, and nothing has been spawned yet.
        # That position is the requirement — see the docstring. A ValueError here
        # aborts the resume having written nothing (the whole map is validated first),
        # and the ``finally`` below still releases the claim.
        #
        # THE PRIOR STATES ARE CAPTURED HERE AND REVOKED IN THE ``finally`` (PR #628 review,
        # Copilot F6): consent is good for THIS drive and no other, so anything this drive did
        # not consume is taken back when the drive ends — however it ends.
        if decisions:
            granted = await asyncio.to_thread(workflow_journal.apply_decisions, run_id, decisions)

        # Unit A (FR-A6, ADR-3, REL-A1): re-deliver the RESOLVED inputs journaled
        # at the original run VERBATIM — read row.inputs_json and hand it to
        # _build_env unchanged. NO re-validation against the (possibly edited)
        # INPUTS declaration; the frozen-contract-per-run is what makes resume a
        # deterministic replay (BR-A7). A corrupt/non-object inputs_json degrades
        # to {} rather than aborting the resume (resume delivers what it can).
        journaled_inputs: Dict[str, Any] = {}
        try:
            parsed_inputs = json.loads(row.inputs_json)
            if isinstance(parsed_inputs, dict):
                journaled_inputs = parsed_inputs
        except (ValueError, TypeError) as e:
            logger.warning(
                "resume: run '%s' inputs_json unparseable; delivering empty inputs: %s",
                run_id,
                e,
            )

        # Script-tier record reconstruction (CONTRADICTION #3): minimal, from RunRow.
        # Does NOT reuse the YAML _rebuild_record_from_journal (which YAML-validates
        # spec_snapshot and would degrade a ScriptSpec snapshot to corrupt).
        record = ScriptRunRecord(
            run_id=row.run_id,
            workflow_name=row.workflow_name,
            state=RunState.RUNNING,
            cancelled=False,
            current_step_id=None,
            step_states={},
            process=None,
            generation=row.generation,
            started_at=row.started_at,
            finished_at=None,
            tier="script",
            working_directory=working_directory,
            journal_reopened=False,
            # The ORIGINAL starter (journaled) keeps bounding the re-run steps; a
            # resume by a different actor must not widen them. Only a run started
            # with no caller takes the resumer's bound.
            caller_id=bound_caller(row.caller_id, caller_id),
        )

        def check_admission() -> None:
            current_record = run_registry.get(run_id)
            current_row = workflow_journal.get_run(run_id)
            if (
                current_record is not admitted_record
                or run_id in _cancels_in_progress
                or (
                    admitted_record is not None
                    and (
                        getattr(admitted_record, "generation", None) != admitted_generation
                        or (getattr(admitted_record, "cancelled", False) and not admitted_cancelled)
                    )
                )
                or current_row is None
                or (
                    current_row.state == RunState.CANCELLED.value and row.state != current_row.state
                )
                or current_row.generation not in (row.generation, _bump(row.generation))
            ):
                raise ResumeNotAllowedError(
                    f"run '{run_id}' was cancelled or superseded during resume"
                )

        # --- Execution: bump + PERSIST generation BEFORE spawn (INV-6, load-bearing) ---
        check_admission()
        record.generation = _bump(row.generation)
        # NOT best-effort: an unpersisted bump would let an orphan's old-generation
        # calls through (U3's update_run_generation raises on failure by design).
        await asyncio.to_thread(update_run_generation, run_id, record.generation)
        try:
            check_admission()
        except ResumeNotAllowedError:
            if admitted_record is None and row.state != RunState.CANCELLED.value:
                try:
                    workflow_journal.restore_generation_if_cancelled(
                        run_id, row.generation, record.generation
                    )
                except Exception as e:  # noqa: BLE001 — do not replace the refusal
                    logger.warning("resume: generation restore for '%s' failed: %s", run_id, e)
            raise
        run_registry[run_id] = record

        # Re-open the durable row to RUNNING (best-effort) so a status read reflects it.
        # No await from the final admission check through registration until the child is forked.
        try:
            workflow_journal.update_run_state(run_id, RunState.RUNNING.value, None)
            record.journal_reopened = True
        except (
            Exception
        ) as e:  # noqa: BLE001 — journal reopen write is best-effort; live floor serves (INV-4)
            logger.warning("journal: resume reopen state write for '%s' failed: %s", run_id, e)

        env = _build_env(
            run_id,
            record.generation,
            journaled_inputs,
            resume=True,
            approved_gates=approved_gates,
        )
        snapshot_path = _materialize_snapshot(run_id, source)
        if working_directory is None:
            result = await _drive_process(record, snapshot_path, env)
        else:
            result = await _drive_process(
                record,
                snapshot_path,
                env,
                working_directory=working_directory,
            )
    finally:
        _active_drives.discard(run_id)
        _delete_temp_file(snapshot_path)  # ALWAYS deleted after reap (BR-30)
        # BR-9's second half (PR #628 review, F6). ONE decision authorises exactly ONE
        # attempt, and this drive was that attempt — so any consent it did not consume is
        # revoked now, and the next resume asks again. In the ``finally`` because EVERY exit
        # path ends the attempt: a raising generation bump or snapshot materialisation (which
        # left consent live for a resume that reported failure), a drive that never reached the
        # decided step, and a clean completion — where a ``skip`` would otherwise stand
        # forever, since a replay writes no row by design and nothing else consumes it.
        #
        # BEST-EFFORT, and it must be: a raise here would replace the drive's real outcome
        # (including its exception) with a bookkeeping error. Failing to revoke leaves consent
        # live for one more resume, which is a strictly smaller fault than losing the run's
        # result — and the revoke is a compare-and-set, so retrying it later is safe.
        #
        # CALLED DIRECTLY, NOT THROUGH ``asyncio.to_thread`` — and the reason is stated
        # as the DEFENSIVE choice it is, not as a bug
        # fix, because the difference was measured and is not observable today. An ``await``
        # inside a ``finally`` completes only if cancellation is not re-delivered at that
        # suspension point; that depends on the interpreter version and on whether the task is
        # cancelled again, and ``CancelledError`` is a ``BaseException``, so the guard below
        # would not catch it. BOTH FORMS PASS
        # ``test_a_cancelled_resume_still_revokes`` AND a real ``task.cancel()`` probe on
        # CPython 3.12 (verified — do not "restore" the threaded form on the belief that this
        # comment describes a reproduced failure). The direct call is preferred only because it
        # removes the question: it is one short transaction over at most a handful of single-row
        # UPDATEs, so it costs microseconds on the loop and cannot be interrupted at all, and
        # a cancelled resume is the exit path on which silently keeping consent would be least
        # acceptable — it consumed nothing.
        if granted:
            try:
                revoked = workflow_journal.revoke_unconsumed_decisions(run_id, granted)
            except (
                Exception
            ) as e:  # noqa: BLE001 — never mask the drive's outcome; consent lives one resume longer
                logger.warning(
                    "resume: run '%s' failed to revoke unconsumed recovery consent "
                    "(it remains live for the next resume): %s",
                    run_id,
                    e,
                )
            else:
                # A skip replays from its temporary ``replay_authorized`` row, so the
                # recorder correctly hydrates that state before this finally revokes it.
                # The database return is the atomic answer to which grants survived; mirror
                # only those rows back into the still-live record and already-built result.
                # A cancellation has no result to mutate, but the retained record is still
                # served by the bounded status window and MUST be normalized all the same.
                try:
                    for step_id in revoked:
                        try:
                            prior_state = StepState(granted[step_id])
                        except ValueError:
                            # Unlike ``record_step_replay``, this settled replay already has a
                            # typed state. Publishing RUNNING would invent an in-flight state
                            # and alter ``_reconcile_orphans``' terminal-state condition, so
                            # retain it while reporting the failed mirror honestly.
                            logger.warning(
                                "resume: run '%s' step '%s': recovery consent was revoked but "
                                "the unrecognised prior state could not be mirrored",
                                run_id,
                                step_id,
                            )
                            continue
                        if record is not None and step_id in record.step_states:
                            record.step_states[step_id].state = prior_state
                        if result is not None:
                            for step in result.steps:
                                if step.id == step_id:
                                    step.state = prior_state
                except (
                    Exception
                ) as e:  # noqa: BLE001 — never mask the drive's outcome with cache bookkeeping
                    logger.warning(
                        "resume: run '%s': recovery consent was revoked but the live state "
                        "could not be normalized: %s",
                        run_id,
                        e,
                    )
    if result is None:
        # Reached only after a drive returned without a typed result: exceptions, including
        # cancellation, propagate through the ``finally`` instead. Raised rather than relying
        # on an assert, which Python optimisation may remove.
        raise RuntimeError(f"resume: run '{run_id}' drive returned no WorkflowRunResult")
    return result


# ---------------------------------------------------------------------------
# A3 — cancel_script_run (S3 flow, signal-first, Q5=A, US-C2)
# ---------------------------------------------------------------------------
async def cancel_script_run(record: ScriptRunRecord) -> None:
    """Cancel a running script run: signal -> sweep -> journal CANCELLED (A3).

    NEVER raises into the caller. Idempotent (BR-19): a second cancel on an
    already-cancelling record is a logged no-op. Order is load-bearing (BR-16,
    Q5=A): (1) bump + persist generation (BR-17, DR-11) so a reparented/unkillable
    subprocess's late run-step calls are fenced across the whole cancel->resume
    window; (2) SIGNAL FIRST via ``_terminate`` so the subprocess emits no new
    run-step calls; (3) THEN sweep in-flight terminals; (4) THEN journal CANCELLED
    (retained, resumable for scripts — BR-18/DR-8). Bounded by the same
    ``WORKFLOW_SCRIPT_TERM_GRACE`` the reaper uses (NFR-REL-1).
    """
    from cli_agent_orchestrator.services.workflow_service import update_run_generation

    # The API route rejects this as 409. Keep the service safe for direct callers:
    # cancellation must never rewrite a retained COMPLETED/FAILED record.
    # ``finished_at`` is set as soon as the run ends (``_begin_settling``), before the
    # teardown and the journal write are awaited, so a run whose settlement has begun is
    # terminal for cancel even while ``state`` still reads RUNNING (issues #1514 P1-1 and
    # #1659). Without this the cancel overwrote the terminal
    # row that was being written, and a cancelled script run is resumable (BR-18), so a
    # resume ran the script a second time.
    if script_run_is_settling(record) or record.state in (
        RunState.COMPLETED,
        RunState.FAILED,
        RunState.CANCELLED,
    ):
        logger.info(
            "cancel: run '%s' already terminal or settling (%s) — no-op",
            record.run_id,
            record.state.value,
        )
        return

    # --- Idempotency: a second cancel is a no-op (BR-19) ---
    if record.cancelled:
        logger.info("cancel: run '%s' already cancelling — no-op", record.run_id)
        return
    record.cancelled = True

    # Revoke the run token before anything can fail or wait (issue #829). The
    # generation bump below fences the script's late calls only once it is
    # persisted, and the reap can take the whole grace; the token is in memory,
    # so from here on the script and anything it started gets a 401.
    run_tokens.revoke_run(record.run_id)

    _cancels_in_progress.add(record.run_id)
    try:
        # 1. Bump generation on cancel too (DR-11) — fence a reparented straggler.
        record.generation = _bump(record.generation)
        try:
            await asyncio.to_thread(update_run_generation, record.run_id, record.generation)
        except (
            Exception
        ) as e:  # noqa: BLE001 — cancel must never raise into the caller (INV-4); fence degraded only
            logger.warning(
                "cancel: generation bump persist for run '%s' failed (fence degraded): %s",
                record.run_id,
                e,
            )

        # 2. SIGNAL FIRST: escalate the subprocess so it emits no new run-step calls.
        if record.process is not None:
            try:
                await _terminate(record.process, WORKFLOW_SCRIPT_TERM_GRACE)
            except Exception as e:  # noqa: BLE001 — cancel must never raise into the caller (INV-4)
                logger.warning("cancel: _terminate for run '%s' failed: %s", record.run_id, e)

        # 3. THEN sweep in-flight terminals (best-effort, self-guarding).
        await _reconcile_orphans(record.run_id)

        # 4. THEN journal CANCELLED (retained -> resumable for scripts, BR-18), and only
        #    then settle the LIVE record. Same order as ``_finalize``, for the same
        #    reason (issue #1514): inspection can read the terminal row as soon as
        #    the result can answer it.
        record.finished_at = _now()
        from cli_agent_orchestrator.services.terminal_run_write import write_terminal_run_state

        await asyncio.to_thread(
            write_terminal_run_state,
            record.run_id,
            RunState.CANCELLED.value,
            record.finished_at,
            logger,
        )
        record.state = RunState.CANCELLED
    finally:
        _cancels_in_progress.discard(record.run_id)
