"""End-to-end provider lifecycle tests (assign worker simulation).

Uses the real agent profiles from examples/basics/assign/:
- data_analyst: receives a dataset, performs statistical analysis
- report_generator: creates report templates

Tests the worker side of the assign flow — validates that each provider can:
1. Create worker terminal with data_analyst/report_generator profile
2. Reach IDLE state (CLI tool initialized)
3. Receive a task message via the API
4. Process the task and reach COMPLETED
5. Return extractable output with analysis/report content

Also tests the assign round-trip with callback:
1. Create supervisor (idle) + worker terminals
2. Worker completes task
3. Worker result sent to supervisor's inbox (simulates send_message callback)
4. Verify inbox message delivered to supervisor (status=delivered)
5. Verify supervisor processes the callback message

NOTE: These tests do NOT test a supervisor agent calling the assign() MCP tool.
For real supervisor→worker delegation tests, see test_supervisor_orchestration.py.

Requires:
- Running CAO server
- Authenticated CLI tools (codex, claude, kiro-cli, copilot)
- tmux
- Agent profiles installed: data_analyst, report_generator
  (install with: cao install examples/basics/assign/data_analyst.md)

Run:
    uv run pytest -m e2e test/e2e/test_assign.py -v
    uv run pytest -m e2e test/e2e/test_assign.py -v -k codex
    uv run pytest -m e2e test/e2e/test_assign.py -v -k claude_code
    uv run pytest -m e2e test/e2e/test_assign.py -v -k kiro_cli
    uv run pytest -m e2e test/e2e/test_assign.py -v -k copilot
"""

import time
import uuid
from test.e2e.conftest import (
    cleanup_terminal,
    create_terminal,
    extract_output,
    get_terminal_status,
    wait_for_status,
)

import pytest
import requests

from cli_agent_orchestrator.constants import API_BASE_URL

# ---------------------------------------------------------------------------
# Helpers for inbox verification
# ---------------------------------------------------------------------------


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


COMPLETION_TIMEOUT = 180

# Task message matching the examples/basics/assign/ workflow.
# The data_analyst profile expects: dataset values, metrics to calculate,
# and a callback terminal ID. We omit the send_message callback here
# to avoid MCP tool invocation side effects during testing.
# The send_message callback is validated separately in test_send_message.py.
DATA_ANALYST_TASK = (
    "Analyze Dataset A: [1, 2, 3, 4, 5]. "
    "Calculate mean, median, and standard deviation. "
    "Present your analysis results directly."
)

DATA_ANALYST_KEYWORDS = ["mean", "median", "standard deviation", "3.0", "1.41", "dataset"]

REPORT_GENERATOR_TASK = (
    "Create a report template for data analysis with sections for: "
    "Summary of 3 datasets, Statistical analysis results, Conclusions."
)

REPORT_GENERATOR_KEYWORDS = ["summary", "analysis", "conclusion", "template", "dataset", "report"]


