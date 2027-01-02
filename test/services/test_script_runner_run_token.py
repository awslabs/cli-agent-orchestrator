"""The script runner issues and withdraws the run token (issue #829).

With API authentication on, ``_drive_process`` mints a run token for the script
it spawns, hands it over in the spawn environment and revokes it when the
script exits or reaches its time limit. These tests drive the real runner with
a fake child process and read the real token store.

``run_script_workflow`` (the blocking run), ``run_script_workflow_prepared``
(the background run) and ``resume_script_run`` all reach the child through
``_drive_process``, and each is driven here, so none of the three can lose the
token on its own.
"""

from __future__ import annotations

import asyncio
import json
import secrets
from test.services.test_script_runner import _patched_journal  # noqa: F401 - autouse fixture
from test.services.test_script_runner import (
    _FakeProcess,
    _FakeScriptSpec,
    _make_record,
    _noop_sweep,
    _seed_script_run,
)
from typing import Any, Dict, Iterator, Optional

import pytest

from cli_agent_orchestrator.models.workflow_runtime import RunState
from cli_agent_orchestrator.security import auth, run_tokens
from cli_agent_orchestrator.security.run_tokens import RUN_TOKEN_ENV_VAR, RunTokenGrant
from cli_agent_orchestrator.services import script_runner, workflow_journal, workflow_service
from cli_agent_orchestrator.services.script_runner import (
    build_env,
    cancel_script_run,
    resume_script_run,
    run_script_workflow,
    run_script_workflow_prepared,
)

BASE_ENV_KEYS = {
    "CAO_WORKFLOW_RUN_ID",
    "CAO_WORKFLOW_GENERATION",
    "CAO_API_BASE_URL",
    "CAO_WORKFLOW_INPUTS",
    "PATH",
    "HOME",
}


