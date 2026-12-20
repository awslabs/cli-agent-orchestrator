"""End-to-end inbox delivery tests (send_message API simulation).

Tests the inbox delivery plumbing via the CAO API:
1. Create two terminals (sender and receiver) in the same session
2. Wait for both to reach IDLE
3. Send message from sender to receiver's inbox via API
4. Verify message appears in receiver's inbox
5. Verify receiver processes the message (status transitions)
6. Cleanup

NOTE: These tests send messages via the CAO API, not via an agent calling
the send_message() MCP tool. For real agent-to-agent communication via
MCP tools, see test_supervisor_orchestration.py.

Requires: running CAO server, authenticated CLI tools (codex, claude, kiro-cli, copilot), tmux.

Run:
    uv run pytest -m e2e test/e2e/test_send_message.py -v
    uv run pytest -m e2e test/e2e/test_send_message.py -v -k codex
    uv run pytest -m e2e test/e2e/test_send_message.py -v -k claude_code
    uv run pytest -m e2e test/e2e/test_send_message.py -v -k kiro_cli
    uv run pytest -m e2e test/e2e/test_send_message.py -v -k copilot
"""

import time
import uuid
from test.e2e.conftest import (
    cleanup_terminal,
    create_terminal,
    get_terminal_status,
)

import pytest
import requests

from cli_agent_orchestrator.constants import API_BASE_URL


def _create_terminal_in_session(session_name: str, provider: str, agent_profile: str):
    """Create a terminal in an existing session.

    Returns (terminal_id, window_name).
    """
    resp = requests.post(
        f"{API_BASE_URL}/sessions/{session_name}/terminals:operator",
        params={
            "provider": provider,
            "agent_profile": agent_profile,
        },
    )
    assert resp.status_code in (
        200,
        201,
    ), f"Terminal creation in session failed: {resp.status_code} {resp.text}"
    data = resp.json()
    return data["id"]


def _send_inbox_message(sender_id: str, receiver_id: str, message: str):
    """Send a message to a terminal's inbox via the API."""
    resp = requests.post(
        f"{API_BASE_URL}/terminals/{receiver_id}/inbox/messages",
        params={"sender_id": sender_id, "message": message},
    )
    assert resp.status_code == 200, f"Inbox message send failed: {resp.status_code} {resp.text}"
    return resp.json()


def _get_inbox_messages(terminal_id: str, status_filter: str = None):
    """Get inbox messages for a terminal."""
    params = {"limit": 50}
    if status_filter:
        params["status"] = status_filter
    resp = requests.get(
        f"{API_BASE_URL}/terminals/{terminal_id}/inbox/messages",
        params=params,
    )
    assert resp.status_code == 200, f"Get inbox messages failed: {resp.status_code} {resp.text}"
    return resp.json()


def _run_send_message_test(provider: str, agent_profile: str):
    """Core send_message test: create two terminals, send message via inbox.

    Tests:
    - Message is created in receiver's inbox
    - Message has correct sender_id
    - Message content is preserved
    """
    session_suffix = uuid.uuid4().hex[:6]
    session_name = f"e2e-sendmsg-{provider}-{session_suffix}"
    sender_id = None
    receiver_id = None
    actual_session = None

    try:
        # Step 1: Create first terminal (acts as sender / supervisor)
        sender_id, actual_session = create_terminal(provider, agent_profile, session_name)
        assert sender_id, "Sender terminal ID should not be empty"

        # Step 2: Wait for sender to be ready (idle or completed).
        start = time.time()
        while time.time() - start < 90.0:
            s = get_terminal_status(sender_id)
            if s in ("idle", "completed"):
                break
            if s == "error":
                break
            time.sleep(3)
        assert s in (
            "idle",
            "completed",
        ), f"Sender terminal did not become ready within 90s (provider={provider})"

        # Step 3: Create second terminal in the same session (acts as receiver)
        receiver_id = _create_terminal_in_session(actual_session, provider, agent_profile)
        assert receiver_id, "Receiver terminal ID should not be empty"

        # Step 4: Wait for receiver to be ready (idle or completed).
        start = time.time()
        while time.time() - start < 90.0:
            s = get_terminal_status(receiver_id)
            if s in ("idle", "completed"):
                break
            if s == "error":
                break
            time.sleep(3)
        assert s in (
            "idle",
            "completed",
        ), f"Receiver terminal did not become ready within 90s (provider={provider})"

        # Step 5: Send message from sender to receiver's inbox
        test_message = f"E2E test message from {sender_id} at {time.time()}"
        result = _send_inbox_message(sender_id, receiver_id, test_message)
        assert result.get("message_id"), "Message should have an ID"
        assert result.get("sender_id") == sender_id, "Sender ID should match"
        assert result.get("receiver_id") == receiver_id, "Receiver ID should match"

        # Step 6: Verify message appears in receiver's inbox
        # Give the inbox service a moment to process
        time.sleep(3)
        messages = _get_inbox_messages(receiver_id)
        assert len(messages) > 0, "Receiver should have at least one inbox message"

        # Find our message
        found = False
        for msg in messages:
            if msg.get("sender_id") == sender_id and test_message in msg.get("message", ""):
                found = True
                break
        assert found, (
            f"Test message not found in receiver's inbox. "
            f"Messages: {[m.get('message', '')[:50] for m in messages]}"
        )

        # Step 7: Verify message was DELIVERED (not stuck as PENDING).
        # Poll inbox message status — the inbox service may take a few seconds
        # to detect IDLE and paste the message into the receiver's terminal.
        delivered = False
        for _ in range(24):  # up to 120s (TUI providers need time to go IDLE)
            time.sleep(5)
            messages = _get_inbox_messages(receiver_id, status_filter="delivered")
            if any(
                m.get("sender_id") == sender_id and test_message in m.get("message", "")
                for m in messages
            ):
                delivered = True
                break
        assert delivered, (
            f"Inbox message should have been delivered (status=delivered) within 120s. "
            f"All messages: {_get_inbox_messages(receiver_id)}"
        )

        # Step 8: Verify receiver processes the message (should transition from IDLE).
        # After inbox delivery, the receiver gets the message as input.
        # Acceptable states: processing (working), completed (done),
        # waiting_user_answer (provider showing approval prompt for the message).
        transitioned = False
        for _ in range(12):  # up to 60s
            time.sleep(5)
            receiver_status = get_terminal_status(receiver_id)
            if receiver_status in ("processing", "completed", "waiting_user_answer"):
                transitioned = True
                break
        assert transitioned, (
            f"Receiver should have transitioned from IDLE after inbox delivery "
            f"within 60s, got: {receiver_status}"
        )

    finally:
        if sender_id and actual_session:
            cleanup_terminal(sender_id, actual_session)
        if receiver_id and actual_session:
            # Receiver is in the same session, just exit it
            try:
                requests.post(f"{API_BASE_URL}/terminals/{receiver_id}/exit")
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Codex provider
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestCodexSendMessage:
    """E2E send_message tests for the Codex provider."""

    def test_send_message_to_inbox(self, require_codex):
        """Send a message to another Codex terminal's inbox and verify delivery."""
        _run_send_message_test(provider="codex", agent_profile="developer")


