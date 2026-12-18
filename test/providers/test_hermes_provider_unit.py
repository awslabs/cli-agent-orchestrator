"""Unit tests for Hermes provider."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers.hermes import HermesProvider, ProviderError

HERMES_IDLE_OUTPUT = """
Hermes Agent v0.15.1
Profile: test-worker

custom-worker ❯
"""

HERMES_IDLE_CUSTOM_SYMBOL_OUTPUT = """
Beatriz Agent online. ੨ੱ ──── ✦ ──── ੨ੱ
✦ Tip: The terminal tool supports 6 backends.

test-worker ✦
"""

HERMES_IDLE_UNKNOWN_SYMBOL_OUTPUT = """
model │ 17.1K/1M │ [░░░░░░░░░░] │ 20s │ ⏲ 4s │ YOLO
───────────────────────────────────────────────────────────────────────────────
any-profile 🜁
───────────────────────────────────────────────────────────────────────────────
"""

HERMES_PROCESSING_OUTPUT = """
● Summarize this

deepseek-v4-flash-free │ 17.1K/1M │ [░░░░░░░░░░] │ ⏱ 2s │ YOLO
⚕ ❯ msg=interrupt · /queue · /bg · /steer · Ctrl+C cancel
"""

HERMES_PROCESSING_WITH_STALE_IDLE_TIMER_OUTPUT = """
● Summarize this

model │ 17.1K/1M │ [░░░░░░░░░░] │ 20s │ ⏲ 4s │ YOLO
⚕ ❯ msg=interrupt · /queue · /bg · /steer · Ctrl+C cancel
"""

HERMES_WAITING_APPROVAL_OUTPUT = """
● Run a dangerous command

  ⚠️  DANGEROUS COMMAND: overwrite project env/config file
      cp .env.example .env

      [o]nce  |  [s]ession  |  [a]lways  |  [d]eny

      Choice [o/s/a/D]:
"""

HERMES_WAITING_APPROVAL_WITH_INTERRUPT_OUTPUT = """
● Run a dangerous command

  ⚠️  DANGEROUS COMMAND: overwrite project env/config file
      cp .env.example .env

      [o]nce  |  [s]ession  |  [a]lways  |  [d]eny

      Choice [o/s/a/D]:

⚕ ❯ msg=interrupt · /queue · /bg · /steer · Ctrl+C cancel
"""

HERMES_WAITING_APPROVAL_ZH_OUTPUT = """
● 运行一个危险命令

  ⚠️  危险命令： overwrite project env/config file
      cp .env.example .env

      [o]仅此一次  |  [s]本次会话  |  [a]永久允许  |  [d]拒绝

      选择 [o/s/a/D]:
"""

HERMES_WAITING_BUTTON_STYLE_OUTPUT = """
● Run a dangerous command

Command approval required
Allow once   Allow always   Reject
ctrl+f fullscreen  ⇆ select  enter confirm
"""

HERMES_WAITING_CLARIFY_OUTPUT = """
● Please ask a clarification question.

╭─ Hermes needs your input ──────────────────────╮
│                                                │
│ 请选择实现方案                                        │
│                                                │
│ ❯ 1. 方案 A：保持现状                                 │
│   2. 方案 B：补充检测                                 │
│   3. 方案 C：重构状态机                                │
│   4. Other (type your answer)                  │
│                                                │
╰────────────────────────────────────────────────╯

  ❓ 请选择实现方案  (  5.7s)
  ↑/↓ to select, Enter to confirm  (114s)
 ⚕ deepseek-v4-flash-free │ 17.2K/1M │ [░░░░░░░░░░] 2% │ 29s │ ⏱ 9s │ ⚠ YOLO
────────────────────────────────────────────────────────────────────────────────
? ❯
────────────────────────────────────────────────────────────────────────────────
"""

HERMES_STALE_CLARIFY_COMPLETED_OUTPUT = """
● Please ask a clarification question.