@pytest.fixture(autouse=True)
def _no_live_tokens(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Start and end with an empty token store and no auth variables."""
    for var in ("AUTH0_DOMAIN", "CAO_AUTH_JWKS_URI", "CAO_AUTH_LOCAL_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(script_runner, "_reconcile_orphans", _noop_sweep)
    _revoke_all()
    yield
    _revoke_all()


def _revoke_all() -> None:
    for run_id in list(run_tokens._digest_by_run):
        run_tokens.revoke_run(run_id)
    assert run_tokens._grant_by_digest == {}


@pytest.fixture
def operator_token(monkeypatch: pytest.MonkeyPatch) -> str:
    """Switch API authentication on (local-token mode)."""
    token = secrets.token_hex(16)
    monkeypatch.setenv("CAO_AUTH_LOCAL_TOKEN", token)
    assert auth.is_auth_enabled()
    return token


class _WatchingProcess(_FakeProcess):
    """A child that looks its own token up in the store while it is running."""

    def __init__(self, captured: Dict[str, Any], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._captured = captured
        self.grant_while_running: Optional[RunTokenGrant] = None

    async def wait(self) -> int:
        token = self._captured["env"].get(RUN_TOKEN_ENV_VAR)
        if token is not None and self.grant_while_running is None:
            self.grant_while_running = run_tokens.resolve(token)
        return await super().wait()


def _spawn_watching(monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> Any:
    captured: Dict[str, Any] = {}
    proc = _WatchingProcess(captured, **kwargs)

    async def _fake_exec(*args: Any, **exec_kwargs: Any) -> Any:
        captured["args"] = args
        captured["env"] = exec_kwargs.get("env")
        return proc

    monkeypatch.setattr(
        "cli_agent_orchestrator.services.script_runner.asyncio.create_subprocess_exec",
        _fake_exec,
    )
    return proc, captured


# ---------------------------------------------------------------------------
# Issue: one token, in the spawn environment, bound to the run being spawned
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_blocking_run_gives_the_script_a_token_for_its_run(
    monkeypatch: pytest.MonkeyPatch, operator_token: str
) -> None:
    proc, captured = _spawn_watching(monkeypatch, exit_rc=0)

    result = await run_script_workflow(_FakeScriptSpec(), {}, "run-blocking")

    assert result.state == RunState.COMPLETED
    assert set(captured["env"]) == BASE_ENV_KEYS | {RUN_TOKEN_ENV_VAR}
    assert proc.grant_while_running == RunTokenGrant(run_id="run-blocking", generation="1")
    assert operator_token not in captured["env"].values()


@pytest.mark.asyncio
async def test_background_run_gives_the_script_a_token_for_its_run(
    monkeypatch: pytest.MonkeyPatch, operator_token: str
) -> None:
    proc, captured = _spawn_watching(monkeypatch, exit_rc=0)
    _seed_script_run("run-background")
    record = _make_record("run-background", process=None, generation="1")
    workflow_service.run_registry["run-background"] = record
    env = build_env("run-background", "1", {})

    result = await run_script_workflow_prepared(record, source="print('x')\n", env=env)

    assert result.state == RunState.COMPLETED
    assert set(captured["env"]) == BASE_ENV_KEYS | {RUN_TOKEN_ENV_VAR}
    assert proc.grant_while_running == RunTokenGrant(run_id="run-background", generation="1")
    # The caller's env is not changed: the token is added to a copy at spawn.
    assert set(env) == BASE_ENV_KEYS


@pytest.mark.asyncio
async def test_resumed_run_gets_a_token_for_the_new_generation(
    monkeypatch: pytest.MonkeyPatch, operator_token: str
) -> None:
    workflow_journal.insert_run(
        run_id="run-resumed",
        workflow_name="wf",
        spec_snapshot=json.dumps({"source": "print('x')\n", "path": "/tmp/wf.py"}),
        inputs_json="{}",
        state="failed",
        started_at="2026-07-08T00:00:00Z",
        tier="script",
        generation="3",
    )
    earlier = run_tokens.mint("run-resumed", "3")  # as if an earlier drive had leaked it
    proc, captured = _spawn_watching(monkeypatch, exit_rc=0)

    result = await resume_script_run("run-resumed")

    assert result.state == RunState.COMPLETED
    assert captured["env"]["CAO_WORKFLOW_GENERATION"] == "4"
    assert proc.grant_while_running == RunTokenGrant(run_id="run-resumed", generation="4")
    assert captured["env"][RUN_TOKEN_ENV_VAR] != earlier
    assert run_tokens.resolve(earlier) is None


@pytest.mark.asyncio
async def test_no_token_is_issued_when_authentication_is_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The default posture: the spawn environment is the same six keys as before."""
    assert not auth.is_auth_enabled()
    proc, captured = _spawn_watching(monkeypatch, exit_rc=0)

    result = await run_script_workflow(_FakeScriptSpec(), {}, "run-no-auth")

    assert result.state == RunState.COMPLETED
    assert set(captured["env"]) == BASE_ENV_KEYS
    assert run_tokens._grant_by_digest == {}


def test_build_env_itself_never_carries_a_token(operator_token: str) -> None:
    """Pins the constructed-env contract: the token is added at spawn, not here."""
    assert set(build_env("run-x", "1", {})) == BASE_ENV_KEYS
    assert set(build_env("run-x", "2", {}, resume=True)) == BASE_ENV_KEYS | {"CAO_WORKFLOW_RESUME"}


# ---------------------------------------------------------------------------
# The token is gone on every way out of the drive
# ---------------------------------------------------------------------------
async def _run_and_return_token(monkeypatch: pytest.MonkeyPatch, run_id: str, **proc: Any) -> str:
    _process, captured = _spawn_watching(monkeypatch, **proc)
    await run_script_workflow(_FakeScriptSpec(), {}, run_id)
    token: str = captured["env"][RUN_TOKEN_ENV_VAR]
    return token


@pytest.mark.asyncio
async def test_token_is_revoked_when_the_script_completes(
    monkeypatch: pytest.MonkeyPatch, operator_token: str
) -> None:
    token = await _run_and_return_token(monkeypatch, "run-done", exit_rc=0)
    assert run_tokens.resolve(token) is None
    assert run_tokens._grant_by_digest == {}


@pytest.mark.asyncio
async def test_token_is_revoked_when_the_script_crashes(
    monkeypatch: pytest.MonkeyPatch, operator_token: str
) -> None:
    token = await _run_and_return_token(monkeypatch, "run-crash", exit_rc=3, stderr=b"boom")
    assert run_tokens.resolve(token) is None
    assert run_tokens._grant_by_digest == {}


@pytest.mark.asyncio
async def test_token_is_revoked_when_the_script_times_out(
    monkeypatch: pytest.MonkeyPatch, operator_token: str
) -> None:
    monkeypatch.setattr(script_runner, "WORKFLOW_SCRIPT_TIMEOUT", 0.05)
    monkeypatch.setattr(script_runner, "WORKFLOW_SCRIPT_TERM_GRACE", 0.05)
    proc, captured = _spawn_watching(monkeypatch, exit_rc=0, hang=True)

    result = await run_script_workflow(_FakeScriptSpec(), {}, "run-timeout")

    assert result.kind == "timeout"
    assert proc.grant_while_running == RunTokenGrant(run_id="run-timeout", generation="1")
    assert run_tokens.resolve(captured["env"][RUN_TOKEN_ENV_VAR]) is None
    assert run_tokens._grant_by_digest == {}


@pytest.mark.asyncio
async def test_token_is_revoked_when_the_spawn_fails(
    monkeypatch: pytest.MonkeyPatch, operator_token: str
) -> None:
    """The token is minted before the spawn, so a failed spawn must not leave it."""
    seen: Dict[str, Any] = {}

    async def _boom_exec(*_args: Any, **kwargs: Any) -> Any:
        seen["grant"] = run_tokens.resolve(kwargs["env"][RUN_TOKEN_ENV_VAR])
        raise FileNotFoundError("no such file: python3")

    monkeypatch.setattr(
        "cli_agent_orchestrator.services.script_runner.asyncio.create_subprocess_exec",
        _boom_exec,
    )

    result = await run_script_workflow(_FakeScriptSpec(), {}, "run-spawn-fail")

    assert result.state == RunState.FAILED
    assert seen["grant"] == RunTokenGrant(run_id="run-spawn-fail", generation="1")
    assert run_tokens._grant_by_digest == {}


@pytest.mark.asyncio
async def test_token_is_revoked_when_the_drive_task_is_cancelled(
    monkeypatch: pytest.MonkeyPatch, operator_token: str
) -> None:
    """Server shutdown cancels the background drive; ``CancelledError`` is not an
    ``Exception``, so only a ``finally`` covers it."""
    spawned = asyncio.Event()
    proc = _FakeProcess(exit_rc=0, hang=True)
    captured: Dict[str, Any] = {}

    async def _fake_exec(*_args: Any, **kwargs: Any) -> Any:
        captured["env"] = kwargs["env"]
        spawned.set()
        return proc

    monkeypatch.setattr(
        "cli_agent_orchestrator.services.script_runner.asyncio.create_subprocess_exec",
        _fake_exec,
    )
    _seed_script_run("run-shutdown")
    record = _make_record("run-shutdown", process=None, generation="1")
    workflow_service.run_registry["run-shutdown"] = record

    drive = asyncio.create_task(
        run_script_workflow_prepared(
            record, source="print('x')\n", env=build_env("run-shutdown", "1", {})
        )
    )
    await spawned.wait()
    token = captured["env"][RUN_TOKEN_ENV_VAR]
    assert run_tokens.resolve(token) == RunTokenGrant(run_id="run-shutdown", generation="1")

    drive.cancel()
    with pytest.raises(asyncio.CancelledError):
        await drive

    assert run_tokens.resolve(token) is None
    assert run_tokens._grant_by_digest == {}


@pytest.mark.asyncio
async def test_cancel_revokes_the_token_before_it_signals_the_script(
    monkeypatch: pytest.MonkeyPatch, operator_token: str
) -> None:
    """Cancel waits up to the grace for the script to exit. The token must be dead
    for that whole wait, also when the generation bump cannot be persisted."""
    _seed_script_run("run-cancel")
    record = _make_record("run-cancel", process=_FakeProcess(exit_rc=0), generation="1")
    workflow_service.run_registry["run-cancel"] = record
    token = run_tokens.mint("run-cancel", "1")
    seen: Dict[str, Any] = {}

    def _persist_fails(*_args: Any, **_kwargs: Any) -> None:
        seen["grant_at_bump"] = run_tokens.resolve(token)
        raise RuntimeError("journal is unavailable")

    orig_terminate = script_runner._terminate

    async def _watching_terminate(process: Any, grace: float) -> None:
        seen["grant_at_terminate"] = run_tokens.resolve(token)
        await orig_terminate(process, grace)

    monkeypatch.setattr(workflow_service, "update_run_generation", _persist_fails)
    monkeypatch.setattr(script_runner, "_terminate", _watching_terminate)

    await cancel_script_run(record)

    assert record.state == RunState.CANCELLED
    assert seen == {"grant_at_bump": None, "grant_at_terminate": None}
    assert run_tokens.resolve(token) is None


# ---------------------------------------------------------------------------
# A drive that starts late: its run was cancelled, or cancelled and resumed,
# while it waited for a drive slot
# ---------------------------------------------------------------------------
def _spawn_recording(monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    """Patch the spawn; the returned dict gains ``env`` only if a script starts."""
    _proc, captured = _spawn_watching(monkeypatch, exit_rc=0)
    spawned: Dict[str, Any] = captured
    return spawned


@pytest.mark.asyncio
async def test_a_run_cancelled_while_queued_gets_no_token_and_no_script(
    monkeypatch: pytest.MonkeyPatch, operator_token: str
) -> None:
    """Submit, cancel while the drive still waits for a slot, then let the drive
    run. Before the check the script was spawned at its old generation with a
    token minted, after the cancel, for the bumped one."""
    spawned = _spawn_recording(monkeypatch)
    _seed_script_run("run-queued")
    record = _make_record("run-queued", process=None, generation="1")
    workflow_service.run_registry["run-queued"] = record
    env = build_env("run-queued", "1", {})

    await cancel_script_run(record)
    assert record.cancelled and record.generation == "2"

    result = await run_script_workflow_prepared(record, source="print('x')\n", env=env)

    assert result.state == RunState.CANCELLED
    assert result.kind == "cancelled"
    assert "env" not in spawned, "no script is spawned for a cancelled run"
    assert run_tokens._grant_by_digest == {}
    assert "run-queued" not in script_runner._active_drives
    assert workflow_journal.get_run("run-queued").state == "cancelled"


@pytest.mark.asyncio
async def test_a_queued_drive_does_not_take_a_resumed_drives_token(
    monkeypatch: pytest.MonkeyPatch, operator_token: str
) -> None:
    """Cancel a queued run, resume it, then let the queued drive run. A run has
    one live token, so a mint by the stale drive would drop the resumed drive's
    token and fail its next step with 401. The stale drive must also leave the
    resumed drive's liveness mark and journal row alone."""
    spawned = _spawn_recording(monkeypatch)
    _seed_script_run("run-requeued")
    stale = _make_record("run-requeued", process=None, generation="1")
    workflow_service.run_registry["run-requeued"] = stale
    stale_env = build_env("run-requeued", "1", {})
    await cancel_script_run(stale)

    # What a resume leaves behind while its script runs.
    resumed = _make_record("run-requeued", process=None, generation="3")
    workflow_service.run_registry["run-requeued"] = resumed
    workflow_journal.update_run_state("run-requeued", "running", None)
    script_runner._active_drives.add("run-requeued")
    resumed_token = run_tokens.mint("run-requeued", "3")
    try:
        result = await run_script_workflow_prepared(stale, source="print('x')\n", env=stale_env)

        assert result.state == RunState.CANCELLED
        assert "env" not in spawned, "the stale drive spawns nothing"
        assert run_tokens.resolve(resumed_token) == RunTokenGrant(
            run_id="run-requeued", generation="3"
        )
        assert "run-requeued" in script_runner._active_drives
        assert workflow_journal.get_run("run-requeued").state == "running"
        assert resumed.state == RunState.RUNNING
    finally:
        script_runner._active_drives.discard("run-requeued")


@pytest.mark.asyncio
async def test_the_shared_drive_itself_refuses_a_cancelled_record(
    monkeypatch: pytest.MonkeyPatch, operator_token: str
) -> None:
    """The check sits on the one path all three callers share, so a caller that
    forgets its own check still cannot mint for a cancelled run."""
    spawned = _spawn_recording(monkeypatch)
    _seed_script_run("run-direct")
    record = _make_record("run-direct", process=None, generation="1")
    workflow_service.run_registry["run-direct"] = record
    await cancel_script_run(record)

    result = await script_runner._drive_process(
        record, "/nonexistent/script.py", build_env("run-direct", "1", {})
    )

    assert result.state == RunState.CANCELLED
    assert "env" not in spawned
    assert run_tokens._grant_by_digest == {}


@pytest.mark.asyncio
async def test_the_token_is_bound_to_the_generation_the_script_is_told(
    monkeypatch: pytest.MonkeyPatch, operator_token: str
) -> None:
    """The script sends ``CAO_WORKFLOW_GENERATION`` from its environment on every
    call, and the route compares it with the token's. Both come from the same
    value, so they cannot differ even if the record has moved on."""
    proc, captured = _spawn_watching(monkeypatch, exit_rc=0)
    _seed_script_run("run-bound", generation="4")
    record = _make_record("run-bound", process=None, generation="5")

    await script_runner._drive_process(
        record, "/nonexistent/script.py", build_env("run-bound", "4", {})
    )

    assert captured["env"]["CAO_WORKFLOW_GENERATION"] == "4"
    assert proc.grant_while_running == RunTokenGrant(run_id="run-bound", generation="4")


# ---------------------------------------------------------------------------
# The token dies when the script does, not when the drive is finished with it
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize("exit_rc", [0, 3], ids=["clean-exit", "crash"])
async def test_the_token_is_dead_before_the_drive_drains_and_sweeps(
    monkeypatch: pytest.MonkeyPatch, operator_token: str, exit_rc: int
) -> None:
    """After the script exits the drive still waits for the pipes (up to the
    grace, when a process the script started holds them), and on a crash sweeps
    and journals. A process the script left behind inherited the token; it must
    not be able to launch a step in that window."""
    _proc, captured = _spawn_watching(monkeypatch, exit_rc=exit_rc)
    seen: Dict[str, Any] = {}
    real_wait_for = asyncio.wait_for

    async def _watching_wait_for(awaitable: Any, timeout: Optional[float] = None) -> Any:
        token = captured.get("env", {}).get(RUN_TOKEN_ENV_VAR)
        if token is not None and timeout == script_runner.WORKFLOW_SCRIPT_TERM_GRACE:
            seen.setdefault("grant_at_drain", run_tokens.resolve(token))
        return await real_wait_for(awaitable, timeout)

    monkeypatch.setattr(script_runner.asyncio, "wait_for", _watching_wait_for)

    await run_script_workflow(_FakeScriptSpec(), {}, f"run-exit-{exit_rc}")

    assert seen == {"grant_at_drain": None}


@pytest.mark.asyncio
async def test_the_token_is_dead_before_a_timed_out_script_is_signalled(
    monkeypatch: pytest.MonkeyPatch, operator_token: str
) -> None:
    """On timeout the drive sends SIGTERM and waits out the grace. A script that
    traps SIGTERM is alive for all of it, so the token is revoked before the
    reap starts, not after it: read here at the moment ``_terminate`` is called."""
    monkeypatch.setattr(script_runner, "WORKFLOW_SCRIPT_TIMEOUT", 0.05)
    monkeypatch.setattr(script_runner, "WORKFLOW_SCRIPT_TERM_GRACE", 0.05)
    proc, captured = _spawn_watching(monkeypatch, exit_rc=0, hang=True)
    seen: Dict[str, Any] = {}
    real_terminate = script_runner._terminate

    async def _watching_terminate(process: Any, grace: float) -> None:
        seen["grant_at_terminate"] = run_tokens.resolve(captured["env"][RUN_TOKEN_ENV_VAR])
        seen["signals_before_terminate"] = list(process.signals)
        await real_terminate(process, grace)

    monkeypatch.setattr(script_runner, "_terminate", _watching_terminate)

    result = await run_script_workflow(_FakeScriptSpec(), {}, "run-timeout-reap")

    assert result.kind == "timeout"
    assert seen == {"grant_at_terminate": None, "signals_before_terminate": []}
    assert proc.signals, "the script was signalled after the revoke"


# ---------------------------------------------------------------------------
# A token the script printed is not stored or handed back
# ---------------------------------------------------------------------------
def _spawn_printing(
    monkeypatch: pytest.MonkeyPatch, template: str, **kwargs: Any
) -> Dict[str, Any]:
    """Spawn a fake child whose stderr is ``template`` with its own token filled in."""
    captured: Dict[str, Any] = {}

    async def _fake_exec(*args: Any, **exec_kwargs: Any) -> Any:
        captured["env"] = exec_kwargs.get("env")
        stderr = template.format(token=captured["env"][RUN_TOKEN_ENV_VAR])
        return _FakeProcess(stderr=stderr.encode(), **kwargs)

    monkeypatch.setattr(
        "cli_agent_orchestrator.services.script_runner.asyncio.create_subprocess_exec",
        _fake_exec,
    )
    return captured


_OTHER_CREDENTIAL = "ghp_" + "k" * 36
_PRINTED = {
    "bare": "Traceback (most recent call last):\n{token}\nboom " + _OTHER_CREDENTIAL,
    "os-environ": (
        "environ({{'CAO_WORKFLOW_RUN_ID': 'r', 'CAO_WORKFLOW_RUN_TOKEN': '{token}'}})\n"
        "boom " + _OTHER_CREDENTIAL
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("printed", sorted(_PRINTED))
@pytest.mark.parametrize("ending", ["crash", "timeout"])
async def test_a_printed_token_is_redacted_in_the_stored_error_and_the_result(
    monkeypatch: pytest.MonkeyPatch, operator_token: str, printed: str, ending: str
) -> None:
    """A failed run keeps its stderr tail: in the journal row, and in the
    ``warnings`` of the result the run route returns. A script that printed
    ``os.environ`` or the token itself put the token there. Both copies go
    through the redactor, which knows the token's shape, and so does any other
    credential in the tail."""
    if ending == "timeout":
        monkeypatch.setattr(script_runner, "WORKFLOW_SCRIPT_TIMEOUT", 0.05)
        monkeypatch.setattr(script_runner, "WORKFLOW_SCRIPT_TERM_GRACE", 0.05)
        captured = _spawn_printing(monkeypatch, _PRINTED[printed], exit_rc=0, hang=True)
    else:
        captured = _spawn_printing(monkeypatch, _PRINTED[printed], exit_rc=3)
    run_id = f"run-printed-{printed}-{ending}"

    result = await run_script_workflow(_FakeScriptSpec(), {}, run_id)

    token = captured["env"][RUN_TOKEN_ENV_VAR]
    assert result.state == RunState.FAILED
    stored = workflow_journal.get_run(run_id).error
    returned = "\n".join(result.warnings)
    for where, text in (("journal", stored), ("result warnings", returned)):
        assert "boom" in text, where
        assert token not in text, where
        assert "[REDACTED:cao_run_token]" in text, where
        assert _OTHER_CREDENTIAL not in text, where
