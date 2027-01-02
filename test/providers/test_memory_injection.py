"""Tests for memory injection into provider first messages (U3 + U8.4).

Tests verify that <cao-memory> block is correctly injected into the first user
message sent to each terminal, and that no provider-specific files are mutated.
"""

import asyncio
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from hypothesis import assume, given
from hypothesis import strategies as st

from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.models.provider import ProviderType
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.services import memory_briefing, terminal_service
from cli_agent_orchestrator.services.memory_service import MemoryService
from cli_agent_orchestrator.services.terminal_service import (
    _COMMON_TOP_LEVEL_DIRS,
    _is_cli_command_input,
    _memory_injected_terminals,
    _memory_start_prompt,
    exit_terminal_cli,
    inject_memory_context,
    send_input,
)
from cli_agent_orchestrator.utils.orchestration import STRUCTURED_PROMPT_PROVIDERS

pytestmark = pytest.mark.usefixtures("isolated_memory_db")

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

SAMPLE_MEMORY_CONTEXT = (
    "<cao-memory>\n"
    "## Context from CAO Memory\n"
    "- [project] deploy-pipeline: Uses GitHub Actions with OIDC auth\n"
    "- [global] prefer-pytest: Always use pytest\n"
    "</cao-memory>"
)

ORIGINAL_MESSAGE = "Implement the login endpoint using OAuth2."


# ===========================================================================
# U8.4 — Provider Injection Tests
# ===========================================================================


class TestInjectMemoryContextFunction:
    """U3: Tests for the real inject_memory_context() in terminal_service.py."""

    def setup_method(self):
        """Clear injection tracking set before each test."""
        _memory_injected_terminals.clear()

    @patch("cli_agent_orchestrator.services.terminal_service.MemoryService")
    def test_first_message_gets_memory_injected(self, mock_svc_cls):
        """First message should have <cao-memory> block prepended."""
        mock_svc_cls.return_value.get_curated_memory_context.return_value = SAMPLE_MEMORY_CONTEXT

        result = inject_memory_context(ORIGINAL_MESSAGE, "term-001")

        assert "<cao-memory>" in result
        assert "</cao-memory>" in result
        assert ORIGINAL_MESSAGE in result
        assert result.index("<cao-memory>") < result.index(ORIGINAL_MESSAGE)

    @patch("cli_agent_orchestrator.services.terminal_service.MemoryService")
    def test_second_message_not_injected(self, mock_svc_cls):
        """Second message to same terminal should NOT get memory injection."""
        mock_svc_cls.return_value.get_curated_memory_context.return_value = SAMPLE_MEMORY_CONTEXT

        # First call — injects
        inject_memory_context(ORIGINAL_MESSAGE, "term-002")
        # Second call — should return original message unchanged
        result = inject_memory_context("Second message", "term-002")

        assert "<cao-memory>" not in result
        assert result == "Second message"

    @patch("cli_agent_orchestrator.services.terminal_service.MemoryService")
    def test_no_injection_when_no_memories(self, mock_svc_cls):
        """When no memories exist, message should be returned unchanged."""
        mock_svc_cls.return_value.get_curated_memory_context.return_value = ""

        result = inject_memory_context(ORIGINAL_MESSAGE, "term-003")

        assert "<cao-memory>" not in result
        assert result == ORIGINAL_MESSAGE

    def test_already_injected_returns_original(self):
        """If terminal already in tracking set, message should be returned unchanged."""
        _memory_injected_terminals.add("term-already")

        result = inject_memory_context(ORIGINAL_MESSAGE, "term-already")

        assert result == ORIGINAL_MESSAGE
        assert "<cao-memory>" not in result

    @patch("cli_agent_orchestrator.services.terminal_service.MemoryService")
    def test_injection_failure_returns_original(self, mock_svc_cls):
        """If MemoryService raises, original message should be returned."""
        mock_svc_cls.return_value.get_curated_memory_context.side_effect = RuntimeError("DB error")

        result = inject_memory_context(ORIGINAL_MESSAGE, "term-004")

        assert result == ORIGINAL_MESSAGE
        # Terminal is still marked as injected (won't retry)
        assert "term-004" in _memory_injected_terminals

    @patch("cli_agent_orchestrator.services.terminal_service.MemoryService")
    def test_different_terminals_both_get_injection(self, mock_svc_cls):
        """Different terminals should each get their own injection."""
        mock_svc_cls.return_value.get_curated_memory_context.return_value = SAMPLE_MEMORY_CONTEXT

        r1 = inject_memory_context("Message A", "term-A")
        r2 = inject_memory_context("Message B", "term-B")

        assert "<cao-memory>" in r1
        assert "<cao-memory>" in r2

    def test_cleanup_removes_terminal_from_tracking(self):
        """After cleanup, terminal should be eligible for injection again."""
        _memory_injected_terminals.add("term-cleanup")
        assert "term-cleanup" in _memory_injected_terminals

        _memory_injected_terminals.discard("term-cleanup")
        assert "term-cleanup" not in _memory_injected_terminals


