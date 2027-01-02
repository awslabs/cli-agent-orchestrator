"""Kimi Code 2.3 submission/trust changes and pre-spinner buffer eviction.

The SGR and chrome below are reduced from Kimi Code 2.3.3 captures. Payloads
and paths are synthetic; no account, workspace, or conversation is recorded.
"""

import io
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import pytest

from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers import kimi_cli as kimi_module
from cli_agent_orchestrator.providers import kimi_transcript as kt
from cli_agent_orchestrator.providers.base import OutputExtractionError, OutputExtractionRejected
from cli_agent_orchestrator.providers.kimi_cli import KimiCliProvider, ProviderError
from cli_agent_orchestrator.services import terminal_service
from cli_agent_orchestrator.services.status_monitor import StatusMonitor

ECHO = " \x1b[38;5;222m❯ Read example.txt.\x1b[39m\n"
ANSWER = " \x1b[38;5;253m● \x1b[39mThe value is green.\n"
TOOL = " \x1b[38;5;253m● \x1b[1m\x1b[38;5;111mUsed Read\x1b[0m (example.txt) · 1 line\n"
FOOTER = (
    "\n \x1b[38;5;240m╭────────────╮\x1b[39m\n"
    " \x1b[38;5;240m│\x1b[39m >          \x1b[38;5;240m│\x1b[39m\n"
    " \x1b[38;5;240m╰────────────╯\x1b[39m\ncontext: 5% (100/2000)\n"
)
TRUST = """────────────────────────────────────────────────────
  Trust this folder?
  ↑↓ navigate · Enter select · Esc exit

  /example/project

  No project integrations or instructions to activate.

  Trust is remembered for this folder, including future project config changes.
  Tool approvals follow your permission settings.

   ❯ Trust and continue
     Exit
────────────────────────────────────────────────────
"""


@pytest.fixture
def provider(monkeypatch):
    # Retain generation bytes in memory, independent of tempfile cleanup.
    monkeypatch.setattr(kimi_module.tempfile, "SpooledTemporaryFile", lambda **_: io.StringIO())
    instance = KimiCliProvider("kimi-23", "session", "window")
    instance.restore_runtime_variant("code")
    return instance


@pytest.mark.parametrize("glyph", ["❯", "✨", "💫"])
def test_styled_submission_starts_a_turn(glyph):
    assert kt.is_user_input_start(
        f"\x1b[38;5;222m{glyph} request\x1b[39m", semantics=kt.SpinnerSemantics.CODE
    )


@pytest.mark.parametrize("text", ["Trust and continue", "Exit"])
def test_trust_choice_is_not_a_submission_but_same_text_can_be_a_prompt(text):
    assert not kt.is_user_input_start(f"❯ {text}", semantics=kt.SpinnerSemantics.CODE)
    assert not kt.is_user_input_start(
        f"\x1b[38;5;111m❯ {text}\x1b[39m", semantics=kt.SpinnerSemantics.CODE
    )
    assert kt.is_user_input_start(
        f"\x1b[38;5;222m❯ {text}\x1b[39m", semantics=kt.SpinnerSemantics.CODE
    )


def test_latest_answer_excludes_prior_turn_and_echo(provider):
    transcript = ECHO + ANSWER + FOOTER + ECHO + ANSWER.replace("green", "blue") + FOOTER
    assert provider.extract_last_message_from_script(transcript) == "● The value is blue."


def test_tool_only_turn_cannot_publish_previous_answer(provider):
    with pytest.raises(OutputExtractionRejected):
        provider.extract_last_message_from_script(ECHO + ANSWER + FOOTER + ECHO + TOOL + FOOTER)


def test_new_trust_labels_are_normalized():
    dialog = kt.detect_trust_dialog(TRUST.splitlines())
    assert dialog is not None
    assert dialog.workspace == "/example/project"
    assert dialog.selected_option == kt.TRUST_OPTION_TRUST
    assert dialog.options == [kt.TRUST_OPTION_TRUST, kt.TRUST_OPTION_REJECT]