def _run_assign_test(provider: str, agent_profile: str, task_message: str, content_keywords: list):
    """Core assign test: create worker terminal, send task, verify completion.

    Unlike handoff, assign is non-blocking. This test validates the worker
    side of the flow: the worker receives a task, completes it, and the
    output can be extracted.
    """
    session_suffix = uuid.uuid4().hex[:6]
    session_name = f"e2e-assign-{provider}-{session_suffix}"
    terminal_id = None
    actual_session = None

    try:
        # Step 1: Create worker terminal (simulates what _assign_impl does)
        terminal_id, actual_session = create_terminal(provider, agent_profile, session_name)
        assert terminal_id, "Terminal ID should not be empty"

        # Step 2: Wait for ready (idle or completed).
        # Providers with initial prompts reach 'completed' after processing
        # the system prompt; others reach 'idle'.
        start = time.time()
        while time.time() - start < 90.0:
            s = get_terminal_status(terminal_id)
            if s in ("idle", "completed"):
                break
            if s == "error":
                break
            time.sleep(3)
        assert s in (
            "idle",
            "completed",
        ), f"Worker terminal did not become ready within 90s (provider={provider})"
        time.sleep(2)

        # Step 3: Send task to worker
        resp = requests.post(
            f"{API_BASE_URL}/terminals/{terminal_id}/input",
            params={"message": task_message},
        )
        assert resp.status_code == 200, f"Send message failed: {resp.status_code}"

        # Step 4: Poll for COMPLETED with stabilization.
        # Some providers report premature COMPLETED between the initial text
        # response and MCP tool execution. After detecting COMPLETED, wait
        # briefly and re-verify to catch this case.
        assert wait_for_status(
            terminal_id, "completed", timeout=COMPLETION_TIMEOUT
        ), f"Worker did not reach COMPLETED within {COMPLETION_TIMEOUT}s (provider={provider})"

        # Stabilization: re-check after short delay to catch premature COMPLETED.
        # If the provider went back to PROCESSING, wait for COMPLETED again.
        time.sleep(5)
        recheck_status = get_terminal_status(terminal_id)
        if recheck_status != "completed":
            assert wait_for_status(terminal_id, "completed", timeout=COMPLETION_TIMEOUT), (
                f"Worker did not re-reach COMPLETED within {COMPLETION_TIMEOUT}s "
                f"(provider={provider}), status after stabilization: {recheck_status}"
            )

        # Step 5: Validate output.
        output = extract_output(terminal_id)
        assert len(output.strip()) > 0, "Output should not be empty"

        # No TUI chrome leaking
        assert "? for shortcuts" not in output, "TUI footer leaked into output"
        assert "context left" not in output, "TUI status bar leaked into output"

        output_lower = output.lower()
        matched = [kw for kw in content_keywords if kw.lower() in output_lower]
        assert (
            matched
        ), f"Expected at least one of {content_keywords} in output, got: {output[:300]}"

    finally:
        if terminal_id and actual_session:
            cleanup_terminal(terminal_id, actual_session)


def _create_terminal_in_session(session_name: str, provider: str, agent_profile: str):
    """Create a terminal in an existing session."""
    resp = requests.post(
        f"{API_BASE_URL}/sessions/{session_name}/terminals:operator",
        params={"provider": provider, "agent_profile": agent_profile},
    )
    assert resp.status_code in (
        200,
        201,
    ), f"Terminal creation in session failed: {resp.status_code} {resp.text}"
    return resp.json()["id"]


