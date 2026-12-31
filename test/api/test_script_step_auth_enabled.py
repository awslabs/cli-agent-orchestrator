"""A script-tier agent step runs against a server with API authentication on (issue #829).

The reported case, end to end and in process. The real runner drives a run; the
"script" is a fake process that does what a workflow script does: it calls the
real ``cao_workflow.run_step`` with exactly the ``CAO_WORKFLOW_*`` and
``CAO_API_BASE_URL`` variables the runner put in the spawn environment, and the
SDK's ``urlopen`` is wired to the real FastAPI route table. Only the provider
launch behind ``run_agent_step`` is stubbed.

Nothing in the in-process tests names the credential or how it travels. The
assertions are the issue's acceptance criteria: the step launches, the script
never holds the operator's token, and what the script was given stops working
when its run ends.

The last test repeats the reported case with nothing faked on the script's
side: a real child process, the real SDK and a real loopback socket.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import secrets
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional
from unittest.mock import AsyncMock, patch
from urllib.error import HTTPError
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

import cao_workflow
from cao_workflow import _transport as shim_transport
from cli_agent_orchestrator.api.main import app
from cli_agent_orchestrator.clients.database import (
    _migrate_workflow_run,
    _migrate_workflow_run_step,
)
from cli_agent_orchestrator.constants import TERMINALS_RUN_STEP_ROUTE
from cli_agent_orchestrator.models.terminal import AgentStepResult, TerminalStatus
from cli_agent_orchestrator.models.workflow_runtime import RunState
from cli_agent_orchestrator.plugins import PluginRegistry
from cli_agent_orchestrator.security import auth
from cli_agent_orchestrator.services import script_runner, workflow_journal, workflow_service
from cli_agent_orchestrator.services.script_runner import ScriptRunRecord

_RUN_AGENT_STEP = "cli_agent_orchestrator.api.main.run_agent_step"
_REPO_ROOT = Path(__file__).resolve().parents[2]
RUN_ID = "run-auth-829"
TS = "2026-12-01T00:00:00Z"

# What the workflow SDK reads from its process environment.
_SDK_ENV_PREFIX = "CAO_WORKFLOW_"
_SDK_ENV_EXTRA = ("CAO_API_BASE_URL",)


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A temporary journal and scratch folder, and an empty run registry."""
    monkeypatch.setattr(
        "cli_agent_orchestrator.constants.DATABASE_FILE", tmp_path / "wf.db", raising=True
    )
    _migrate_workflow_run()
    _migrate_workflow_run_step()
    monkeypatch.setattr(script_runner, "WORKFLOW_SCRIPT_SCRATCH_DIR", tmp_path / "scratch")
    before = dict(workflow_service.run_registry)
    workflow_service.run_registry.clear()
    workflow_service._active_drives.clear()
    yield
    workflow_service.run_registry.clear()
    workflow_service.run_registry.update(before)
    workflow_service._active_drives.clear()


@pytest.fixture
def operator_token(monkeypatch: pytest.MonkeyPatch) -> str:
    """Switch API authentication on in local-token mode; return the operator's token."""
    for var in ("AUTH0_DOMAIN", "AUTH0_AUDIENCE", "CAO_AUTH_JWKS_URI", "CAO_AUTH_ISSUER"):
        monkeypatch.delenv(var, raising=False)
    token = secrets.token_hex(16)
    monkeypatch.setenv("CAO_AUTH_LOCAL_TOKEN", token)
    assert auth.is_auth_enabled() and auth.is_local_token_mode()
    return token


class _Hop:
    """One request the SDK made, as the route table answered it."""

    def __init__(self, method: str, path: str, status: int, bearer: Optional[str]) -> None:
        self.method = method
        self.path = path
        self.status = status
        self.bearer = bearer


class _UrlopenResult:
    def __init__(self, content: bytes, status: int) -> None:
        self._content = content
        self._status = status

    def __enter__(self) -> "_UrlopenResult":
        return self

    def __exit__(self, *_exc: Any) -> None:
        return None

    def read(self) -> bytes:
        return self._content

    def getcode(self) -> int:
        return self._status