class TestInteractiveStartPrompt:
    """Interactive prompt providers use the launch-time memory seam."""

    def setup_method(self):
        _memory_injected_terminals.clear()

    @patch(
        "cli_agent_orchestrator.services.settings_service.is_memory_enabled",
        return_value=False,
    )
    @patch("cli_agent_orchestrator.services.terminal_service.memory_context_for_terminal")
    def test_kill_switch_skips_start_memory(self, mock_context, _mock_enabled):
        assert _memory_start_prompt("skills", "term-off") == "skills"
        mock_context.assert_not_called()
        assert "term-off" not in _memory_injected_terminals

    @patch("cli_agent_orchestrator.services.terminal_service.MemoryService")
    @patch("cli_agent_orchestrator.services.terminal_service.memory_context_for_terminal")
    def test_context_manager_preserves_task_aware_first_message(
        self, mock_context, mock_service_cls
    ):
        mock_service = mock_service_cls.return_value
        mock_service._get_terminal_context.return_value = {"session_name": "cao-session"}
        mock_service._find_context_manager_terminal.return_value = {"id": "manager"}

        assert _memory_start_prompt("skills", "term-curated") == "skills"
        mock_context.assert_not_called()
        assert "term-curated" not in _memory_injected_terminals


class TestClaudeCodeInjection:
    """U8.4: Claude Code first message contains <cao-memory> block."""

    def setup_method(self):
        _memory_injected_terminals.clear()

    @patch("cli_agent_orchestrator.services.terminal_service.MemoryService")
    def test_claude_code_injection(self, mock_svc_cls):
        """First message to Claude Code terminal should include <cao-memory> block."""
        mock_svc_cls.return_value.get_curated_memory_context.return_value = SAMPLE_MEMORY_CONTEXT

        injected = inject_memory_context(ORIGINAL_MESSAGE, "term-claude-001")

        assert "<cao-memory>" in injected
        assert "</cao-memory>" in injected
        assert ORIGINAL_MESSAGE in injected
        assert injected.index("<cao-memory>") < injected.index(ORIGINAL_MESSAGE)


class TestCodexInjection:
    """U8.4: Codex first message contains <cao-memory> block."""

    def setup_method(self):
        _memory_injected_terminals.clear()

    @patch("cli_agent_orchestrator.services.terminal_service.MemoryService")
    def test_codex_injection(self, mock_svc_cls):
        """First message to Codex terminal should include <cao-memory> block."""
        mock_svc_cls.return_value.get_curated_memory_context.return_value = SAMPLE_MEMORY_CONTEXT

        injected = inject_memory_context(ORIGINAL_MESSAGE, "term-codex-001")

        assert "<cao-memory>" in injected
        assert "</cao-memory>" in injected
        assert ORIGINAL_MESSAGE in injected
        assert injected.index("<cao-memory>") < injected.index(ORIGINAL_MESSAGE)