# ---------------------------------------------------------------------------
# Claude Code provider
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestClaudeCodeSendMessage:
    """E2E send_message tests for the Claude Code provider."""

    def test_send_message_to_inbox(self, require_claude):
        """Send a message to another Claude Code terminal's inbox and verify delivery."""
        _run_send_message_test(provider="claude_code", agent_profile="developer")


# ---------------------------------------------------------------------------
# Kiro CLI provider
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestKiroCliSendMessage:
    """E2E send_message tests for the Kiro CLI provider."""

    def test_send_message_to_inbox(self, require_kiro):
        """Send a message to another Kiro CLI terminal's inbox and verify delivery."""
        _run_send_message_test(provider="kiro_cli", agent_profile="developer")


# ---------------------------------------------------------------------------
# Kimi CLI provider
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestKimiCliSendMessage:
    """E2E send_message tests for the Kimi CLI provider."""

    def test_send_message_to_inbox(self, require_kimi):
        """Send a message to another Kimi CLI terminal's inbox and verify delivery."""
        _run_send_message_test(provider="kimi_cli", agent_profile="developer")


# ---------------------------------------------------------------------------
# Copilot CLI provider
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestCopilotCliSendMessage:
    """E2E send_message tests for the Copilot CLI provider."""

    def test_send_message_to_inbox(self, require_copilot):
        """Send a message to another Copilot CLI terminal's inbox and verify delivery."""
        _run_send_message_test(provider="copilot_cli", agent_profile="developer")


# ---------------------------------------------------------------------------
# Cursor CLI provider
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestCursorCliSendMessage:
    """E2E send_message tests for the Cursor CLI provider.

    Requires the ``agent`` (or legacy ``cursor-agent``) binary on PATH.
    Skip otherwise via the ``require_cursor`` fixture.
    """

    def test_send_message_to_inbox(self, require_cursor):
        """Send a message to another Cursor CLI terminal's inbox and verify delivery."""
        _run_send_message_test(provider="cursor_cli", agent_profile="developer")


# ---------------------------------------------------------------------------
# Antigravity CLI provider
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestAntigravityCliSendMessage:
    """E2E send_message tests for the Antigravity CLI provider."""

    def test_send_message_to_inbox(self, require_antigravity):
        """Send a message to another Antigravity CLI terminal's inbox and verify delivery."""
        _run_send_message_test(provider="antigravity_cli", agent_profile="developer")


@pytest.mark.e2e
class TestOmpSendMessage:
    def test_send_message_to_inbox(self, require_omp):
        _run_send_message_test(provider="omp", agent_profile="developer")


# ---------------------------------------------------------------------------
# Grok Build CLI provider
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestGrokCliSendMessage:
    """E2E inbox delivery test for the official xAI Grok Build CLI."""

    def test_send_message_to_inbox(self, require_grok):
        """Deliver an inbox message to an idle Grok terminal and process it."""
        _run_send_message_test(provider="grok_cli", agent_profile="developer")


@pytest.mark.e2e
class TestMiniMaxCodeSendMessage:
    """E2E inbox delivery test for MiniMax Code."""

    def test_send_message_to_inbox(self, require_minimax_code):
        _run_send_message_test(provider="mcode", agent_profile="developer")


# ---------------------------------------------------------------------------
# Qwen Code provider
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestQwenCliSendMessage:
    """E2E send_message tests for the Qwen Code provider."""

    def test_send_message_to_inbox(self, require_qwen_cli):
        """Send a message to another Qwen Code terminal's inbox and verify delivery."""
        _run_send_message_test(provider="qwen_cli", agent_profile="developer")


# ---------------------------------------------------------------------------
# Mistral Vibe provider
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestVibeSendMessage:
    """E2E inbox delivery test for Mistral Vibe."""

    def test_send_message_to_inbox(self, require_vibe):
        """Deliver an inbox message to an idle Vibe terminal and process it."""
        _run_send_message_test(provider="vibe", agent_profile="developer")