class _AppBoundary:
    """Stands in for ``urlopen``: sends the SDK's request into the real app.

    Kept in this module, with no import from another test module, so that this
    file runs unchanged against the code before the fix and fails there with the
    reported 401.
    """

    def __init__(self) -> None:
        self.client = TestClient(app, base_url="http://localhost")
        self.hops: List[_Hop] = []

    def urlopen(self, request: Any, timeout: Optional[float] = None) -> _UrlopenResult:
        headers = {key.title(): value for key, value in request.header_items()}
        path = urlsplit(request.full_url).path
        response = self.client.request(
            request.get_method(),
            path,
            headers=headers,
            json=json.loads(request.data.decode("utf-8")),
        )
        self.hops.append(
            _Hop(request.get_method(), path, response.status_code, headers.get("Authorization"))
        )
        if response.status_code >= 400:
            raise HTTPError(
                request.full_url,
                response.status_code,
                "error",
                response.headers,  # type: ignore[arg-type]
                io.BytesIO(response.content),
            )
        return _UrlopenResult(response.content, response.status_code)


@pytest.fixture
def boundary(monkeypatch: pytest.MonkeyPatch) -> _AppBoundary:
    """Route the SDK's one ``urlopen`` call into the real app and record each hop."""
    app.state.plugin_registry = PluginRegistry()
    adapter = _AppBoundary()
    monkeypatch.setattr(shim_transport, "urlopen", adapter.urlopen)
    return adapter


def _register_run(run_id: str, generation: str = "1") -> ScriptRunRecord:
    """Journal a script run and publish its live record, as the run route does."""
    workflow_journal.insert_run(
        run_id=run_id,
        workflow_name="wf",
        spec_snapshot='{"source":"","launch_guard":null}',
        inputs_json="{}",
        state="running",
        started_at=TS,
        tier="script",
        generation=generation,
    )
    record = ScriptRunRecord(
        run_id=run_id,
        workflow_name="wf",
        state=RunState.RUNNING,
        cancelled=False,
        current_step_id=None,
        step_states={},
        process=None,
        generation=generation,
        started_at=TS,
        finished_at=None,
        tier="script",
    )
    workflow_service.run_registry[run_id] = record
    return record


def _call_sdk_as_the_script(spawn_env: Dict[str, str]) -> Any:
    """Call ``run_step`` with the SDK's variables set exactly as the child has them.

    The server and the "script" share one process here, so the script's
    environment is overlaid on ``os.environ`` for the call: each variable the
    SDK reads is set from ``spawn_env`` or removed when the runner did not
    provide it. The server's own variables are left alone.
    """
    names = {name for name in list(os.environ) + list(spawn_env) if _sdk_reads(name)}
    saved = {name: os.environ.get(name) for name in names}
    try:
        for name in names:
            if name in spawn_env:
                os.environ[name] = spawn_env[name]
            else:
                os.environ.pop(name, None)
        return cao_workflow.run_step("kiro_cli", "developer", "do it", step_id="s1")
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def _sdk_reads(name: str) -> bool:
    return name.startswith(_SDK_ENV_PREFIX) or name in _SDK_ENV_EXTRA


class _Stream:
    async def read(self, n: int = -1) -> bytes:
        return b""


class _OneStepScript:
    """A fake child process: a script that runs one agent step and exits.

    ``wait()`` is the script's body. It exits 0 when ``run_step`` returned and 1
    when it raised, like a script that lets the SDK's error propagate.
    """

    def __init__(self, spawn_env: Dict[str, str]) -> None:
        self.spawn_env = dict(spawn_env)
        self.returncode: Optional[int] = None
        self.stdout = _Stream()
        self.stderr = _Stream()
        self.handle: Any = None
        self.error: Optional[BaseException] = None

    async def wait(self) -> int:
        if self.returncode is None:
            try:
                self.handle = await asyncio.to_thread(_call_sdk_as_the_script, self.spawn_env)
                self.returncode = 0
            except Exception as exc:  # noqa: BLE001 - the script's exit status carries it
                self.error = exc
                self.returncode = 1
        return self.returncode

    def terminate(self) -> None:
        self.returncode = -15

    def kill(self) -> None:
        self.returncode = -9


def _spawn_one_step_scripts(monkeypatch: pytest.MonkeyPatch) -> Dict[str, _OneStepScript]:
    spawned: Dict[str, _OneStepScript] = {}

    async def _fake_exec(*_args: Any, **kwargs: Any) -> _OneStepScript:
        spawned["script"] = _OneStepScript(kwargs["env"])
        return spawned["script"]

    monkeypatch.setattr(
        "cli_agent_orchestrator.services.script_runner.asyncio.create_subprocess_exec",
        _fake_exec,
    )
    return spawned