def _run_assign_with_callback_test(provider: str):
    """Test the full assign round-trip: worker completes → sends result → supervisor receives.

    This tests the inbox delivery pipeline that is critical for the assign flow:
    1. Create supervisor terminal (stays IDLE)
    2. Create worker terminal, send it a data analysis task
    3. Worker completes the task
    4. Simulate worker callback: send worker's output to supervisor's inbox
    5. Verify message is DELIVERED to supervisor (not stuck as PENDING)
    6. Verify supervisor processes the callback (status transitions from IDLE)
    """
    session_suffix = uuid.uuid4().hex[:6]
    session_name = f"e2e-assign-cb-{provider}-{session_suffix}"
    supervisor_id = None
    worker_id = None
    actual_session = None

    try:
        # Step 1: Create supervisor terminal (will stay idle, waiting for callback)
        supervisor_id, actual_session = create_terminal(provider, "developer", session_name)
        assert supervisor_id, "Supervisor terminal ID should not be empty"

        # Step 2: Wait for supervisor to be IDLE
        start = time.time()
        while time.time() - start < 90.0:
            s = get_terminal_status(supervisor_id)
            if s in ("idle", "completed"):
                break
            if s == "error":
                break
            time.sleep(3)
        assert s in (
            "idle",
            "completed",
        ), f"Supervisor terminal did not become ready within 90s (provider={provider})"

        # Step 3: Create worker terminal in same session
        worker_id = _create_terminal_in_session(actual_session, provider, "data_analyst")
        assert worker_id, "Worker terminal ID should not be empty"

        # Wait for worker to be ready
        start = time.time()
        while time.time() - start < 90.0:
            s = get_terminal_status(worker_id)
            if s in ("idle", "completed"):
                break
            if s == "error":
                break
            time.sleep(3)
        assert s in (
            "idle",
            "completed",
        ), f"Worker terminal did not become ready within 90s (provider={provider})"
        time.sleep(2)

        # Step 4: Send task to worker
        resp = requests.post(
            f"{API_BASE_URL}/terminals/{worker_id}/input",
            params={"message": DATA_ANALYST_TASK},
        )
        assert resp.status_code == 200, f"Send task to worker failed: {resp.status_code}"

        # Step 5: Wait for worker to complete
        assert wait_for_status(
            worker_id, "completed", timeout=COMPLETION_TIMEOUT
        ), f"Worker did not reach COMPLETED within {COMPLETION_TIMEOUT}s (provider={provider})"
        time.sleep(5)
        recheck = get_terminal_status(worker_id)
        if recheck != "completed":
            assert wait_for_status(worker_id, "completed", timeout=COMPLETION_TIMEOUT)

        # Step 6: Extract worker output and send it to supervisor's inbox
        # (simulates the worker calling send_message MCP tool).
        # Some providers' TUIs may still be showing notification spinners
        # after COMPLETED; retry extraction to wait for spinners to clear.
        worker_output = ""
        for extraction_attempt in range(4):
            try:
                worker_output = extract_output(worker_id)
                if len(worker_output.strip()) > 0:
                    break
            except (AssertionError, Exception):
                pass
            time.sleep(10)
        assert len(worker_output.strip()) > 0, "Worker output should not be empty"

        callback_message = f"Results from data_analyst ({worker_id}):\n{worker_output}"
        result = _send_inbox_message(worker_id, supervisor_id, callback_message)
        assert result.get("message_id"), "Callback message should have an ID"

        # Step 7: Verify message is DELIVERED to supervisor (not stuck PENDING).
        # This is the critical assertion — it proves the inbox delivery pipeline
        # works for this provider. Poll for up to 120s.
        delivered = False
        for _ in range(24):  # 24 * 5s = 120s
            time.sleep(5)
            messages = _get_inbox_messages(supervisor_id, status_filter="delivered")
            if any(m.get("sender_id") == worker_id for m in messages):
                delivered = True
                break
        assert delivered, (
            f"Callback message should have been delivered to supervisor within 120s. "
            f"All inbox messages: {_get_inbox_messages(supervisor_id)}"
        )

        # Step 8: Verify supervisor processed the callback (transitioned from IDLE)
        transitioned = False
        for _ in range(12):  # up to 60s
            time.sleep(5)
            sup_status = get_terminal_status(supervisor_id)
            if sup_status in ("processing", "completed"):
                transitioned = True
                break
        assert transitioned, (
            f"Supervisor should have transitioned after receiving callback, " f"got: {sup_status}"
        )

    finally:
        if actual_session:
            # Clean up all terminals
            for tid in [supervisor_id, worker_id]:
                if tid:
                    try:
                        requests.post(f"{API_BASE_URL}/terminals/{tid}/exit")
                    except Exception:
                        pass
            time.sleep(2)
            try:
                requests.delete(f"{API_BASE_URL}/sessions/{actual_session}")
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Codex provider
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestCodexAssign:
    """E2E assign tests for the Codex provider using examples/basics/assign/ profiles."""

    def test_assign_data_analyst(self, require_codex):
        """Codex data_analyst receives dataset, performs statistical analysis."""
        _run_assign_test(
            provider="codex",
            agent_profile="data_analyst",
            task_message=DATA_ANALYST_TASK,
            content_keywords=DATA_ANALYST_KEYWORDS,
        )

    def test_assign_report_generator(self, require_codex):
        """Codex report_generator creates a report template."""
        _run_assign_test(
            provider="codex",
            agent_profile="report_generator",
            task_message=REPORT_GENERATOR_TASK,
            content_keywords=REPORT_GENERATOR_KEYWORDS,
        )

    def test_assign_with_callback(self, require_codex):
        """Codex full round-trip: worker completes → sends result → supervisor receives."""
        _run_assign_with_callback_test(provider="codex")