╭─ Hermes needs your input ──────────────────────╮
│ 请选择实现方案                                        │
│ ❯ 1. 方案 A：保持现状                                 │
│   2. 方案 B：补充检测                                 │
│   3. 方案 C：重构状态机                                │
│   4. Other (type your answer)                  │
╰────────────────────────────────────────────────╯

 ─  ⚕ Hermes  ─────────────────────────────────────────────────────────────────

     我会采用方案 B。

 ──────────────────────────────────────────────────────────────────────────────
model │ 17.1K/1M │ [░░░░░░░░░░] 2% │ 7s │ ⏲ 3s
───────────────────────────────────────────────────────────────────────────────
any-profile 🜁
───────────────────────────────────────────────────────────────────────────────
"""

HERMES_STALE_APPROVAL_COMPLETED_OUTPUT = """
● Run a dangerous command

  ⚠️  DANGEROUS COMMAND: overwrite project env/config file
      cp .env.example .env

      [o]nce  |  [s]ession  |  [a]lways  |  [d]eny

      Choice [o/s/a/D]: o
      ✓ Allowed once

 ─  ⚕ Hermes  ─────────────────────────────────────────────────────────────────

     Done

 ──────────────────────────────────────────────────────────────────────────────
model │ 17.1K/1M │ [░░░░░░░░░░] 2% │ 7s │ ⏲ 3s
───────────────────────────────────────────────────────────────────────────────
any-profile 🜁
───────────────────────────────────────────────────────────────────────────────
"""

HERMES_COMPLETED_OUTPUT = """
● Only output OK

 ─  ⚕ Hermes  ─────────────────────────────────────────────────────────────────

     OK

 ──────────────────────────────────────────────────────────────────────────────

custom-worker ❯
"""

HERMES_COMPLETED_CUSTOM_OUTPUT = """
● Only output OK

 ━  Worker Reply  ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

     OK

 ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

my-themed-prompt ❯
"""

HERMES_COMPLETED_WITH_STALE_INITIALIZING_OUTPUT = """
● Only output OK
Initializing agent...

 ─  ੨ੱ Beatriz ੨ੱ  ───────────────────────────────────────────────────────────

     OK

 ──────────────────────────────────────────────────────────────────────────────
model │ 17.1K/1M │ [░░░░░░░░░░] 2% │ 7s │ ⏲ 3s │ YOLO
───────────────────────────────────────────────────────────────────────────────
any-profile 🜁
───────────────────────────────────────────────────────────────────────────────
"""

HERMES_NO_RESPONSE_OUTPUT = """
● Only output OK