def _why(script: _OneStepScript) -> str:
    """The script's error and the response body behind it, for a failure message."""
    return f"{script.error!r} {getattr(script.error, 'body', '')}"


def _step_result() -> AgentStepResult:
    return AgentStepResult(
        terminal_id="fresh-terminal", last_message="the answer", status=TerminalStatus.COMPLETED
    )


async def _drive_one_step_run(monkeypatch: pytest.MonkeyPatch) -> _OneStepScript:
    """Drive RUN_ID through the real runner; return the script that ran."""
    record = _register_run(RUN_ID)
    spawned = _spawn_one_step_scripts(monkeypatch)
    await script_runner.run_script_workflow_prepared(
        record, source="print('unused')\n", env=script_runner.build_env(RUN_ID, "1", {})
    )
    return spawned["script"]


@pytest.mark.asyncio
async def test_script_agent_step_launches_with_auth_enabled(
    monkeypatch: pytest.MonkeyPatch, operator_token: str, boundary
) -> None:
    """The reported case: with authentication on, the script's agent step launches."""
    with patch(_RUN_AGENT_STEP, new=AsyncMock(return_value=_step_result())) as run_agent_step:
        script = await _drive_one_step_run(monkeypatch)

    assert [(hop.method, hop.path, hop.status) for hop in boundary.hops] == [
        ("POST", TERMINALS_RUN_STEP_ROUTE, 200)
    ], f"the script's run-step call was not admitted: {_why(script)}"
    run_agent_step.assert_awaited_once()
    assert script.handle.output == "the answer"


@pytest.mark.asyncio
async def test_script_never_receives_the_operator_token(
    monkeypatch: pytest.MonkeyPatch, operator_token: str, boundary
) -> None:
    """The operator's token is in neither the spawn environment nor the request.

    Pins existing behaviour: this passes before the fix too (the script was given
    nothing at all). It is here so that a fix which forwards the operator's token
    fails.

    It covers what the server hands the script and nothing more. The script runs
    as the server's OS user and can read the server's own environment; that is
    documented in ``docs/configuration.md`` and is not what this test checks."""
    with patch(_RUN_AGENT_STEP, new=AsyncMock(return_value=_step_result())):
        script = await _drive_one_step_run(monkeypatch)

    assert operator_token not in script.spawn_env.values()
    assert "CAO_AUTH_LOCAL_TOKEN" not in script.spawn_env
    assert boundary.hops, "the script made no run-step call"
    assert boundary.hops[0].bearer != f"Bearer {operator_token}"


@pytest.mark.asyncio
async def test_script_credential_stops_working_when_the_run_ends(
    monkeypatch: pytest.MonkeyPatch, operator_token: str, boundary
) -> None:
    """Replaying the script's own request after its run finished is refused with 401."""
    with patch(_RUN_AGENT_STEP, new=AsyncMock(return_value=_step_result())) as run_agent_step:
        await _drive_one_step_run(monkeypatch)
        assert boundary.hops and boundary.hops[0].status == 200
        script_bearer = boundary.hops[0].bearer
        assert script_bearer

        replay = boundary.client.post(
            TERMINALS_RUN_STEP_ROUTE,
            json={
                "provider": "kiro_cli",
                "agent": "developer",
                "prompt": "do it again",
                "env_vars": {
                    "CAO_WORKFLOW_RUN_ID": RUN_ID,
                    "CAO_WORKFLOW_GENERATION": "1",
                    "CAO_WORKFLOW_STEP_ID": "s2",
                },
            },
            headers={"Authorization": script_bearer},
        )

    assert replay.status_code == 401
    run_agent_step.assert_awaited_once()