# ---------------------------------------------------------------------------
# Claude Code provider
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestClaudeCodeAssign:
    """E2E assign tests for the Claude Code provider using examples/basics/assign/ profiles."""

    def test_assign_data_analyst(self, require_claude):
        """Claude Code data_analyst receives dataset, performs statistical analysis."""
        _run_assign_test(
            provider="claude_code",
            agent_profile="data_analyst",
            task_message=DATA_ANALYST_TASK,
            content_keywords=DATA_ANALYST_KEYWORDS,
        )

    def test_assign_report_generator(self, require_claude):
        """Claude Code report_generator creates a report template."""
        _run_assign_test(
            provider="claude_code",
            agent_profile="report_generator",
            task_message=REPORT_GENERATOR_TASK,
            content_keywords=REPORT_GENERATOR_KEYWORDS,
        )

    def test_assign_with_callback(self, require_claude):
        """Claude Code full round-trip: worker completes → sends result → supervisor receives."""
        _run_assign_with_callback_test(provider="claude_code")


# ---------------------------------------------------------------------------
# Kiro CLI provider
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestKiroCliAssign:
    """E2E assign tests for the Kiro CLI provider using examples/basics/assign/ profiles."""

    def test_assign_data_analyst(self, require_kiro):
        """Kiro CLI data_analyst receives dataset, performs statistical analysis."""
        _run_assign_test(
            provider="kiro_cli",
            agent_profile="data_analyst",
            task_message=DATA_ANALYST_TASK,
            content_keywords=DATA_ANALYST_KEYWORDS,
        )

    def test_assign_report_generator(self, require_kiro):
        """Kiro CLI report_generator creates a report template."""
        _run_assign_test(
            provider="kiro_cli",
            agent_profile="report_generator",
            task_message=REPORT_GENERATOR_TASK,
            content_keywords=REPORT_GENERATOR_KEYWORDS,
        )

    def test_assign_with_callback(self, require_kiro):
        """Kiro CLI full round-trip: worker completes → sends result → supervisor receives."""
        _run_assign_with_callback_test(provider="kiro_cli")


# ---------------------------------------------------------------------------
# Kimi CLI provider
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestKimiCliAssign:
    """E2E assign tests for the Kimi CLI provider using examples/basics/assign/ profiles."""

    def test_assign_data_analyst(self, require_kimi):
        """Kimi CLI data_analyst receives dataset, performs statistical analysis."""
        _run_assign_test(
            provider="kimi_cli",
            agent_profile="data_analyst",
            task_message=DATA_ANALYST_TASK,
            content_keywords=DATA_ANALYST_KEYWORDS,
        )

    def test_assign_report_generator(self, require_kimi):
        """Kimi CLI report_generator creates a report template."""
        _run_assign_test(
            provider="kimi_cli",
            agent_profile="report_generator",
            task_message=REPORT_GENERATOR_TASK,
            content_keywords=REPORT_GENERATOR_KEYWORDS,
        )

    def test_assign_with_callback(self, require_kimi):
        """Kimi CLI full round-trip: worker completes → sends result → supervisor receives."""
        _run_assign_with_callback_test(provider="kimi_cli")


# ---------------------------------------------------------------------------
# Copilot CLI provider
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestCopilotCliAssign:
    """E2E assign tests for the Copilot CLI provider using examples/basics/assign/ profiles."""

    def test_assign_data_analyst(self, require_copilot):
        """Copilot CLI data_analyst receives dataset, performs statistical analysis."""
        _run_assign_test(
            provider="copilot_cli",
            agent_profile="data_analyst",
            task_message=DATA_ANALYST_TASK,
            content_keywords=DATA_ANALYST_KEYWORDS,
        )

    def test_assign_report_generator(self, require_copilot):
        """Copilot CLI report_generator creates a report template."""
        _run_assign_test(
            provider="copilot_cli",
            agent_profile="report_generator",
            task_message=REPORT_GENERATOR_TASK,
            content_keywords=REPORT_GENERATOR_KEYWORDS,
        )

    def test_assign_with_callback(self, require_copilot):
        """Copilot CLI full round-trip: worker completes → sends result → supervisor receives."""
        _run_assign_with_callback_test(provider="copilot_cli")


