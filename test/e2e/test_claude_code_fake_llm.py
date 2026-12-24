"""The real ``claude`` binary under cao-server and tmux, answered by a scripted fake model.

Keyless and deterministic: Claude Code is pointed at ``FakeAnthropicServer``
through its own settings in the redirected ``$HOME``, so this exercises CAO's
real launch command, startup-dialog handling, MCP wiring and screen parsing
against the real CLI, while every model turn is scripted by the test.

Run locally with a stock Claude Code on PATH (or ``CAO_E2E_CLAUDE_BIN``):

    uv run pytest -m e2e test/e2e/test_claude_code_fake_llm.py --no-cov -o addopts=
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from test.e2e.fake_llm import FakeAnthropicServer, Reply, echo_last_user_text
from test.e2e.fake_llm.server import last_user_text
from test.fixtures.cao_server import CaoServer, _pick_free_port, _start_cao_server
from typing import Iterator

import pytest
import requests

pytestmark = [pytest.mark.e2e, pytest.mark.must_run("e2e-claude-fake")]

# A fixed, obviously fake key. Claude Code asks once before it uses a custom
# key in interactive mode; it remembers the answer by the key's last 20 chars.
# Built at run time so no committed line looks like a key to the secret scanners.
FAKE_KEY = "sk-" + "ant-" + "fake-e2e-key-" + "0123456789abcdef"


def _claude_binary() -> str:
    found = os.environ.get("CAO_E2E_CLAUDE_BIN") or shutil.which("claude")
    if not found:
        pytest.skip("claude CLI not installed")
    return found


def seed_claude_home(home: Path, base_url: str) -> None:
    """Point Claude Code at the fake model and pre-answer its first-run screens.

    CAO forwards only an allowlist of env vars into tmux panes (no
    ``ANTHROPIC_*``), so the endpoint goes in Claude's own settings ``env``
    block, which the CLI applies to itself at startup.
    """
    claude_dir = home / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    (claude_dir / "settings.json").write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": base_url,
                    "ANTHROPIC_API_KEY": FAKE_KEY,
                    "DISABLE_TELEMETRY": "1",
                    "DISABLE_AUTOUPDATER": "1",
                    "DISABLE_ERROR_REPORTING": "1",
                    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                },
            }
        )
    )
    (home / ".claude.json").write_text(
        json.dumps(
            {
                "hasCompletedOnboarding": True,
                "theme": "dark",
                "customApiKeyResponses": {"approved": [FAKE_KEY[-20:]], "rejected": []},
                "bypassPermissionsModeAccepted": True,
            }
        )
    )


@pytest.fixture(scope="module")
def fake_llm() -> Iterator[FakeAnthropicServer]:
    with FakeAnthropicServer() as server:
        yield server


@pytest.fixture(scope="module")
def claude_cao_server(tmp_path_factory, fake_llm) -> Iterator[CaoServer]:
    """A cao-server whose PATH resolves ``claude`` to the binary under test."""
    binary = Path(_claude_binary()).resolve()
    bin_dir = tmp_path_factory.mktemp("claude_bin")
    (bin_dir / "claude").symlink_to(binary)
    home = tmp_path_factory.mktemp("cao_home_claude")
    seed_claude_home(home, fake_llm.url)
    # Under /tmp, not pytest's basetemp: on macOS that path plus tmux-<uid>/default
    # passes the 104-byte socket path limit and tmux cannot start (as test/conftest.py).
    tmux_dir = tempfile.mkdtemp(prefix="cao-tmux-", dir="/tmp")
    with pytest.MonkeyPatch.context() as env:
        # CAO forwards CLAUDE_CODE_USE_BEDROCK/VERTEX/FOUNDRY and AWS_* into
        # panes on purpose. A developer shell that routes Claude to Bedrock
        # would silently bypass the fake model, so the server must not see them.
        for key in list(os.environ):
            if key.startswith(("ANTHROPIC_", "CLAUDE", "AWS_", "TMUX")):
                env.delenv(key)
        server = _start_cao_server(
            home,
            _pick_free_port(),
            extra_env={
                "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                # A private tmux server: panes must not inherit a developer's
                # already-running tmux server or its environment.
                "TMUX_TMPDIR": tmux_dir,
            },
        )
    try:
        yield server
    finally:
        server.stop()
        # CAO turns exit-empty off, and the tmux daemon is not in cao-server's
        # process group, so stop the private server explicitly.
        socket = Path(tmux_dir) / f"tmux-{os.getuid()}" / "default"
        env = {k: v for k, v in os.environ.items() if not k.startswith("TMUX")}
        subprocess.run(
            ["tmux", "-S", str(socket), "kill-server"], env=env, capture_output=True, check=False
        )
        shutil.rmtree(tmux_dir, ignore_errors=True)


def _post(url: str, **kwargs):
    response = requests.post(url, timeout=120, **kwargs)
    assert response.ok, response.text
    return response.json()


def test_handoff_round_trip_through_real_claude(claude_cao_server, fake_llm, tmp_path):
    """run-step launches real Claude Code, sends the task, and extracts the scripted reply."""
    base = claude_cao_server.url
    marker = f"handoff-{uuid.uuid4().hex}"
    session = f"claude-fake-{uuid.uuid4().hex[:12]}"
    created = _post(
        f"{base}/sessions",
        params={"provider": "mock_cli", "agent_profile": "developer", "session_name": session},
    )
    supervisor, session = created["id"], created["session_name"]
    try:
        response = _post(
            f"{base}/terminals/run-step",
            json={
                "provider": "claude_code",
                "agent": "developer",
                "prompt": marker,
                "delegation_message": marker,
                "orchestration_type": "handoff",
                "caller_id": supervisor,
                "working_directory": str(tmp_path),
                "timeout": 90,
            },
        )

        assert response["status"].lower() == "completed", response
        assert f"ECHO: {marker}" in response["last_message"], response
        assert response["torn_down"] is True

        # The model saw the delegated task, through the real CLI's agent loop.
        turns = fake_llm.agent_turns()
        assert any(marker in json.dumps(body.get("messages")) for body in turns)

    finally:
        requests.delete(f"{base}/sessions/{session}", timeout=60)


SEND_MESSAGE_TOOL = "mcp__cao-mcp-server__send_message"
#: Claude Code's loader for deferred tools. 2.1.352 puts MCP tools behind it; 2.1.139 did not.
TOOL_SEARCH = "ToolSearch"


def _wait_for(predicate, timeout=90, name="condition"):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        settled, last = predicate()
        if settled:
            return last
        time.sleep(0.5)
    pytest.fail(f"{name} did not settle within {timeout}s (last: {last!r})")


def test_assigned_claude_worker_reports_back_through_cao_mcp(claude_cao_server, fake_llm):
    """The fake model makes real Claude call CAO's send_message tool; the supervisor receives it.

    Covers the MCP wiring CAO generates for Claude (--mcp-config, terminal
    identity forwarding, caller resolution) and inbox delivery end to end.
    """
    base = claude_cao_server.url
    marker = f"assign-{uuid.uuid4().hex}"
    result = f"result-{marker}"
    offered: list[list[str]] = []
    searched: list[list[str]] = []
    sent: list[bool] = []

    def send() -> Reply:
        sent.append(True)
        return Reply(tool_name=SEND_MESSAGE_TOOL, tool_input={"message": result})

    def responder(body):
        tools = [tool["name"] for tool in body.get("tools") or []]
        last = (body.get("messages") or [{}])[-1]
        content = last.get("content")
        if isinstance(content, list) and any(b.get("type") == "tool_result" for b in content):
            if sent:
                return Reply(text=f"Reported {result} to the supervisor.")
            # The ToolSearch result: the tool it loaded must now be offered.
            offered.append(tools)
            return send()
        if marker in last_user_text(body):
            if SEND_MESSAGE_TOOL not in tools and TOOL_SEARCH in tools:
                # Newer Claude Code defers MCP tools behind ToolSearch (2.1.139
                # offered them upfront). Load it the way a real model would.
                searched.append(tools)
                return Reply(
                    tool_name=TOOL_SEARCH,
                    tool_input={"query": f"select:{SEND_MESSAGE_TOOL}", "max_results": 1},
                )
            offered.append(tools)
            return send()
        return Reply(text="ok")

    fake_llm.responder = responder
    session = f"claude-assign-{uuid.uuid4().hex[:12]}"
    created = _post(
        f"{base}/sessions",
        params={"provider": "mock_cli", "agent_profile": "developer", "session_name": session},
    )
    supervisor, session = created["id"], created["session_name"]
    try:
        worker = _post(
            f"{base}/sessions/{session}/terminals",
            params={
                "provider": "claude_code",
                "agent_profile": "developer",
                "caller_id": supervisor,
                "defer_init": "true",
            },
            json={"initial_message": marker, "initial_message_orchestration_type": "assign"},
        )["id"]

        def worker_completed():
            terminal = requests.get(f"{base}/terminals/{worker}", timeout=5).json()
            return terminal["status"].lower() == "completed", terminal

        _wait_for(worker_completed, name="claude worker completion")
        assert offered, "the scripted turn never ran"
        # `searched` says which path the pinned CLI took: deferred (ToolSearch) or upfront.
        assert SEND_MESSAGE_TOOL in offered[0], {"offered": offered, "searched": searched}

        def supervisor_received():
            output = requests.get(
                f"{base}/terminals/{supervisor}/output", params={"mode": "full"}, timeout=5
            ).json()["output"]
            return result in output, output[-500:]

        _wait_for(supervisor_received, name="supervisor received the worker's report")
    finally:
        fake_llm.responder = echo_last_user_text
        requests.delete(f"{base}/sessions/{session}", timeout=60)