@pytest.mark.asyncio
async def test_new_trust_dialog_still_requires_explicit_opt_in(provider, monkeypatch):
    monkeypatch.delenv("CAO_KIMI_CODE_TRUST_WORKSPACE", raising=False)
    backend = Mock()
    monkeypatch.setattr(kimi_module, "get_backend", lambda: backend)
    with pytest.raises(ProviderError, match="will not answer it"):
        await provider._handle_trust_dialog(TRUST)
    backend.send_special_key.assert_not_called()


def replay(provider, raw, epoch=1):
    buffer = ""
    for start in range(0, len(raw), 4096):
        chunk = raw[start : start + 4096]
        provider.record_status_chunk(chunk, epoch)
        buffer += chunk
        provider.observe_execution_output(buffer, epoch, truncated=len(buffer) > 32768)
        buffer = buffer[-32768:]


def begin(provider):
    provider.mark_input_received()
    provider._last_dispatch_time = time.time() - 20
    provider.notify_status_buffer_reset(1)


def test_activity_after_large_prompt_is_not_permanently_ambiguous(provider):
    begin(provider)
    replay(provider, ECHO + " \x1b[38;5;222m" + "long prompt " * 4000 + "\x1b[39m\n")
    assert not provider._execution_observed
    assert provider.execution_evidence_ambiguous
    replay(provider, "\n⠋ Thinking…\n")
    assert provider._execution_observed
    assert not provider.execution_evidence_ambiguous
    assert provider._new_tui_ready_status() is TerminalStatus.COMPLETED


def test_evicted_fence_still_owns_quoted_spinner(provider):
    begin(provider)
    replay(provider, ECHO + ANSWER + "```text\n" + "quoted content\n" * 3000)
    replay(provider, "⠋ Thinking…\n```\n" + FOOTER)
    assert not provider._execution_observed
    assert provider._new_tui_ready_status() is TerminalStatus.PROCESSING


@pytest.mark.parametrize("failed", [False, True])
def test_incomplete_or_failed_spool_cannot_clear_ambiguity(provider, failed):
    begin(provider)
    provider._swarm_stream = io.StringIO("⠋ Thinking…\n")
    provider._swarm_stream_complete = failed
    provider._swarm_storage_failed = failed
    provider.execution_evidence_ambiguous = True
    provider.observe_execution_output("⠋ Thinking…\n", 1, truncated=True)
    assert not provider._execution_observed
    assert provider.execution_evidence_ambiguous


def test_previous_generation_cannot_accept_new_turn(provider):
    begin(provider)
    replay(provider, ECHO + "⠋ Thinking…\n", epoch=0)
    assert not provider._execution_observed


@pytest.mark.parametrize("screen_path", [False, True])
def test_code_sparkle_submission_completes_without_settle_when_answer_is_offscreen(
    provider, monkeypatch, screen_path
):
    # Older CODE builds submit with ✨ but still render the boxed composer.
    # Feed a complete generation so the new gate cannot bypass a missing spool.
    monkeypatch.setattr(kimi_module.time, "monotonic", lambda: 1000.0)
    begin(provider)
    replay(provider, ECHO.replace("❯", "✨") + "⠋ Thinking…\n" + ANSWER + FOOTER)
    assert provider._swarm_stream_complete
    assert provider._execution_observed

    backend = Mock()
    backend.get_native_status.return_value = None
    backend.get_history.return_value = FOOTER
    monkeypatch.setattr(kimi_module, "get_backend", lambda: backend)
    confirm = Mock(wraps=provider._confirm_code_completion)
    monkeypatch.setattr(provider, "_confirm_code_completion", confirm)

    # Neither status input nor a re-capture contains the answer. Completion
    # must succeed on the first poll, without advancing the settle clock.
    if screen_path:
        result = provider.get_status_from_screen(kt.strip_sgr(FOOTER).splitlines())
    else:
        result = provider.get_status(FOOTER)
    assert result is TerminalStatus.COMPLETED
    confirm.assert_called_once_with()