# ---------------------------------------------------------------------------
# OpenCode CLI provider
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestOpenCodeCliAssign:
    """E2E assign tests for the OpenCode CLI provider using examples/basics/assign/ profiles.

    Requires:
    - opencode binary on PATH (skip otherwise via require_opencode fixture)
    - Running CAO server
    - Agent profiles installed for opencode_cli:
        cao install examples/basics/assign/data_analyst.md --provider opencode_cli
        cao install examples/basics/assign/report_generator.md --provider opencode_cli
        cao install developer --provider opencode_cli  # for callback test

    This test class is the authoritative live smoke test for Phase 3 of the
    OpenCode provider integration (the Phase 3 smoke test was deferred here
    by the reviewer's contingent ruling).  If any test reveals a Phase 3
    regression (command composition, env propagation, polling-loop interaction),
    the underlying provider/install code is fixed before Phase 4 closes.

    Run:
        uv run pytest -m e2e test/e2e/test_assign.py -k opencode -v
    """

    def test_assign_data_analyst(self, require_opencode):
        """OpenCode data_analyst receives dataset, performs statistical analysis."""
        _run_assign_test(
            provider="opencode_cli",
            agent_profile="data_analyst",
            task_message=DATA_ANALYST_TASK,
            content_keywords=DATA_ANALYST_KEYWORDS,
        )

    def test_assign_report_generator(self, require_opencode):
        """OpenCode report_generator creates a report template."""
        _run_assign_test(
            provider="opencode_cli",
            agent_profile="report_generator",
            task_message=REPORT_GENERATOR_TASK,
            content_keywords=REPORT_GENERATOR_KEYWORDS,
        )

    def test_assign_with_callback(self, require_opencode):
        """OpenCode full round-trip: worker completes → sends result → supervisor receives.

        Validates all four orchestration modes in a single flow:
        - assign (non-blocking): supervisor terminal created and stays IDLE
        - send_message (inbox delivery): worker pushes result to supervisor inbox
        - status transitions: IDLE → PROCESSING → COMPLETED across concurrent terminals
        - handoff (blocking): inbox delivery triggers supervisor state transition
        """
        _run_assign_with_callback_test(provider="opencode_cli")


# ---------------------------------------------------------------------------
# Cursor CLI provider
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestCursorCliAssign:
    """E2E assign tests for the Cursor CLI provider using examples/basics/assign/ profiles.

    Requires:
    - ``agent`` (or legacy ``cursor-agent``) binary on PATH (skip otherwise
      via ``require_cursor`` fixture).
    - Running CAO server.
    - Agent profiles installed for cursor_cli::

        cao install examples/basics/assign/data_analyst.md --provider cursor_cli
        cao install examples/basics/assign/report_generator.md --provider cursor_cli
        cao install developer --provider cursor_cli  # for callback test

    Run::

        uv run pytest -m e2e test/e2e/test_assign.py -k cursor -v
    """

    def test_assign_data_analyst(self, require_cursor):
        """Cursor CLI data_analyst receives dataset, performs statistical analysis."""
        _run_assign_test(
            provider="cursor_cli",
            agent_profile="data_analyst",
            task_message=DATA_ANALYST_TASK,
            content_keywords=DATA_ANALYST_KEYWORDS,
        )

    def test_assign_report_generator(self, require_cursor):
        """Cursor CLI report_generator creates a report template."""
        _run_assign_test(
            provider="cursor_cli",
            agent_profile="report_generator",
            task_message=REPORT_GENERATOR_TASK,
            content_keywords=REPORT_GENERATOR_KEYWORDS,
        )

    def test_assign_with_callback(self, require_cursor):
        """Cursor CLI full round-trip: worker completes → sends result → supervisor receives.

        Validates all four orchestration modes in a single flow:
        - assign (non-blocking): supervisor terminal created and stays IDLE
        - send_message (inbox delivery): worker pushes result to supervisor inbox
        - status transitions: IDLE → PROCESSING → COMPLETED across concurrent terminals
        - handoff (blocking): inbox delivery triggers supervisor state transition
        """
        _run_assign_with_callback_test(provider="cursor_cli")