class TestKiroInjection:
    """U8.4: Kiro CLI first message contains <cao-memory> block."""

    def setup_method(self):
        _memory_injected_terminals.clear()

    @patch("cli_agent_orchestrator.services.terminal_service.MemoryService")
    def test_kiro_injection(self, mock_svc_cls):
        """First message to Kiro CLI terminal should include <cao-memory> block."""
        mock_svc_cls.return_value.get_curated_memory_context.return_value = SAMPLE_MEMORY_CONTEXT

        injected = inject_memory_context(ORIGINAL_MESSAGE, "term-kiro-001")

        assert "<cao-memory>" in injected
        assert "</cao-memory>" in injected
        assert ORIGINAL_MESSAGE in injected
        assert injected.index("<cao-memory>") < injected.index(ORIGINAL_MESSAGE)


class TestNoInjectionWhenEmpty:
    """U8.4: no memories → no <cao-memory> block."""

    def setup_method(self):
        _memory_injected_terminals.clear()

    @patch("cli_agent_orchestrator.services.terminal_service.MemoryService")
    def test_no_injection_when_empty(self, mock_svc_cls):
        """When no memories exist, no <cao-memory> block should be injected."""
        mock_svc_cls.return_value.get_curated_memory_context.return_value = ""

        injected = inject_memory_context(ORIGINAL_MESSAGE, "term-001")

        assert "<cao-memory>" not in injected
        assert injected == ORIGINAL_MESSAGE


class TestConfigFilesNotMutated:
    """U8.4: Memory injection must not mutate provider config files (SC-5)."""

    def _store_and_get_context(self, tmp_path: Path) -> str:
        """Helper: store a memory, then generate context block."""
        svc = MemoryService(base_dir=tmp_path / "memory")
        ctx = {
            "terminal_id": "term-001",
            "session_name": "test-session",
            "provider": "claude_code",
            "agent_profile": "developer",
            "cwd": str(tmp_path / "project"),
        }

        asyncio.run(
            svc.store(
                content="Test memory for injection",
                scope="global",
                memory_type="project",
                key="test-inject",
                terminal_context=ctx,
            )
        )

        svc._get_terminal_context = lambda terminal_id: ctx
        return svc.get_memory_context_for_terminal("term-001")

    def test_claude_md_not_mutated(self, tmp_path: Path):
        """CLAUDE.md must not be modified during memory context generation."""
        claude_md = tmp_path / "project" / "CLAUDE.md"
        claude_md.parent.mkdir(parents=True, exist_ok=True)
        original = "# Claude Config\nDo not touch."
        claude_md.write_text(original)

        context = self._store_and_get_context(tmp_path)

        assert "<cao-memory " in context
        assert claude_md.read_text() == original

    def test_agents_md_not_mutated(self, tmp_path: Path):
        """AGENTS.md (Kimi) must not be modified during memory context generation."""
        agents_md = tmp_path / "project" / "AGENTS.md"
        agents_md.parent.mkdir(parents=True, exist_ok=True)
        original = "# Agents Config\nDo not touch."
        agents_md.write_text(original)

        context = self._store_and_get_context(tmp_path)

        assert "<cao-memory " in context
        assert agents_md.read_text() == original

    def test_kiro_steering_not_mutated(self, tmp_path: Path):
        """.kiro/steering/*.md must not be modified during memory context generation."""
        steering_dir = tmp_path / "project" / ".kiro" / "steering"
        steering_dir.mkdir(parents=True, exist_ok=True)
        steering_md = steering_dir / "product.md"
        original = "# Steering\nDo not touch."
        steering_md.write_text(original)

        context = self._store_and_get_context(tmp_path)

        assert "<cao-memory " in context
        assert steering_md.read_text() == original


class TestMemoryContextGeneration:
    """Test the memory context block generation directly."""

    def test_context_includes_cao_memory_tags(self, tmp_path: Path):
        """Generated context should be wrapped in <cao-memory> tags."""
        svc = MemoryService(base_dir=tmp_path)
        ctx = {
            "terminal_id": "term-001",
            "session_name": "test-session",
            "provider": "claude_code",
            "agent_profile": "developer",
            "cwd": "/home/user/project",
        }

        asyncio.run(
            svc.store(
                content="Always use type hints",
                scope="global",
                memory_type="feedback",
                key="type-hints",
                terminal_context=ctx,
            )
        )

        svc._get_terminal_context = lambda terminal_id: ctx
        context = svc.get_memory_context_for_terminal("term-001")

        assert "<cao-memory " in context
        assert "</cao-memory>" in context
        assert "type-hints" in context

    def test_empty_context_when_no_memories(self, tmp_path: Path):
        """Should return empty string when no memories exist."""
        svc = MemoryService(base_dir=tmp_path)
        ctx = {
            "terminal_id": "term-001",
            "session_name": "test-session",
            "provider": "claude_code",
            "agent_profile": "developer",
            "cwd": "/home/user/project",
        }

        svc._get_terminal_context = lambda terminal_id: ctx
        context = svc.get_memory_context_for_terminal("term-001")

        assert context == ""


