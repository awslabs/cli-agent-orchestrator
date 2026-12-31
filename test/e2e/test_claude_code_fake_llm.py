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
import time
import uuid
from test.e2e.fake_llm import Reply, echo_last_user_text
from test.e2e.fake_llm.server import last_user_text

import pytest
import requests

pytestmark = [pytest.mark.e2e, pytest.mark.must_run("e2e-claude-fake")]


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

        turn = next(body for body in fake_llm.agent_turns() if marker in last_user_text(body))
        assert "Another Claude session sent a message" in json.dumps(turn["messages"])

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


def test_assigned_claude_worker_reports_back_through_cao_mcp(claude_cao_server, fake_llm, tmp_path):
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
        """Follow the latest tool result even when the CLI appends system context."""
        tools = [tool["name"] for tool in body.get("tools") or []]
        last = next((m for m in reversed(body["messages"]) if m["role"] == "user"), {})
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
                "working_directory": str(tmp_path),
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

        # Type a draft without Enter. Only the later manual Enter may send it.
        fake_llm.responder = echo_last_user_text
        draft = "draft" + uuid.uuid4().hex[:6]
        terminal = f"{base}/terminals/{worker}"
        for key in draft:
            _post(f"{terminal}/key", params={"key": key})
        followup = "inbox-" + uuid.uuid4().hex
        _post(f"{terminal}/inbox/messages", params={"sender_id": supervisor, "message": followup})

        def received(text):
            """Check the actual payload seen by the real CLI's model."""
            texts = [last_user_text(turn) for turn in fake_llm.agent_turns()]
            return text in texts, texts[-1:]

        _wait_for(lambda: received(followup), name="socket delivery alongside draft")
        _wait_for(worker_completed, name="inbox completion")
        assert not received(draft)[0]
        _post(f"{terminal}/key", params={"key": "Enter"})
        _wait_for(lambda: received(draft), name="intact draft after manual Enter")
    finally:
        fake_llm.responder = echo_last_user_text
        requests.delete(f"{base}/sessions/{session}", timeout=60)