@pytest.mark.parametrize("screen_path", [False, True])
@pytest.mark.parametrize("final_answer", [False, True])
def test_completion_waits_for_answer_after_tool(provider, monkeypatch, screen_path, final_answer):
    now = Mock(return_value=1000.0)
    monkeypatch.setattr(kimi_module.time, "monotonic", now)
    begin(provider)
    replay(provider, ECHO + "⠋ Thinking…\n")
    capture = ECHO + TOOL + (ANSWER if final_answer else "") + FOOTER
    backend = Mock()
    backend.get_native_status.return_value = None
    backend.get_history.return_value = capture
    monkeypatch.setattr(kimi_module, "get_backend", lambda: backend)
    if screen_path:
        result = provider.get_status_from_screen(kt.strip_sgr(capture).splitlines())
    else:
        result = provider.get_status(capture)
    assert result is (TerminalStatus.COMPLETED if final_answer else TerminalStatus.PROCESSING)
    # No final prose is a valid end of execution, even though output publication
    # must refuse it. It must not strand session send or the next inbox message.
    now.return_value += 1.9
    if screen_path:
        result = provider.get_status_from_screen(kt.strip_sgr(capture).splitlines())
    else:
        result = provider.get_status(capture)
    assert result is (TerminalStatus.COMPLETED if final_answer else TerminalStatus.PROCESSING)
    now.return_value += 0.2
    for _ in range(5):
        if screen_path:
            result = provider.get_status_from_screen(kt.strip_sgr(capture).splitlines())
        else:
            result = provider.get_status(capture)
        assert result is TerminalStatus.COMPLETED


@pytest.fixture
def completion_probe(provider, monkeypatch):
    now = Mock(return_value=1000.0)
    monkeypatch.setattr(kimi_module.time, "monotonic", now)
    begin(provider)
    replay(provider, ECHO + "⠋ Thinking…\n")
    backend = Mock()
    backend.get_native_status.return_value = None
    backend.get_history.return_value = ECHO + TOOL + FOOTER
    monkeypatch.setattr(kimi_module, "get_backend", lambda: backend)
    return now, backend


def ready_status(provider):
    return provider.get_status_from_screen(kt.strip_sgr(ECHO + TOOL + FOOTER).splitlines())


@pytest.mark.parametrize("layout", ["legacy", "plain", "fenced"])
def test_quoted_prompt_does_not_break_get_output(provider, monkeypatch, completion_probe, layout):
    _, backend = completion_probe
    if layout == "legacy":
        fixture = Path(__file__).with_name("fixtures") / "kimi_code_0431_03_final_answer.txt"
        capture = fixture.read_text(encoding="utf-8").replace("   STEP 3", "   ❯ STEP 3", 1)
        expected = "❯ STEP 3"
    else:
        example = "   ❯ npm test\n   The command runs the tests.\n"
        capture = ECHO + TOOL + ANSWER
        capture += f"   ```text\n{example}   ```\n" if layout == "fenced" else example
        capture += FOOTER
        expected = "❯ npm test"
    backend.get_history.return_value = capture
    monkeypatch.setattr(terminal_service, "get_backend", lambda: backend)
    monkeypatch.setattr(
        terminal_service,
        "get_terminal_metadata",
        lambda _: {"tmux_session": "session", "tmux_window": "window"},
    )
    monkeypatch.setattr(terminal_service.provider_manager, "get_provider", lambda _: provider)
    monkeypatch.setattr(terminal_service.status_monitor, "get_buffer", lambda _: capture)
    output = terminal_service.get_output(provider.terminal_id, terminal_service.OutputMode.LAST)
    assert expected in output
    if layout != "legacy":
        assert "The command runs the tests." in output
        assert ready_status(provider) is TerminalStatus.COMPLETED


def test_legacy_completion_reuses_submission_check_until_next_turn(provider, monkeypatch):
    begin(provider)
    replay(provider, ECHO.replace("❯", "✨") + "⠋ Thinking…\n")
    provider.record_status_chunk(ANSWER * 12000, 1)
    read = Mock(wraps=provider._swarm_stream.read)
    monkeypatch.setattr(provider._swarm_stream, "read", read)
    backend = Mock()
    backend.get_native_status.return_value = None
    backend.get_history.return_value = FOOTER
    monkeypatch.setattr(kimi_module, "get_backend", lambda: backend)

    for _ in range(3):
        assert provider.get_status(FOOTER) is TerminalStatus.COMPLETED
    read.assert_called_once()

    begin(provider)
    replay(provider, ECHO + "⠋ Thinking…\n")
    backend.get_history.return_value = ECHO + TOOL + FOOTER
    assert ready_status(provider) is TerminalStatus.PROCESSING