class TestCommandAndPromptSkipMemoryInjection:
    """Issue #2258: commands, '!' shell lines, '/exit', and waiting-prompt answers
    must pass through unchanged and hold memory injection for the next plain message."""

    def setup_method(self):
        _memory_injected_terminals.clear()
        memory_briefing._pending_blocks.clear()

    def teardown_method(self):
        _memory_injected_terminals.clear()
        memory_briefing._pending_blocks.clear()

    @pytest.mark.parametrize(
        "command",
        [
            "/clear",
            "/new",
            "/compact",
            "/compact keep only the SQL schema",
            "/help",
            "/mcp",
            "/exit",
            "/quit",
            "/my-skill",
            "/code_review",
            "/plugin:review arg1",
            "/v2.check",
            "  /clear  ",
            "\t/compact\n",
            "\n/clear\n",
            "/review\nFocus on concurrency",
        ],
    )
    @patch("cli_agent_orchestrator.services.terminal_service.MemoryService")
    def test_slash_commands_skipped_without_marking_injected(self, mock_svc_cls, command):
        """Slash commands pass through unchanged and leave memory held for the next message."""
        mock_svc_cls.return_value.get_curated_memory_context.return_value = SAMPLE_MEMORY_CONTEXT
        tid = "term-slash"

        assert inject_memory_context(command, tid) == command
        assert tid not in _memory_injected_terminals
        mock_svc_cls.assert_not_called()

        # The next ordinary message still receives the memory block.
        next_result = inject_memory_context(ORIGINAL_MESSAGE, tid)
        assert next_result == f"{SAMPLE_MEMORY_CONTEXT}\n\n{ORIGINAL_MESSAGE}"
        assert tid in _memory_injected_terminals

        # A subsequent ordinary message does not get a duplicate block.
        assert inject_memory_context("Follow-up task", tid) == "Follow-up task"

    @pytest.mark.parametrize(
        "shell_line",
        [
            "!git status",
            "! ls -la",
            "!pwd",
            "!/usr/bin/env",
            "  !echo hello  ",
            "!pytest -q\n",
            "!",
            "!echo a\necho b",
        ],
    )
    @patch("cli_agent_orchestrator.services.terminal_service.MemoryService")
    def test_bang_shell_lines_skipped_without_marking_injected(self, mock_svc_cls, shell_line):
        """'!' shell lines pass through unchanged and hold memory for the next plain message."""
        mock_svc_cls.return_value.get_curated_memory_context.return_value = SAMPLE_MEMORY_CONTEXT
        tid = "term-bang"

        assert inject_memory_context(shell_line, tid) == shell_line
        assert tid not in _memory_injected_terminals
        mock_svc_cls.assert_not_called()

        next_result = inject_memory_context(ORIGINAL_MESSAGE, tid)
        assert next_result == f"{SAMPLE_MEMORY_CONTEXT}\n\n{ORIGINAL_MESSAGE}"
        assert tid in _memory_injected_terminals

    @pytest.mark.parametrize(
        "prompt",
        [
            "/usr/bin/foo",
            "/usr/bin/python3 is failing with exit code 1",
            "/etc/hosts needs an entry",
            "/tmp is full",
            "/tmp: no space left",
            "/var is almost out of disk space",
            "/opt. Check permissions there",
            "/foo: check this error",
            "/clear. Please explain what went wrong",
            "/home/user/repo/app.py:42\nPlease debug this",
            "// double-slash comment about the code",
            "/* block comment */",
            "/",
            "/ clear",
            "/123",
            "Please run /clear",
            "First line\n/clear",
            "First line\n!git status",
            "/clear\x00",
            "!ls\x00",
            "",
            "   ",
        ],
    )
    @patch("cli_agent_orchestrator.services.terminal_service.MemoryService")
    def test_non_command_inputs_still_receive_memory(self, mock_svc_cls, prompt):
        """File paths, comments, malformed slash/bang inputs, and ordinary text still get memory."""
        mock_svc_cls.return_value.get_curated_memory_context.return_value = SAMPLE_MEMORY_CONTEXT
        tid = "term-ordinary"

        result = inject_memory_context(prompt, tid)

        assert result == f"{SAMPLE_MEMORY_CONTEXT}\n\n{prompt}"
        assert tid in _memory_injected_terminals

    @patch("cli_agent_orchestrator.services.terminal_service.MemoryService")
    def test_post_restart_clear_passes_through_and_next_task_gets_memory(self, mock_svc_cls):
        """After a server restart clears in-memory tracking, /clear goes in unchanged and
        the next task receives the memory block."""
        mock_svc_cls.return_value.get_curated_memory_context.return_value = SAMPLE_MEMORY_CONTEXT
        tid = "term-restart"

        first = inject_memory_context("Initial task", tid)
        assert first == f"{SAMPLE_MEMORY_CONTEXT}\n\nInitial task"
        assert tid in _memory_injected_terminals

        # Simulate cao-server restart losing in-memory tracking.
        _memory_injected_terminals.clear()

        assert inject_memory_context("/clear", tid) == "/clear"
        assert tid not in _memory_injected_terminals

        after_clear = inject_memory_context("Next task after clear", tid)
        assert after_clear == f"{SAMPLE_MEMORY_CONTEXT}\n\nNext task after clear"
        assert tid in _memory_injected_terminals

    def test_briefing_and_frozen_memory_preserved_past_skipped_command(self):
        """Skipping a command must not consume a pending worker briefing or frozen block."""
        tid = "term-briefed"
        briefing = "<cao-memory-briefing>\n- [project] k: summary\n</cao-memory-briefing>"
        frozen = "<cao-memory>FROZEN</cao-memory>"
        memory_briefing._pending_blocks[tid] = briefing

        assert inject_memory_context("/clear", tid, frozen_memory=frozen) == "/clear"
        assert tid not in _memory_injected_terminals
        assert memory_briefing._pending_blocks[tid] == briefing

        next_result = inject_memory_context("Run task", tid, frozen_memory=frozen)
        assert next_result == f"{frozen}\n\n{briefing}\n\nRun task"
        assert tid in _memory_injected_terminals
        assert tid not in memory_briefing._pending_blocks

    def test_send_input_while_waiting_user_answer_skips_memory_and_holds_it(self, monkeypatch):
        """Answering a waiting prompt (e.g. '2') via dispatch_input/send_input sends the
        answer verbatim and holds both memory and any pending briefing for the next plain turn."""
        tid = "term-waiting"
        briefing = "<cao-memory-briefing>\n- [global] rule: test\n</cao-memory-briefing>"
        memory_briefing._pending_blocks[tid] = briefing

        sent_payloads: list[str] = []
        status_holder = {"status": TerminalStatus.WAITING_USER_ANSWER}

        mock_backend = MagicMock()
        mock_backend.send_keys.side_effect = lambda _s, _w, msg, **_kw: sent_payloads.append(msg)

        mock_provider = MagicMock()
        mock_provider.paste_enter_count = 1
        mock_provider.paste_submit_delay = 0.0
        mock_provider.assume_processing_on_dispatch = False
        mock_provider.blocks_orchestrated_input_while_waiting_user_answer = True
        mock_provider.shell_baseline = None

        monkeypatch.setattr(
            terminal_service,
            "get_terminal_metadata",
            lambda _tid: {"tmux_session": "cao-s", "tmux_window": "w0", "provider": "claude_code"},
        )
        monkeypatch.setattr(terminal_service, "terminal_input_refusal", lambda _tid, _m: None)
        monkeypatch.setattr(terminal_service, "get_backend", lambda: mock_backend)
        monkeypatch.setattr(
            terminal_service.provider_manager, "get_provider", lambda _tid: mock_provider
        )
        monkeypatch.setattr(
            terminal_service.status_monitor,
            "get_status",
            lambda _tid: status_holder["status"],
        )
        monkeypatch.setattr(terminal_service.status_monitor, "notify_input_sent", MagicMock())
        monkeypatch.setattr(terminal_service.status_monitor, "clear_rolling_buffer", MagicMock())
        monkeypatch.setattr(terminal_service.status_monitor, "output_generation", lambda _tid: 1)
        monkeypatch.setattr(terminal_service, "update_last_active", MagicMock())

        with patch("cli_agent_orchestrator.services.terminal_service.MemoryService") as mock_svc:
            mock_svc.return_value.get_curated_memory_context.return_value = SAMPLE_MEMORY_CONTEXT

            # Answer while waiting for user input: sent verbatim, memory held.
            send_input(tid, "2")
            assert sent_payloads == ["2"]
            assert tid not in _memory_injected_terminals
            assert tid in memory_briefing._pending_blocks
            mock_svc.assert_not_called()

            # Next plain message once IDLE receives both memory and pending briefing.
            status_holder["status"] = TerminalStatus.IDLE
            send_input(tid, ORIGINAL_MESSAGE)
            assert sent_payloads == [
                "2",
                f"{SAMPLE_MEMORY_CONTEXT}\n\n{briefing}\n\n{ORIGINAL_MESSAGE}",
            ]
            assert tid in _memory_injected_terminals
            assert tid not in memory_briefing._pending_blocks

    @pytest.mark.parametrize("exit_cmd", ["/exit", "/quit"])
    def test_exit_terminal_cli_skips_memory_injection(self, monkeypatch, exit_cmd):
        """CAO's own exit_terminal_cli sends /exit or /quit without prepending <cao-memory>."""
        tid = "term-exit"
        sent_payloads: list[str] = []

        mock_backend = MagicMock()
        mock_backend.send_keys.side_effect = lambda _s, _w, msg, **_kw: sent_payloads.append(msg)

        mock_provider = MagicMock()
        mock_provider.exit_cli.return_value = exit_cmd
        mock_provider.paste_enter_count = 1
        mock_provider.paste_submit_delay = 0.0
        mock_provider.assume_processing_on_dispatch = False
        mock_provider.shell_baseline = None

        monkeypatch.setattr(
            terminal_service,
            "get_terminal_metadata",
            lambda _tid: {"tmux_session": "cao-s", "tmux_window": "w0", "provider": "claude_code"},
        )
        monkeypatch.setattr(terminal_service, "terminal_input_refusal", lambda _tid, _m: None)
        monkeypatch.setattr(terminal_service, "get_backend", lambda: mock_backend)
        monkeypatch.setattr(
            terminal_service.provider_manager, "get_provider", lambda _tid: mock_provider
        )
        monkeypatch.setattr(
            terminal_service.status_monitor, "get_status", lambda _tid: TerminalStatus.IDLE
        )
        monkeypatch.setattr(terminal_service.status_monitor, "notify_input_sent", MagicMock())
        monkeypatch.setattr(terminal_service.status_monitor, "clear_rolling_buffer", MagicMock())
        monkeypatch.setattr(terminal_service.status_monitor, "output_generation", lambda _tid: 1)
        monkeypatch.setattr(terminal_service, "update_last_active", MagicMock())

        with patch("cli_agent_orchestrator.services.terminal_service.MemoryService") as mock_svc:
            mock_svc.return_value.get_curated_memory_context.return_value = SAMPLE_MEMORY_CONTEXT

            exit_terminal_cli(tid)

            assert sent_payloads == [exit_cmd]
            assert tid not in _memory_injected_terminals
            mock_svc.assert_not_called()

    @pytest.mark.parametrize(
        "stored_prompt",
        [
            '@agent-sop:code-analysis query="review the parser"',
            "  @agent-sop:code-analysis query='review the parser'",
            "@codebase-summary",
        ],
    )
    @patch("cli_agent_orchestrator.services.terminal_service.MemoryService")
    def test_kiro_stored_prompt_skipped_without_marking_injected(self, mock_svc_cls, stored_prompt):
        """Kiro '@' stored prompts pass through unchanged and hold memory + briefing
        for the next ordinary message."""
        mock_svc_cls.return_value.get_curated_memory_context.return_value = SAMPLE_MEMORY_CONTEXT
        tid = "term-kiro-sop"
        database.create_terminal(tid, "cao-s", "w0", ProviderType.KIRO_CLI.value, "developer")
        briefing = "<cao-memory-briefing>\n- [project] k: summary\n</cao-memory-briefing>"
        memory_briefing._pending_blocks[tid] = briefing

        assert inject_memory_context(stored_prompt, tid) == stored_prompt
        assert tid not in _memory_injected_terminals
        assert memory_briefing._pending_blocks[tid] == briefing
        mock_svc_cls.assert_not_called()

        next_result = inject_memory_context(ORIGINAL_MESSAGE, tid)
        assert next_result == f"{SAMPLE_MEMORY_CONTEXT}\n\n{briefing}\n\n{ORIGINAL_MESSAGE}"
        assert tid in _memory_injected_terminals
        assert tid not in memory_briefing._pending_blocks

    @pytest.mark.parametrize(
        "provider",
        sorted(p.value for p in ProviderType if p.value not in STRUCTURED_PROMPT_PROVIDERS),
    )
    @patch("cli_agent_orchestrator.services.terminal_service.MemoryService")
    def test_at_mention_still_gets_memory_on_non_kiro_providers(self, mock_svc_cls, provider):
        """Leading '@' mentions like '@README.md summarize this' in non-Kiro CLIs
        still receive memory injection."""
        mock_svc_cls.return_value.get_curated_memory_context.return_value = SAMPLE_MEMORY_CONTEXT
        tid = f"term-at-{provider}"
        database.create_terminal(tid, "cao-s", "w0", provider, "developer")
        prompt = "@README.md summarize this"

        result = inject_memory_context(prompt, tid)

        assert result == f"{SAMPLE_MEMORY_CONTEXT}\n\n{prompt}"
        assert tid in _memory_injected_terminals

    @patch("cli_agent_orchestrator.services.terminal_service.MemoryService")
    def test_at_mention_with_unknown_provider_still_gets_memory(self, mock_svc_cls):
        """If a terminal has no metadata row, leading '@' is treated as ordinary text."""
        mock_svc_cls.return_value.get_curated_memory_context.return_value = SAMPLE_MEMORY_CONTEXT
        prompt = "@README.md summarize this"

        result = inject_memory_context(prompt, "term-missing-row")

        assert result == f"{SAMPLE_MEMORY_CONTEXT}\n\n{prompt}"
        assert "term-missing-row" in _memory_injected_terminals

    def test_send_input_kiro_stored_prompt_vs_non_kiro_at_mention(self, monkeypatch):
        """End-to-end via send_input: Kiro stored prompt skips memory and holds it for the
        next message, while a non-Kiro '@README.md' prompt gets memory immediately."""
        sent_by_terminal: dict[str, list[str]] = {"term-kiro-e2e": [], "term-claude-e2e": []}
        providers_by_terminal = {
            "term-kiro-e2e": ProviderType.KIRO_CLI.value,
            "term-claude-e2e": ProviderType.CLAUDE_CODE.value,
        }

        mock_backend = MagicMock()
        mock_backend.send_keys.side_effect = lambda _s, w, msg, **_kw: sent_by_terminal[w].append(
            msg
        )

        mock_provider = MagicMock()
        mock_provider.paste_enter_count = 1
        mock_provider.paste_submit_delay = 0.0
        mock_provider.assume_processing_on_dispatch = False
        mock_provider.shell_baseline = None

        monkeypatch.setattr(
            terminal_service,
            "get_terminal_metadata",
            lambda tid: {
                "tmux_session": "cao-s",
                "tmux_window": tid,
                "provider": providers_by_terminal[tid],
            },
        )
        monkeypatch.setattr(terminal_service, "terminal_input_refusal", lambda _tid, _m: None)
        monkeypatch.setattr(terminal_service, "get_backend", lambda: mock_backend)
        monkeypatch.setattr(
            terminal_service.provider_manager, "get_provider", lambda _tid: mock_provider
        )
        monkeypatch.setattr(
            terminal_service.status_monitor, "get_status", lambda _tid: TerminalStatus.IDLE
        )
        monkeypatch.setattr(terminal_service.status_monitor, "notify_input_sent", MagicMock())
        monkeypatch.setattr(terminal_service.status_monitor, "clear_rolling_buffer", MagicMock())
        monkeypatch.setattr(terminal_service.status_monitor, "output_generation", lambda _tid: 1)
        monkeypatch.setattr(terminal_service, "update_last_active", MagicMock())

        sop_prompt = '@agent-sop:code-analysis query="review the parser"'
        at_prompt = "@README.md summarize this"

        with patch("cli_agent_orchestrator.services.terminal_service.MemoryService") as mock_svc:
            mock_svc.return_value.get_curated_memory_context.return_value = SAMPLE_MEMORY_CONTEXT

            send_input("term-kiro-e2e", sop_prompt)
            assert sent_by_terminal["term-kiro-e2e"] == [sop_prompt]
            assert "term-kiro-e2e" not in _memory_injected_terminals

            send_input("term-kiro-e2e", ORIGINAL_MESSAGE)
            assert sent_by_terminal["term-kiro-e2e"] == [
                sop_prompt,
                f"{SAMPLE_MEMORY_CONTEXT}\n\n{ORIGINAL_MESSAGE}",
            ]
            assert "term-kiro-e2e" in _memory_injected_terminals

            send_input("term-claude-e2e", at_prompt)
            assert sent_by_terminal["term-claude-e2e"] == [
                f"{SAMPLE_MEMORY_CONTEXT}\n\n{at_prompt}"
            ]
            assert "term-claude-e2e" in _memory_injected_terminals

    @pytest.mark.parametrize("folder", sorted(_COMMON_TOP_LEVEL_DIRS))
    def test_common_top_level_folders_are_ordinary_text(self, folder):
        """Bare common top-level Unix directories are treated as ordinary text."""
        assert _is_cli_command_input(f"{folder} is full") is False
        assert _is_cli_command_input(f"{folder}: no space left") is False
        assert _is_cli_command_input(f"{folder}.") is False

    @given(
        ws_before=st.text(alphabet=" \t\n", max_size=3),
        first_char=st.sampled_from("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"),
        rest=st.text(
            alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.:-",
            max_size=20,
        ),
        arg=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 -_/:\n", max_size=30),
    )
    def test_property_slash_command_never_marks_terminal_injected(
        self, ws_before, first_char, rest, arg
    ):
        """Invariant: any leading slash command token (with optional whitespace and args,
        not a common top-level folder and not ending in ':' or '.') passes through
        inject_memory_context unchanged and leaves the terminal unmarked."""
        token = f"/{first_char}{rest}"
        assume(not token.endswith((":", ".")))
        assume(token.lower() not in _COMMON_TOP_LEVEL_DIRS)
        _memory_injected_terminals.clear()
        msg = f"{ws_before}{token}" + (f" {arg}" if arg else "")
        assert _is_cli_command_input(msg) is True
        assert (
            inject_memory_context(msg, "term-prop", frozen_memory="<cao-memory>F</cao-memory>")
            == msg
        )
        assert "term-prop" not in _memory_injected_terminals

    @given(
        seg1=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_-", min_size=1, max_size=12),
        seg2=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_.-", min_size=1, max_size=12),
        tail=st.text(alphabet="abcdefghijklmnopqrstuvwxyz ", max_size=20),
    )
    def test_property_unix_paths_are_not_cli_commands(self, seg1, seg2, tail):
        """Invariant: any multi-segment Unix path /seg1/seg2 is never mistaken for a CLI command."""
        msg = f"/{seg1}/{seg2}" + (f" {tail}" if tail else "")
        assert _is_cli_command_input(msg) is False

    @given(text=st.text(max_size=64))
    def test_property_classifier_total_on_arbitrary_unicode(self, text):
        """Invariant: _is_cli_command_input returns a bool for any string (including control chars
        and lone surrogates) without raising."""
        assert isinstance(_is_cli_command_input(text), bool)