@pytest.mark.asyncio
async def test_script_step_without_auth_sends_no_credential(
    monkeypatch: pytest.MonkeyPatch, boundary
) -> None:
    """Authentication off (the default): no credential is issued and the step launches.

    Pins existing behaviour: the spawn environment and the request are what they
    were before the fix."""
    for var in ("AUTH0_DOMAIN", "CAO_AUTH_JWKS_URI", "CAO_AUTH_LOCAL_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    assert not auth.is_auth_enabled()

    with patch(_RUN_AGENT_STEP, new=AsyncMock(return_value=_step_result())) as run_agent_step:
        script = await _drive_one_step_run(monkeypatch)

    assert set(script.spawn_env) == {
        "CAO_WORKFLOW_RUN_ID",
        "CAO_WORKFLOW_GENERATION",
        "CAO_API_BASE_URL",
        "CAO_WORKFLOW_INPUTS",
        "PATH",
        "HOME",
    }
    assert [(hop.status, hop.bearer) for hop in boundary.hops] == [(200, None)], _why(script)
    run_agent_step.assert_awaited_once()


# ---------------------------------------------------------------------------
# The same case with a real script process and a real socket
# ---------------------------------------------------------------------------
_REAL_SCRIPT = """\
import os

from cao_workflow import emit_output, run_step

handle = run_step("kiro_cli", "developer", "do it", step_id="s1")
emit_output(
    {
        "answer": handle.output,
        "cao_variables": sorted(name for name in os.environ if name.startswith("CAO_")),
    }
)
"""


class _AppProxyHandler(BaseHTTPRequestHandler):
    """Forwards each POST, with its ``Authorization`` header, into the real app."""

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler's naming
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        bearer = self.headers.get("Authorization")
        response = self.server.client.post(  # type: ignore[attr-defined]
            self.path, json=body, headers={"Authorization": bearer} if bearer else {}
        )
        self.server.seen.append((self.path, response.status_code, bearer))  # type: ignore[attr-defined]
        self.send_response(response.status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(response.content)))
        self.end_headers()
        self.wfile.write(response.content)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - keep stderr quiet
        return


@pytest.fixture
def app_on_loopback(monkeypatch: pytest.MonkeyPatch) -> Iterator[HTTPServer]:
    """Serve the real route table on a loopback port and point new scripts at it."""
    app.state.plugin_registry = PluginRegistry()
    server = HTTPServer(("127.0.0.1", 0), _AppProxyHandler)
    server.client = TestClient(app, base_url="http://localhost")  # type: ignore[attr-defined]
    server.seen = []  # type: ignore[attr-defined]
    monkeypatch.setattr(script_runner, "API_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_real_script_process_launches_its_step_with_auth_enabled(
    operator_token: str, app_on_loopback: HTTPServer
) -> None:
    """A real child process, started by the real runner with the real constructed
    environment, calls the real SDK over a real socket and its step launches."""
    record = _register_run(RUN_ID)

    with patch(_RUN_AGENT_STEP, new=AsyncMock(return_value=_step_result())) as run_agent_step:
        result = await script_runner.run_script_workflow_prepared(
            record, source=_REAL_SCRIPT, env=script_runner.build_env(RUN_ID, "1", {})
        )

    assert result.state == RunState.COMPLETED, result.warnings
    assert result.output["answer"] == "the answer"
    run_agent_step.assert_awaited_once()
    # The child was given its run token and nothing of the server's own auth setup.
    assert result.output["cao_variables"] == [
        "CAO_API_BASE_URL",
        "CAO_WORKFLOW_GENERATION",
        "CAO_WORKFLOW_INPUTS",
        "CAO_WORKFLOW_RUN_ID",
        "CAO_WORKFLOW_RUN_TOKEN",
    ]
    [(path, status, bearer)] = app_on_loopback.seen
    assert (path, status) == (TERMINALS_RUN_STEP_ROUTE, 200)
    assert bearer and bearer != f"Bearer {operator_token}"


@pytest.mark.integration
@pytest.mark.asyncio
async def test_the_raw_http_example_runs_with_auth_enabled(
    operator_token: str, app_on_loopback: HTTPServer
) -> None:
    """``docs/examples/loop_raw_http_example.py`` is the documented way to call
    run-step without the SDK. Run as a real child process against a server with
    authentication on, it sends the run token itself and its three steps launch."""
    source = (_REPO_ROOT / "docs" / "examples" / "loop_raw_http_example.py").read_text("utf-8")
    assert "cao_workflow" not in source.split('"""', 2)[2], "the example must not use the SDK"
    record = _register_run(RUN_ID)

    with patch(_RUN_AGENT_STEP, new=AsyncMock(return_value=_step_result())) as run_agent_step:
        result = await script_runner.run_script_workflow_prepared(
            record, source=source, env=script_runner.build_env(RUN_ID, "1", {})
        )

    assert result.state == RunState.COMPLETED, result.warnings
    assert result.output == {"iterations": 3, "outputs": ["the answer"] * 3}
    assert run_agent_step.await_count == 3
    assert [status for _path, status, _bearer in app_on_loopback.seen] == [200, 200, 200]
    assert all(
        bearer and bearer != f"Bearer {operator_token}"
        for _path, _status, bearer in app_on_loopback.seen
    )