@pytest.mark.parametrize("glyph", ["✨", "❯"])
def test_submission_check_caches_result_during_idle_redraw(
    provider, monkeypatch, completion_probe, glyph
):
    _, backend = completion_probe
    provider._swarm_stream = io.StringIO(ECHO.replace("❯", glyph) + "⠋ Thinking…\n")
    read = Mock(wraps=provider._swarm_stream.read)
    monkeypatch.setattr(provider._swarm_stream, "read", read)
    classify = kt.classify_lines

    with ThreadPoolExecutor(max_workers=1) as writer:

        def classify_after_redraw(*args, **kwargs):
            writer.submit(provider.record_status_chunk, "\x1b[6G\x1b[?25l", 1).result(timeout=2)
            return classify(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(kt, "classify_lines", classify_after_redraw)
            assert ready_status(provider) is TerminalStatus.UNKNOWN

    backend.get_history.return_value = ECHO.replace("❯", glyph) + ANSWER + FOOTER
    assert ready_status(provider) is TerminalStatus.COMPLETED
    read.assert_called_once()


def test_submission_check_discards_result_after_new_turn(provider, monkeypatch, completion_probe):
    _, backend = completion_probe
    provider._swarm_stream = io.StringIO(ECHO.replace("❯", "✨") + "⠋ Thinking…\n")
    classify = kt.classify_lines

    def classify_after_reset(*args, **kwargs):
        begin(provider)
        provider.record_status_chunk(ECHO + "⠋ Thinking…\n", 1)
        return classify(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(kt, "classify_lines", classify_after_reset)
        assert ready_status(provider) is TerminalStatus.UNKNOWN

    provider.observe_execution_output(ECHO + "⠋ Thinking…\n", 1, truncated=False)
    backend.get_history.return_value = ECHO + TOOL + FOOTER
    assert ready_status(provider) is TerminalStatus.PROCESSING


@pytest.mark.parametrize(
    "capture",
    [
        ECHO + TOOL + FOOTER,
        ECHO + " \x1b[38;5;244m● Private reasoning only.\x1b[39m\n" + FOOTER,
        FOOTER,
    ],
    ids=["tool-only", "reasoning-only", "missing-boundary"],
)
def test_completed_answerless_turn_still_refuses_get_output(
    provider, monkeypatch, completion_probe, capture
):
    now, backend = completion_probe
    backend.get_history.return_value = capture
    assert ready_status(provider) is TerminalStatus.PROCESSING
    now.return_value += 2.1
    assert ready_status(provider) is TerminalStatus.COMPLETED

    monkeypatch.setattr(terminal_service, "get_backend", lambda: backend)
    monkeypatch.setattr(
        terminal_service,
        "get_terminal_metadata",
        lambda _: {"tmux_session": "session", "tmux_window": "window"},
    )
    monkeypatch.setattr(terminal_service.provider_manager, "get_provider", lambda _: provider)
    monkeypatch.setattr(terminal_service.status_monitor, "get_buffer", lambda _: capture)
    expected = OutputExtractionError if capture == FOOTER else OutputExtractionRejected
    with pytest.raises(expected):
        terminal_service.get_output(provider.terminal_id, terminal_service.OutputMode.LAST)


@pytest.mark.parametrize("change", ["transcript", "generation"])
def test_completion_settle_restarts_when_evidence_changes(provider, completion_probe, change):
    now, backend = completion_probe
    assert ready_status(provider) is TerminalStatus.PROCESSING
    now.return_value += 2.1
    if change == "transcript":
        backend.get_history.return_value = ECHO + TOOL.replace("example.txt", "other.txt") + FOOTER
    else:
        begin(provider)
        replay(provider, ECHO + "⠋ Thinking…\n")
    assert ready_status(provider) is TerminalStatus.PROCESSING
    now.return_value += 2.1
    assert ready_status(provider) is TerminalStatus.COMPLETED


@pytest.mark.parametrize("change", ["cursor-only", "clock", "draft"])
def test_answerless_completion_ignores_idle_status_line(provider, completion_probe, change):
    now, backend = completion_probe
    # Kimi puts custom status text between the composer and the context row.
    assert ready_status(provider) is TerminalStatus.PROCESSING
    for second in range(1, 4):
        now.return_value += 1
        redraw = "\x1b[6G\x1b[?25l"
        if change == "clock":
            clock_row = f" \x1b[38;5;253m{second}\x1b[39m"
            redraw = f"\x1b[2B\r\x1b[2K{clock_row}\x1b[2A{redraw}"
            backend.get_history.return_value = (
                ECHO + TOOL + FOOTER.replace("context:", f"{clock_row}\ncontext:")
            )
        elif change == "draft":
            backend.get_history.return_value = (
                ECHO + TOOL + FOOTER.replace(" >          ", f" > draft {second}  ")
            )
        provider.record_status_chunk(redraw, 1)
        expected = TerminalStatus.PROCESSING if second < 2 else TerminalStatus.COMPLETED
        assert ready_status(provider) is expected
    assert (
        sum(bool(call.kwargs.get("full_history")) for call in backend.get_history.call_args_list)
        == 1
    )


def test_live_spinner_cannot_age_into_completion(provider, completion_probe):
    now, backend = completion_probe
    assert ready_status(provider) is TerminalStatus.PROCESSING
    now.return_value += 600
    backend.get_history.return_value = "⠋ Thinking…\n" + FOOTER
    assert ready_status(provider) is TerminalStatus.PROCESSING
    backend.get_history.return_value = ECHO + TOOL + FOOTER
    assert ready_status(provider) is TerminalStatus.PROCESSING
    now.return_value += 2.1
    assert ready_status(provider) is TerminalStatus.COMPLETED


def test_final_answer_arriving_during_settle_completes_immediately(provider, completion_probe):
    now, backend = completion_probe
    assert ready_status(provider) is TerminalStatus.PROCESSING
    now.return_value += 0.1
    replay(provider, ANSWER + FOOTER)
    backend.get_history.return_value = ECHO + TOOL + ANSWER + FOOTER
    assert ready_status(provider) is TerminalStatus.COMPLETED


@pytest.mark.parametrize("final_answer", [False, True])
@pytest.mark.parametrize("draft_rows", [1, 2, 3, 8])
def test_draft_in_composer_does_not_strand_completed_turn(
    provider, completion_probe, final_answer, draft_rows
):
    now, backend = completion_probe
    backend.get_history.return_value = (
        ECHO
        + TOOL
        + (ANSWER if final_answer else "")
        + FOOTER.replace(" >          ", " > next task ").replace(
            " \x1b[38;5;240m╰",
            " \x1b[38;5;240m│\x1b[39m draft row \x1b[38;5;240m│\x1b[39m\n" * (draft_rows - 1)
            + " \x1b[38;5;240m╰",
        )
    )
    assert ready_status(provider) is (
        TerminalStatus.COMPLETED if final_answer else TerminalStatus.PROCESSING
    )
    now.return_value += 2.1
    assert ready_status(provider) is TerminalStatus.COMPLETED


def test_frameless_table_is_not_a_ready_composer(provider, completion_probe):
    now, backend = completion_probe
    backend.get_history.return_value = ECHO + ANSWER + "| > | Redirect stdout |\ncontext: 5%\n"
    assert ready_status(provider) is TerminalStatus.PROCESSING
    now.return_value += 600
    assert ready_status(provider) is TerminalStatus.PROCESSING


@pytest.mark.parametrize("during", ["visible_only", "full_history"])
def test_redraw_during_capture_keeps_answerless_candidate(provider, completion_probe, during):
    now, backend = completion_probe
    capture = ECHO + TOOL + FOOTER

    def concurrent_capture(*args, **kwargs):
        if kwargs.get(during):
            provider.record_status_chunk("\x1b[6G\x1b[?25l", 1)
        return capture

    backend.get_history.side_effect = concurrent_capture
    assert ready_status(provider) is TerminalStatus.UNKNOWN
    now.return_value += 2.1
    if during == "visible_only":
        # A cached settle still cannot certify a poll overlapping new bytes.
        assert ready_status(provider) is TerminalStatus.UNKNOWN
    backend.get_history.side_effect = None
    assert ready_status(provider) is TerminalStatus.COMPLETED
    assert (
        sum(bool(call.kwargs.get("full_history")) for call in backend.get_history.call_args_list)
        == 1
    )


def test_capture_value_error_is_not_answerless_completion(provider, completion_probe):
    now, backend = completion_probe
    backend.get_history.side_effect = ValueError("window not found")
    assert ready_status(provider) is TerminalStatus.UNKNOWN
    now.return_value += 600
    assert ready_status(provider) is TerminalStatus.UNKNOWN


def test_unreadable_generation_cannot_confirm_completion(provider, completion_probe):
    now, _ = completion_probe
    provider._swarm_stream = Mock()
    provider._swarm_stream.seek.side_effect = OSError("spool unavailable")
    assert ready_status(provider) is TerminalStatus.UNKNOWN
    now.return_value += 600
    assert ready_status(provider) is TerminalStatus.UNKNOWN


def test_unreadable_spool_cannot_recover_execution_evidence(provider):
    begin(provider)
    provider._swarm_stream = Mock()
    provider._swarm_stream_complete = True
    provider._swarm_stream.read.side_effect = OSError("spool unavailable")
    provider.execution_evidence_ambiguous = True
    provider.observe_execution_output("⠋ Thinking…\n", 1, truncated=True)
    assert not provider._execution_observed
    assert provider.execution_evidence_ambiguous


@pytest.mark.parametrize(
    "pane",
    [
        ECHO + TOOL,
        ECHO + TOOL + "context: 5% (100/2000)\n",
        TRUST.replace("Trust this folder?", "\x1b[38;5;111mTrust this folder?\x1b[39m").replace(
            "❯ Trust and continue", "\x1b[38;5;111m❯ Trust and continue\x1b[39m"
        )
        + FOOTER,
        "\x1b[38;5;215m▶ Run this command?\x1b[39m\n  $ pwd\n"
        "\x1b[38;5;116m▶ 1. Approve once\x1b[39m\n  2. Approve for this session\n"
        "  3. Reject\n  4. Reject with feedback\n↑/↓ select · 1/2/3/4 choose · ↵ confirm\n"
        + FOOTER,
    ],
    ids=["no-footer", "no-composer", "trust-dialog", "approval-dialog"],
)
def test_nonready_pane_cannot_age_into_completion(provider, completion_probe, pane):
    now, backend = completion_probe
    backend.get_history.return_value = pane
    assert ready_status(provider) is TerminalStatus.PROCESSING
    now.return_value += 600
    assert ready_status(provider) is TerminalStatus.PROCESSING


def test_previous_trust_dialog_does_not_block_current_answer(provider, completion_probe):
    _, backend = completion_probe
    old_dialog = TRUST.replace(
        "Trust this folder?", "\x1b[38;5;111mTrust this folder?\x1b[39m"
    ).replace("❯ Trust and continue", "\x1b[38;5;111m❯ Trust and continue\x1b[39m")
    backend.get_history.return_value = old_dialog + ECHO + ANSWER + FOOTER
    assert ready_status(provider) is TerminalStatus.COMPLETED


@pytest.mark.parametrize("change", ["bytes", "generation"])
def test_evidence_changed_during_capture_cannot_certify_completion(
    provider, completion_probe, change
):
    now, backend = completion_probe
    capture = ECHO + TOOL + FOOTER

    def concurrent_capture(*args, **kwargs):
        if kwargs.get("full_history"):
            if change == "generation":
                begin(provider)
            replay(provider, ECHO + "⠋ Thinking…\n")
        return capture

    backend.get_history.side_effect = concurrent_capture
    assert ready_status(provider) is TerminalStatus.UNKNOWN
    now.return_value += 600
    backend.get_history.side_effect = None
    # Fresh output must also be present in the next visible capture.
    backend.get_history.return_value = ECHO + TOOL.replace("example.txt", "other.txt") + FOOTER
    assert ready_status(provider) is TerminalStatus.PROCESSING
    now.return_value += 2.1
    assert ready_status(provider) is TerminalStatus.COMPLETED


def test_unchanged_answerless_probe_reuses_history_but_checks_live_pane(
    provider, monkeypatch, completion_probe
):
    now, backend = completion_probe
    extraction = Mock(wraps=provider.extract_last_message_from_script)
    monkeypatch.setattr(provider, "extract_last_message_from_script", extraction)
    assert ready_status(provider) is TerminalStatus.PROCESSING
    now.return_value += 2.1
    for _ in range(5):
        assert ready_status(provider) is TerminalStatus.COMPLETED
    extraction.assert_called_once()
    captures = [call.kwargs for call in backend.get_history.call_args_list]
    assert sum(bool(call.get("full_history")) for call in captures) == 1
    assert sum(bool(call.get("visible_only")) for call in captures) == 6
    replay(provider, ANSWER)
    backend.get_history.return_value = ECHO + TOOL + ANSWER + FOOTER
    assert ready_status(provider) is TerminalStatus.COMPLETED
    assert extraction.call_count == 2


def test_monitor_releases_answerless_turn_without_new_output(
    provider, monkeypatch, completion_probe
):
    now, backend = completion_probe
    backend.supports_event_inbox.return_value = False
    monkeypatch.setattr("cli_agent_orchestrator.backends.registry.get_backend", lambda: backend)
    monkeypatch.setattr(terminal_service.provider_manager, "get_provider", lambda _: provider)
    monitor = StatusMonitor()
    monitor._last_status[provider.terminal_id] = TerminalStatus.PROCESSING
    monitor._buffers[provider.terminal_id] = ECHO + TOOL + FOOTER
    assert monitor.get_status(provider.terminal_id) is TerminalStatus.PROCESSING
    now.return_value += 2.1
    assert monitor.get_status(provider.terminal_id) is TerminalStatus.COMPLETED


def test_live_spinner_overrides_stale_composite_footer(provider, monkeypatch):
    begin(provider)
    replay(provider, ECHO + "⠋ Thinking…\n")
    backend = Mock()
    backend.get_history.return_value = "⠋ Thinking…\n" + FOOTER
    monkeypatch.setattr(kimi_module, "get_backend", lambda: backend)
    assert (
        provider.get_status_from_screen(kt.strip_sgr(ECHO + ANSWER + FOOTER).splitlines())
        is TerminalStatus.PROCESSING
    )


def test_completion_probe_failure_is_unknown(provider, monkeypatch):
    begin(provider)
    replay(provider, ECHO + "⠋ Thinking…\n")
    backend = Mock()
    backend.get_history.side_effect = RuntimeError("pane unavailable")
    monkeypatch.setattr(kimi_module, "get_backend", lambda: backend)
    assert (
        provider.get_status_from_screen(kt.strip_sgr(ECHO + ANSWER + FOOTER).splitlines())
        is TerminalStatus.UNKNOWN
    )


def test_bare_exit_in_answer_is_not_a_trust_dialog(provider):
    output = ECHO + ANSWER + "   Exit\n   More explanation.\n" + FOOTER
    assert "Exit\nMore explanation." in provider.extract_last_message_from_script(output)


# Kimi Code 2.10.2 rows, reduced from recorded CAO worker panes.
MCP_CONNECTED = '   \x1b[38;5;114mMCP server "slow" connected · 60 tools (http)\x1b[39m\n'
MCP_FAILED = (
    '   \x1b[38;5;210mMCP server "slow" failed: fetch\x1b[39m\n   \x1b[38;5;210mfailed\x1b[39m\n'
)
WORKED = "\n  \x1b[38;5;244mWorked for 1m 5s · done 8:16 AM\x1b[39m\n"
WAITING = "\n  🌔\x1b[38;5;244m · Tip: /goal for multi-step work\x1b[39m\n"
DETAIL = " \x1b[2m  └ PRIVATE thought\x1b[0m\n"


def activity(title):
    return f"\n   \x1b[38;5;244m{title}\x1b[39m\n"


THOUGHT = activity("Thought for 1s") + "\n"
SHIMMER = activity("Running 1 co\x1b[38;5;245mm\x1b[38;5;249ma\x1b[38;5;253mnd")
SHIMMER_START = "\n   \x1b[38;5;253mR\x1b[38;5;251mu\x1b[38;5;244mnning 1 command\x1b[39m\n"


@pytest.mark.parametrize("notice", ["", MCP_CONNECTED, MCP_FAILED, "\n" + MCP_FAILED])
def test_late_mcp_notice_and_turn_summary_do_not_hide_or_join_the_answer(provider, notice):
    pane = ECHO + notice + THOUGHT + ANSWER + WORKED + FOOTER
    assert provider.extract_last_message_from_script(pane) == "● The value is green."


def test_mcp_notice_between_answer_lines_does_not_truncate_the_answer(provider):
    pane = ECHO + ANSWER + MCP_CONNECTED + "   Second line.\n" + WORKED + FOOTER
    assert provider.extract_last_message_from_script(pane) == "● The value is green.\nSecond line."


def test_mcp_notice_does_not_release_reasoning(provider):
    grey = "   \x1b[38;5;244mPRIVATE\x1b[39m\n"
    pane = ECHO + " \x1b[38;5;244m● thinking\x1b[39m\n" + MCP_CONNECTED + grey + FOOTER
    with pytest.raises(OutputExtractionRejected):
        provider.extract_last_message_from_script(pane)


def test_answer_quoting_the_new_chrome_keeps_its_text(provider):
    quoted = (
        '   MCP server "slow" connected · 60 tools (http)\n'
        '   MCP server "slow" failed: fetch failed\n'
        "   Worked for 5s\n\n"
        "   \x1b[38;5;244m│ \x1b[3mA quoted paragraph.\x1b[0m\n"
    )
    result = provider.extract_last_message_from_script(ECHO + THOUGHT + ANSWER + quoted + FOOTER)
    assert result.splitlines()[1:] == [
        'MCP server "slow" connected · 60 tools (http)',
        'MCP server "slow" failed: fetch failed',
        "Worked for 5s",
        "│ A quoted paragraph.",
    ]


@pytest.mark.parametrize(
    "title",
    [
        activity("Thought for 3s, read 1 file"),
        activity("Read example.txt"),
        activity("$ ls -la"),
        SHIMMER,
        SHIMMER_START,
        "\n   \x1b[38;5;245mThought fo\x1b[38;5;244mr 1s, ran 1 command\x1b[39m\n",
    ],
)
def test_activity_rows_separate_the_final_answer_and_are_never_published(provider, title):
    preamble = " \x1b[38;5;253m● \x1b[39mI will look.\n"
    done = ECHO + THOUGHT + preamble + title + DETAIL + "\n" + ANSWER + WORKED + FOOTER
    assert provider.extract_last_message_from_script(done) == "● The value is green."
    with pytest.raises(OutputExtractionRejected):
        provider.extract_last_message_from_script(ECHO + title + DETAIL + WORKED + FOOTER)
    with pytest.raises(OutputExtractionError):
        provider.extract_last_message_from_script(ECHO + preamble + title + DETAIL + FOOTER)


@pytest.mark.parametrize("above", ["", ANSWER, activity("Running 1 command") + DETAIL])
def test_tip_above_the_composer_keeps_a_turn_processing(provider, completion_probe, above):
    now, backend = completion_probe
    backend.get_history.return_value = ECHO + above + WAITING + FOOTER
    assert ready_status(provider) is TerminalStatus.PROCESSING
    now.return_value += 600
    assert ready_status(provider) is TerminalStatus.PROCESSING
    backend.get_history.return_value = ECHO + ANSWER + WORKED + FOOTER
    assert ready_status(provider) is TerminalStatus.COMPLETED


def test_activity_after_the_last_words_does_not_lose_the_answer(provider):
    preamble = " \x1b[38;5;253m● \x1b[39mI will look.\n"
    body = ECHO + THOUGHT + preamble + activity("$ ls") + "\n" + ANSWER + activity("Updated todos")
    result = provider.extract_last_message_from_script(body + DETAIL + WORKED + FOOTER)
    assert result == "● The value is green."
    with pytest.raises(OutputExtractionError):  # still running: more may come
        provider.extract_last_message_from_script(body + FOOTER)


def test_wrapped_mcp_notice_is_never_published(provider):
    pane = ECHO + MCP_FAILED + "\n" + ANSWER + MCP_FAILED + "   Second line.\n" + WORKED + FOOTER
    assert provider.extract_last_message_from_script(pane) == "● The value is green.\nSecond line."


def test_answer_ending_with_the_tip_text_is_not_a_running_turn(provider, completion_probe):
    _, backend = completion_probe
    backend.get_history.return_value = ECHO + ANSWER + "   🌕 · Tip: use /help\n" + FOOTER
    assert ready_status(provider) is TerminalStatus.COMPLETED