# ---------------------------------------------------------------------------
# Antigravity CLI provider
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestAntigravityCliAssign:
    """E2E assign tests for the Antigravity CLI provider using examples/basics/assign/ profiles.

    Requires:
    - ``agy`` binary on PATH (skip otherwise via ``require_antigravity`` fixture).
    - Running CAO server.
    - Agent profiles installed for antigravity_cli::

        cao install examples/basics/assign/data_analyst.md --provider antigravity_cli
        cao install examples/basics/assign/report_generator.md --provider antigravity_cli
        cao install developer --provider antigravity_cli  # for callback test

    Run::

        uv run pytest -m e2e test/e2e/test_assign.py -k Antigravity -v
    """

    def test_assign_data_analyst(self, require_antigravity):
        """Antigravity CLI data_analyst receives dataset, performs statistical analysis.

        Like Gemini CLI, agy's data_analyst profile tends to call send_message
        rather than print raw results, so we accept the broader orchestration
        keywords in addition to the statistical ones.
        """
        _run_assign_test(
            provider="antigravity_cli",
            agent_profile="data_analyst",
            task_message=DATA_ANALYST_TASK,
            content_keywords=DATA_ANALYST_KEYWORDS
            + [
                "analysis",
                "send_message",
                "CAO_TERMINAL_ID",
            ],
        )

    def test_assign_report_generator(self, require_antigravity):
        """Antigravity CLI report_generator creates a report template."""
        _run_assign_test(
            provider="antigravity_cli",
            agent_profile="report_generator",
            task_message=REPORT_GENERATOR_TASK,
            content_keywords=REPORT_GENERATOR_KEYWORDS,
        )

    def test_assign_with_callback(self, require_antigravity):
        """Antigravity CLI full round-trip: worker completes → sends result → supervisor receives."""
        _run_assign_with_callback_test(provider="antigravity_cli")


@pytest.mark.e2e
class TestOmpAssign:
    """OMP workers use the CAO MCP extension for assign and callbacks."""

    def test_assign_data_analyst(self, require_omp):
        _run_assign_test(
            provider="omp",
            agent_profile="data_analyst",
            task_message=DATA_ANALYST_TASK,
            content_keywords=DATA_ANALYST_KEYWORDS
            + ["analysis", "send_message", "CAO_TERMINAL_ID"],
        )

    def test_assign_report_generator(self, require_omp):
        _run_assign_test(
            provider="omp",
            agent_profile="report_generator",
            task_message=REPORT_GENERATOR_TASK,
            content_keywords=REPORT_GENERATOR_KEYWORDS,
        )

    def test_assign_with_callback(self, require_omp):
        _run_assign_with_callback_test(provider="omp")


# ---------------------------------------------------------------------------
# Grok Build CLI provider
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestGrokCliAssign:
    """E2E assign tests for Grok using the examples/basics/assign profiles."""

    def test_assign_data_analyst(self, require_grok):
        """Grok honors the data_analyst profile and analyzes the dataset."""
        _run_assign_test(
            provider="grok_cli",
            agent_profile="data_analyst",
            task_message=DATA_ANALYST_TASK,
            content_keywords=DATA_ANALYST_KEYWORDS,
        )

    def test_assign_report_generator(self, require_grok):
        """Grok honors the report_generator profile and emits report sections."""
        _run_assign_test(
            provider="grok_cli",
            agent_profile="report_generator",
            task_message=REPORT_GENERATOR_TASK,
            content_keywords=REPORT_GENERATOR_KEYWORDS,
        )

    def test_assign_with_callback(self, require_grok):
        """A Grok worker sends its result back to the supervisor inbox."""
        _run_assign_with_callback_test(provider="grok_cli")