my-themed-prompt ❯
"""


class TestHermesBuildCommand:
    def _profile(self, hermes_profile: str | None = "test-worker"):
        mock_profile = MagicMock()
        mock_profile.name = "developer"
        mock_profile.hermesProfile = hermes_profile
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = None
        return mock_profile

    def test_build_command_without_agent_profile_uses_default_hermes(self):
        provider = HermesProvider("tid", "sess", "win", None)

        assert provider._build_hermes_command() == "hermes chat --yolo --accept-hooks --source cao"

    @patch("cli_agent_orchestrator.providers.hermes.load_agent_profile")
    def test_build_command_uses_hermes_profile_from_agent_profile(self, mock_load):
        mock_load.return_value = self._profile("test-worker")

        provider = HermesProvider("tid", "sess", "win", "developer")
        assert (
            provider._build_hermes_command()
            == "test-worker chat --yolo --accept-hooks --source cao"
        )

    @patch("cli_agent_orchestrator.providers.hermes.load_agent_profile")
    def test_build_command_uses_default_hermes_when_profile_has_no_hermes_profile(self, mock_load):
        mock_load.return_value = self._profile(None)

        provider = HermesProvider("tid", "sess", "win", "developer")

        assert provider._build_hermes_command() == "hermes chat --yolo --accept-hooks --source cao"

    @patch("cli_agent_orchestrator.providers.hermes.load_agent_profile")
    def test_build_command_appends_model_when_profile_sets_model(self, mock_load):
        mock_profile = self._profile("test-worker")
        mock_profile.model = "deepseek-v4-flash-free"
        mock_load.return_value = mock_profile

        provider = HermesProvider("tid", "sess", "win", "developer")
        command = provider._build_hermes_command()

        assert "--model deepseek-v4-flash-free" in command

    @patch("cli_agent_orchestrator.providers.hermes.load_agent_profile")
    def test_explicit_model_override_wins_over_profile_model(self, mock_load):
        mock_profile = self._profile("test-worker")
        mock_profile.model = "deepseek-v4-flash-free"
        mock_load.return_value = mock_profile

        provider = HermesProvider("tid", "sess", "win", "developer", model="fable-5")
        command = provider._build_hermes_command()

        assert "--model fable-5" in command
        assert "--model deepseek-v4-flash-free" not in command

    def test_explicit_model_override_applies_with_no_agent_profile(self):
        provider = HermesProvider("tid", "sess", "win", None, model="fable-5")
        command = provider._build_hermes_command()

        assert "--model fable-5" in command

    @patch("cli_agent_orchestrator.providers.hermes.load_agent_profile")
    def test_build_command_quotes_profile_with_spaces_or_shell_metacharacters(self, mock_load):
        mock_load.return_value = self._profile("test worker; rm -rf /")

        provider = HermesProvider("tid", "sess", "win", "developer")

        assert (
            provider._build_hermes_command()
            == "'test worker; rm -rf /' chat --yolo --accept-hooks --source cao"
        )

    @patch("cli_agent_orchestrator.providers.hermes.load_agent_profile")
    def test_build_command_profile_load_failure(self, mock_load):
        mock_load.side_effect = RuntimeError("Profile not found")
        provider = HermesProvider("tid", "sess", "win", "missing")

        with pytest.raises(ProviderError, match="Failed to load agent profile"):
            provider._build_hermes_command()


class TestHermesInitialization:
    def _profile(self):
        mock_profile = MagicMock()
        mock_profile.hermesProfile = "test-worker"
        mock_profile.model = None
        mock_profile.system_prompt = None
        mock_profile.mcpServers = None
        return mock_profile

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.hermes.load_agent_profile")
    @patch("cli_agent_orchestrator.providers.hermes.wait_until_status")
    @patch("cli_agent_orchestrator.providers.hermes.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.hermes.get_backend")
    async def test_initialize_success(
        self, mock_backend_factory, mock_wait_shell, mock_wait_status, mock_load
    ):
        mock_wait_shell.return_value = True
        mock_wait_status.return_value = True
        mock_load.return_value = self._profile()

        provider = HermesProvider("tid", "sess", "win", "developer")
        result = await provider.initialize()

        assert result is True
        mock_backend_factory.return_value.send_keys.assert_called_once_with(
            "sess", "win", "test-worker chat --yolo --accept-hooks --source cao"
        )

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.hermes.wait_for_shell")
    async def test_initialize_shell_timeout(self, mock_wait_shell):
        mock_wait_shell.return_value = False
        provider = HermesProvider("tid", "sess", "win", "developer")

        with pytest.raises(TimeoutError, match="Shell initialization timed out"):
            await provider.initialize()

    @pytest.mark.asyncio
    @patch("cli_agent_orchestrator.providers.hermes.load_agent_profile")
    @patch("cli_agent_orchestrator.providers.hermes.wait_until_status")
    @patch("cli_agent_orchestrator.providers.hermes.wait_for_shell")
    @patch("cli_agent_orchestrator.providers.hermes.get_backend")
    async def test_initialize_hermes_timeout(
        self, mock_backend_factory, mock_wait_shell, mock_wait_status, mock_load
    ):
        mock_wait_shell.return_value = True
        mock_wait_status.return_value = False
        mock_load.return_value = self._profile()

        provider = HermesProvider("tid", "sess", "win", "developer")

        with pytest.raises(TimeoutError, match="Hermes initialization timed out"):
            await provider.initialize()


class TestHermesStatusDetection:
    def test_get_status_idle_with_custom_prompt_prefix(self):
        provider = HermesProvider("tid", "sess", "win", None)
        assert provider.get_status(HERMES_IDLE_OUTPUT) == TerminalStatus.IDLE

    def test_get_status_idle_with_custom_prompt_symbol(self):
        provider = HermesProvider("tid", "sess", "win", None)
        assert provider.get_status(HERMES_IDLE_CUSTOM_SYMBOL_OUTPUT) == TerminalStatus.IDLE

    def test_get_status_idle_with_stable_timer_and_unknown_prompt_symbol(self):
        provider = HermesProvider("tid", "sess", "win", None)
        assert provider.get_status(HERMES_IDLE_UNKNOWN_SYMBOL_OUTPUT) == TerminalStatus.PROCESSING
        assert provider.get_status(HERMES_IDLE_UNKNOWN_SYMBOL_OUTPUT) == TerminalStatus.IDLE

    def test_get_status_frozen_idle_timer_does_not_pin_idle_forever(self):
        provider = HermesProvider("tid", "sess", "win", None)
        statuses = [provider.get_status(HERMES_IDLE_UNKNOWN_SYMBOL_OUTPUT) for _ in range(10)]

        assert TerminalStatus.IDLE in statuses
        assert statuses[-1] == TerminalStatus.PROCESSING

    def test_get_status_processing_excludes_interrupt_prompt(self):
        provider = HermesProvider("tid", "sess", "win", None)
        assert provider.get_status(HERMES_PROCESSING_OUTPUT) == TerminalStatus.PROCESSING

    def test_get_status_processing_placeholder_overrides_stable_timer(self):
        provider = HermesProvider("tid", "sess", "win", None)
        assert (
            provider.get_status(HERMES_PROCESSING_WITH_STALE_IDLE_TIMER_OUTPUT)
            == TerminalStatus.PROCESSING
        )
        assert (
            provider.get_status(HERMES_PROCESSING_WITH_STALE_IDLE_TIMER_OUTPUT)
            == TerminalStatus.PROCESSING
        )

    def test_get_status_waiting_user_answer_for_hermes_approval_menu(self):
        provider = HermesProvider("tid", "sess", "win", None)
        assert (
            provider.get_status(HERMES_WAITING_APPROVAL_OUTPUT)
            == TerminalStatus.WAITING_USER_ANSWER
        )

    def test_get_status_waiting_prompt_wins_over_interrupt_marker(self):
        provider = HermesProvider("tid", "sess", "win", None)
        assert (
            provider.get_status(HERMES_WAITING_APPROVAL_WITH_INTERRUPT_OUTPUT)
            == TerminalStatus.WAITING_USER_ANSWER
        )

    def test_get_status_waiting_user_answer_for_localized_approval_menu(self):
        provider = HermesProvider("tid", "sess", "win", None)
        assert (
            provider.get_status(HERMES_WAITING_APPROVAL_ZH_OUTPUT)
            == TerminalStatus.WAITING_USER_ANSWER
        )

    def test_get_status_waiting_user_answer_for_button_style_approval(self):
        provider = HermesProvider("tid", "sess", "win", None)
        assert (
            provider.get_status(HERMES_WAITING_BUTTON_STYLE_OUTPUT)
            == TerminalStatus.WAITING_USER_ANSWER
        )

    def test_get_status_waiting_user_answer_for_clarify_picker(self):
        provider = HermesProvider("tid", "sess", "win", None)
        assert (
            provider.get_status(HERMES_WAITING_CLARIFY_OUTPUT) == TerminalStatus.WAITING_USER_ANSWER
        )

    def test_get_status_does_not_treat_stale_approval_as_waiting(self):
        provider = HermesProvider("tid", "sess", "win", None)
        assert (
            provider.get_status(HERMES_STALE_APPROVAL_COMPLETED_OUTPUT) == TerminalStatus.PROCESSING
        )
        assert (
            provider.get_status(HERMES_STALE_APPROVAL_COMPLETED_OUTPUT) == TerminalStatus.COMPLETED
        )

    def test_get_status_does_not_treat_stale_clarify_picker_as_waiting(self):
        provider = HermesProvider("tid", "sess", "win", None)
        assert (
            provider.get_status(HERMES_STALE_CLARIFY_COMPLETED_OUTPUT) == TerminalStatus.PROCESSING
        )
        assert (
            provider.get_status(HERMES_STALE_CLARIFY_COMPLETED_OUTPUT) == TerminalStatus.COMPLETED
        )

    def test_get_status_completed(self):
        provider = HermesProvider("tid", "sess", "win", None)
        assert provider.get_status(HERMES_COMPLETED_OUTPUT) == TerminalStatus.COMPLETED

    def test_get_status_completed_without_default_header(self):
        provider = HermesProvider("tid", "sess", "win", None)
        assert provider.get_status(HERMES_COMPLETED_CUSTOM_OUTPUT) == TerminalStatus.COMPLETED

    def test_get_status_completed_ignores_stale_initializing_text(self):
        provider = HermesProvider("tid", "sess", "win", None)
        assert (
            provider.get_status(HERMES_COMPLETED_WITH_STALE_INITIALIZING_OUTPUT)
            == TerminalStatus.PROCESSING
        )
        assert (
            provider.get_status(HERMES_COMPLETED_WITH_STALE_INITIALIZING_OUTPUT)
            == TerminalStatus.COMPLETED
        )

    def test_get_status_error(self):
        provider = HermesProvider("tid", "sess", "win", None)
        assert provider.get_status("Error: failed\n") == TerminalStatus.ERROR

    def test_get_status_empty_output(self):
        # native=None always falls through (no dispatch-timing guess); on tmux
        # the live-read fallback is a pass-through, so an empty buffer hits
        # Hermes's own no-output default (ERROR) directly.
        provider = HermesProvider("tid", "sess", "win", None)
        assert provider.get_status("") == TerminalStatus.ERROR


class TestHermesExtraction:
    def test_extract_last_message_with_default_header(self):
        provider = HermesProvider("tid", "sess", "win", None)
        assert provider.extract_last_message_from_script(HERMES_COMPLETED_OUTPUT) == "OK"

    def test_extract_last_message_without_default_header(self):
        provider = HermesProvider("tid", "sess", "win", None)
        assert provider.extract_last_message_from_script(HERMES_COMPLETED_CUSTOM_OUTPUT) == "OK"

    def test_extract_last_message_missing_response_raises(self):
        provider = HermesProvider("tid", "sess", "win", None)

        with pytest.raises(
            ValueError,
            match="Empty Hermes response|No Hermes idle prompt|No Hermes response found",
        ):
            provider.extract_last_message_from_script(HERMES_IDLE_OUTPUT)

    def test_extract_last_message_does_not_return_user_text(self):
        provider = HermesProvider("tid", "sess", "win", None)

        with pytest.raises(ValueError, match="Empty Hermes response"):
            provider.extract_last_message_from_script(HERMES_NO_RESPONSE_OUTPUT)


def test_exit_cli():
    provider = HermesProvider("tid", "sess", "win", None)
    assert provider.exit_cli() == "/exit"


def test_blocks_orchestrated_input_while_waiting_user_answer():
    provider = HermesProvider("tid", "sess", "win", None)
    assert provider.blocks_orchestrated_input_while_waiting_user_answer is True


FIXTURES_DIR = Path(__file__).parent / "fixtures"


def _load_composer_fixture(name: str) -> str:
    return (FIXTURES_DIR / name).read_text(encoding="utf-8")


class TestHermesComposerReader:
    """extract_current_composer against captured Hermes v0.23.5 panes (#1494)."""

    def _provider(self):
        return HermesProvider("tid", "sess", "win", None)

    @pytest.mark.parametrize(
        ("fixture", "expected"),
        [
            ("hermes_composer_empty.txt", ""),
            ("hermes_composer_draft.txt", "draft marker alpha bravo charlie"),
            (
                "hermes_composer_multiline.txt",
                "first draft line\n"
                "second draft line with enough words to wrap around the "
                "composer width boundary here ok",
            ),
            (
                "hermes_composer_blank_line.txt",
                "first draft line\n\nlast draft line",
            ),
            (
                # Soft wrap at 60 columns: the wrap row sits at column 0 and
                # the status bar carries no "│" at that width.
                "hermes_composer_wrapped.txt",
                "wrapped draft line with enough words to exceed the narrow\n"
                "composer width boundary here",
            ),
        ],
    )
    def test_captured_panes(self, fixture, expected):
        pane = _load_composer_fixture(fixture)
        assert self._provider().extract_current_composer(pane) == expected

    def test_held_draft_capture_reads_idle_not_processing(self):
        # The draft row does not end in the prompt glyph and the status bar
        # has no idle timer, so status detection used to fall through to
        # PROCESSING -- and swallowed-Enter recovery, which counts a
        # post-boundary PROCESSING as pickup, never ran (#1494).
        pane = _load_composer_fixture("hermes_composer_draft.txt")
        assert self._provider().get_status(pane) == TerminalStatus.IDLE

    def test_empty_composer_capture_reads_idle_not_processing(self):
        # The captured empty composer sits above the last-30-lines tail
        # (blank viewport padding between the prompt row and the status
        # bar), so the idle-prompt scan missed it and the pane read
        # PROCESSING while idle.
        pane = _load_composer_fixture("hermes_composer_empty.txt")
        assert self._provider().get_status(pane) == TerminalStatus.IDLE

    def test_held_draft_after_turn_reads_completed(self):
        # A draft held after an earlier turn reads COMPLETED, not IDLE:
        # the latch and the pickup wait treat the two differently.
        pane = (
            "● draft marker alpha bravo charlie\n\n"
            " ─  ⚕ Hermes  ────────────────────────────────────────────────\n\n"
            "     OK\n\n"
            "❯ next draft marker\n"
            " ☤ claude-sonnet-4 │ local-session\n"
        )
        assert self._provider().get_status(pane) == TerminalStatus.COMPLETED

    def test_held_draft_with_processing_marker_still_reads_processing(self):
        pane = (
            "❯ draft marker alpha bravo charlie\n"
            " ☤ claude-sonnet-4 │ msg=interrupt · Ctrl+C cancel\n"
        )
        assert self._provider().get_status(pane) == TerminalStatus.PROCESSING

    def test_default_composer_with_distant_processing_marker_reads_processing(self):
        # No running-turn capture of the default layout exists yet, so the
        # new ready rule re-checks active-processing markers over the whole
        # 30-line tail: a marker above the bottom rows must still keep a
        # draft-holding composer PROCESSING.
        filler = "".join(f"streaming output row {i}\n" for i in range(10))
        pane = "⏱ 12s\n" + filler + "❯ draft marker\n" + " ☤ claude-sonnet-4 │ local-session\n"
        assert self._provider().get_status(pane) == TerminalStatus.PROCESSING

    def test_completed_pane_quoting_marker_word_reads_completed(self):
        # The tail-wide marker guard must not pre-empt the idle-prompt
        # return: a finished turn whose reply quotes a marker word more
        # than 8 non-blank rows above the foot read COMPLETED at the base
        # and must keep reading COMPLETED.
        filler = "".join(f"reply row {i}\n" for i in range(9))
        pane = (
            "● q\n"
            " ─  ⚕ Hermes  ────────────────────────────────────────────────\n"
            "hint shows msg=interrupt\n" + filler + "❯\n" + " ☤ claude-sonnet-4 │ local-session\n"
        )
        assert self._provider().get_status(pane) == TerminalStatus.COMPLETED

    def test_draft_with_second_prompt_glyph_keeps_full_text(self):
        # A draft row starting with the prompt glyph keeps all text after
        # it, including a second glyph: the optional theme-name prefix
        # must not swallow "compare a" and leave only "b".
        pane = "❯ compare a ❯ b\n" " ☤ claude-sonnet-4 │ local-session\n"
        assert self._provider().extract_current_composer(pane) == "compare a ❯ b"

    def test_same_text_in_transcript_is_not_the_draft(self):
        pane = (
            "● draft marker alpha bravo charlie\n\n"
            " ─  ⚕ Hermes  ────────────────────────────────────────────────\n\n"
            "     OK\n\n"
            "❯ draft marker alpha bravo charlie\n"
            " ☤ claude-sonnet-4 │ local-session\n"
        )
        assert self._provider().extract_current_composer(pane) == "draft marker alpha bravo charlie"

    def test_transcript_only_empty_composer(self):
        pane = (
            "● draft marker alpha bravo charlie\n\n"
            " ─  ⚕ Hermes  ────────────────────────────────────────────────\n\n"
            "     OK\n\n"
            "❯\n"
            " ☤ claude-sonnet-4 │ local-session\n"
        )
        assert self._provider().extract_current_composer(pane) == ""

    def test_themed_rails_draft(self):
        rail = "─" * 60
        pane = (
            "model │ 17.1K/1M │ [░░░░░░░░░░] 2% │ 7s │ ⏲ 3s\n"
            f"{rail}\n"
            "custom-worker ❯ hello draft\n"
            f"{rail}\n"
        )
        assert self._provider().extract_current_composer(pane) == "hello draft"

    def test_clarify_row_between_rails_returns_none(self):
        # Pins the "?" exclusion in COMPOSER_PROMPT_PATTERN on its own: no
        # dialog text here, so _has_waiting_prompt does not trip, and only
        # the prefix class keeps the clarify "? ❯" row from reading as an
        # empty themed composer.
        rail = "─" * 60
        pane = "model │ 17.1K/1M │ [░░░░░░░░░░] 2% │ 7s │ ⏲ 3s\n" f"{rail}\n" "? ❯\n" f"{rail}\n"
        assert self._provider().extract_current_composer(pane) is None

    def test_themed_rails_draft_does_not_move_status(self):
        # The themed-rails shape is inferred from a synthetic pane, so a
        # draft there must not move status detection: the status-bar gate
        # in _has_default_composer_at_foot keeps the first poll PROCESSING.
        rail = "─" * 60
        pane = (
            "model │ 17.1K/1M │ [░░░░░░░░░░] 2% │ 7s │ ⏲ 3s\n"
            f"{rail}\n"
            "custom-worker ❯ hello draft\n"
            f"{rail}\n"
        )
        assert self._provider().get_status(pane) == TerminalStatus.PROCESSING

    @pytest.mark.parametrize(
        "pane",
        [
            pytest.param(
                # Processing hint row directly above the status bar: the
                # prompt glyph matches, so only the hint rejection in
                # _composer_draft keeps this from reading as a draft.
                "● Summarize this\n\n"
                "❯ msg=interrupt · /queue · /bg · /steer · Ctrl+C cancel\n"
                " ☤ claude-sonnet-4 │ local-session\n",
                id="hint-row-above-status-bar",
            ),
            pytest.param(
                # A transcript prompt-like row above its ● echo, with the
                # status bar below: the upward scan finds the prompt row,
                # so only _is_transcript_row on the rows between it and the
                # status bar keeps the echo out of the draft.
                "❯ earlier submitted text\n"
                "● earlier submitted text\n"
                " ☤ claude-sonnet-4 │ local-session\n",
                id="transcript-prompt-above-echo",
            ),
            pytest.param(
                # A single rail under the composer, no top rail.
                "model │ 17.1K/1M │ [░░░░░░░░░░] 2% │ 7s │ ⏲ 3s\n"
                "custom-worker ❯ hello draft\n" + "─" * 60 + "\n",
                id="single-rail",
            ),
            pytest.param(
                # Both rails, but no status row above the top rail.
                "some transcript text\n"
                + "─" * 60
                + "\ncustom-worker ❯ hello draft\n"
                + "─" * 60
                + "\n",
                id="rails-without-status-row",
            ),
        ],
    )
    def test_reader_safety_branches_return_none(self, pane):
        assert self._provider().extract_current_composer(pane) is None

    def test_dialog_text_above_visible_draft_returns_none(self):
        # Pins the _has_waiting_prompt guard itself: without it this pane
        # reads as the draft "hello draft", because the prompt row and
        # status bar are exactly the default composer shape.
        pane = (
            "Hermes needs your input\n"
            "Other (type your answer)\n"
            "❯ hello draft\n"
            " ☤ claude-sonnet-4 │ local-session\n"
        )
        assert self._provider().extract_current_composer(pane) is None

    def test_prompt_row_above_scan_cap_returns_none(self):
        # The only prompt row sits more than COMPOSER_SCAN_ROWS above the
        # status bar: a transcript row in a tall pane, never the draft.
        pane = "\n".join(
            ["❯ earlier submitted text"]
            + ["transcript filler"] * 62
            + [" ☤ claude-sonnet-4 │ local-session"]
        )
        assert self._provider().extract_current_composer(pane) is None

    def test_fresh_composer_in_tall_pane_beyond_scan_cap(self):
        # tmux resizes panes to the attached client, so a fresh empty
        # composer can sit more than COMPOSER_SCAN_ROWS above the status
        # bar: the reader returns None (log-only recovery) and status
        # falls back to PROCESSING instead of reading IDLE.
        pane = "❯\n" + "\n" * 65 + " ☤ claude-sonnet-4 │ local-session\n"
        assert self._provider().extract_current_composer(pane) is None
        assert self._provider().get_status(pane) == TerminalStatus.PROCESSING

    def test_bare_prompt_with_draft_returns_none(self):
        # A bare prompt as the last row only reads as an empty composer;
        # with draft text and no status bar or rails it is not recognised.
        pane = "some transcript text\ncustom-worker ❯ hello\n"
        assert self._provider().extract_current_composer(pane) is None

    def test_draft_continuation_with_status_words_is_kept(self):
        # "ctx"/"YOLO" in a continuation row is user text, not chrome:
        # only transcript rows (echo, header, separator) reject a draft.
        pane = "❯ fix it\n" "ctx = load()  # YOLO\n" " ☤ claude-sonnet-4 │ local-session\n"
        assert self._provider().extract_current_composer(pane) == "fix it\nctx = load()  # YOLO"

    def test_bare_empty_prompt(self):
        assert self._provider().extract_current_composer(HERMES_COMPLETED_OUTPUT) == ""

    @pytest.mark.parametrize(
        "pane",
        [
            HERMES_PROCESSING_OUTPUT,
            HERMES_WAITING_APPROVAL_OUTPUT,
            HERMES_WAITING_CLARIFY_OUTPUT,
            HERMES_IDLE_UNKNOWN_SYMBOL_OUTPUT,
            "",
            "hello world\nfoo bar\n",
        ],
    )
    def test_unfamiliar_layouts_return_none(self, pane):
        assert self._provider().extract_current_composer(pane) is None