@pytest.mark.e2e
class TestMiniMaxCodeAssign:
    """E2E assign tests for MiniMax Code using the examples/basics/assign profiles."""

    def test_assign_data_analyst(self, require_minimax_code):
        _run_assign_test(
            provider="mcode",
            agent_profile="data_analyst",
            task_message=DATA_ANALYST_TASK,
            content_keywords=DATA_ANALYST_KEYWORDS,
        )

    def test_assign_report_generator(self, require_minimax_code):
        _run_assign_test(
            provider="mcode",
            agent_profile="report_generator",
            task_message=REPORT_GENERATOR_TASK,
            content_keywords=REPORT_GENERATOR_KEYWORDS,
        )

    def test_assign_with_callback(self, require_minimax_code):
        _run_assign_with_callback_test(provider="mcode")


# ---------------------------------------------------------------------------
# Qwen Code provider
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestQwenCliAssign:
    """E2E assign tests for the Qwen Code provider using examples/basics/assign/ profiles.

    Requires:
    - ``qwen`` binary on PATH (skip otherwise via ``require_qwen_cli`` fixture).
    - Running CAO server.
    - Agent profiles installed for qwen_cli::

        cao install examples/basics/assign/data_analyst.md --provider qwen_cli
        cao install examples/basics/assign/report_generator.md --provider qwen_cli
        cao install developer --provider qwen_cli  # for callback test

    Run::

        uv run pytest -m e2e test/e2e/test_assign.py -k Qwen -v
    """

    def test_assign_data_analyst(self, require_qwen_cli):
        """Qwen Code data_analyst receives dataset, performs statistical analysis.

        Like Gemini CLI, qwen's data_analyst profile tends to call send_message
        rather than print raw results, so we accept the broader orchestration
        keywords in addition to the statistical ones.
        """
        _run_assign_test(
            provider="qwen_cli",
            agent_profile="data_analyst",
            task_message=DATA_ANALYST_TASK,
            content_keywords=DATA_ANALYST_KEYWORDS
            + [
                "analysis",
                "send_message",
                "CAO_TERMINAL_ID",
            ],
        )

    def test_assign_report_generator(self, require_qwen_cli):
        """Qwen Code report_generator creates a report template."""
        _run_assign_test(
            provider="qwen_cli",
            agent_profile="report_generator",
            task_message=REPORT_GENERATOR_TASK,
            content_keywords=REPORT_GENERATOR_KEYWORDS,
        )

    def test_assign_with_callback(self, require_qwen_cli):
        """Qwen Code full round-trip: worker completes → sends result → supervisor receives."""
        _run_assign_with_callback_test(provider="qwen_cli")


# ---------------------------------------------------------------------------
# Mistral Vibe provider
# ---------------------------------------------------------------------------


@pytest.mark.e2e
class TestVibeAssign:
    """E2E assign tests for Mistral Vibe using the examples/basics/assign profiles."""

    def test_assign_data_analyst(self, require_vibe):
        """A Vibe data_analyst analyzes the dataset."""
        _run_assign_test(
            provider="vibe",
            agent_profile="data_analyst",
            task_message=DATA_ANALYST_TASK,
            content_keywords=DATA_ANALYST_KEYWORDS,
        )

    def test_assign_report_generator(self, require_vibe):
        """A Vibe report_generator emits the report sections."""
        _run_assign_test(
            provider="vibe",
            agent_profile="report_generator",
            task_message=REPORT_GENERATOR_TASK,
            content_keywords=REPORT_GENERATOR_KEYWORDS,
        )

    def test_assign_with_callback(self, require_vibe):
        """A Vibe worker sends its result back to the supervisor inbox."""
        _run_assign_with_callback_test(provider="vibe")
