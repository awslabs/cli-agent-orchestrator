"""OpenCode composer reader (#1747) against real tmux captures.

Captures: fixtures/COMPOSER_FIXTURES.md (OpenCode 1.19.6 TUI and 2.5.1 Mini).
"""

from pathlib import Path

import pytest

from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers.base import ComposerBeforeFirstPrompt, ComposerPasteToken
from cli_agent_orchestrator.providers.opencode_cli import OpenCodeCliProvider
from cli_agent_orchestrator.services.terminal_service import (
    _CURRENT_COMPOSER_PROBE_MAX_CHARS,
    _normalized_box_text,
)
from cli_agent_orchestrator.utils.text import strip_terminal_escapes

FIXTURES = Path(__file__).parent / "fixtures"
PONG = "Reply with exactly PONG. Do not use tools."
MIGRATION = "Run the migration once.\nThen report the row counts.\nDo not retry on failure."
MSG2 = (
    "MSG2: write tests for module B covering the retry policy, the backoff schedule, "
    "the jitter bounds, the max-attempts ceiling, the circuit breaker reset, and the "
    "metrics emitted on every attempt so the dashboard can show failures per minute"
)


def _provider(major: int) -> OpenCodeCliProvider:
    provider = OpenCodeCliProvider.__new__(OpenCodeCliProvider)
    provider._cli_major = major
    return provider


def _capture(major: int, name: str) -> str:
    return (FIXTURES / f"opencode_v{major}_composer_{name}.txt").read_text()


def _read(major: int, name: str):
    return _provider(major).extract_current_composer(_capture(major, name))


def _probe_found(composer: str, message: str) -> bool:
    probe = _normalized_box_text(message)[-_CURRENT_COMPOSER_PROBE_MAX_CHARS:]
    return probe in _normalized_box_text(composer)


class TestMiniComposer:
    def test_fresh_placeholder_reads_empty(self):
        assert _read(2, "empty") == ""

    def test_draft(self):
        assert _read(2, "draft") == PONG

    def test_transcript_echo_is_not_the_composer(self):
        assert _read(2, "transcript_only") == ""

    def test_same_text_in_transcript_and_composer(self):
        assert _read(2, "transcript_and_draft") == PONG

    def test_multi_line_paste(self):
        assert _read(2, "multiline") == MIGRATION

    def test_wrapped_paste_still_matches_the_message(self):
        composer = _read(2, "wrapped")
        assert composer.startswith("MSG2:")
        assert _probe_found(composer, MSG2)

    def test_no_footer_means_no_composer(self):
        assert _provider(2).extract_current_composer("PONG\n\n┃ half drawn") is None


class TestTuiComposer:
    def test_fresh_placeholder_reads_empty(self):
        assert _read(1, "empty") == ""

    def test_draft(self):
        assert _read(1, "draft") == PONG

    def test_sidebar_rows_are_not_read(self):
        assert _read(1, "transcript_only") == ""

    def test_same_text_in_transcript_and_composer(self):
        composer = _read(1, "transcript_and_draft")
        assert composer == PONG
        assert _probe_found(composer, PONG)

    @pytest.mark.parametrize("name, lines", [("multiline", 3), ("wrapped", 1)])
    def test_paste_token_reads_as_a_paste_not_as_text(self, name, lines):
        composer = _read(1, name)
        assert isinstance(composer, ComposerPasteToken)
        assert (composer.size, composer.unit) == (lines, "lines")

    def test_paste_token_with_typed_text_is_not_one_paste(self):
        token = "[Pasted ~3 lines]"
        pane = _capture(1, "multiline")
        assert pane.count(token) == 1
        composer = _provider(1).extract_current_composer(pane.replace(token, token + " hi"))
        assert composer == token + " hi"
        assert not isinstance(composer, ComposerPasteToken)

    def test_no_box_means_no_composer(self):
        assert _provider(1).extract_current_composer("PONG\n") is None

    @pytest.mark.parametrize(
        "body, expected",
        [
            pytest.param(["", "  PONG", "", "  Build"], "PONG", id="known-shape"),
            pytest.param(["  PONG", "  PONG", "", "  Build"], None, id="text-in-top-row"),
            pytest.param(["", "  PONG", "  PONG", "  Build"], None, id="text-above-agent-row"),
            pytest.param(["", "", "  Build"], None, id="three-rows"),
        ],
    )
    def test_box_of_another_shape_is_unknown(self, body, expected):
        """Hand-written boxes, not captures: no captured version draws the last
        three. Another shape reads as None, never as a draft or an empty composer."""
        pane = "\n".join([*("┃" + row for row in body), "╹" + "▀" * 40])
        assert _provider(1).extract_current_composer(pane) == expected


@pytest.mark.parametrize("name", ["empty", "draft", "transcript_and_draft"])
def test_each_reader_rejects_the_other_generation(name):
    assert _provider(1).extract_current_composer(_capture(2, name)) is None
    assert _provider(2).extract_current_composer(_capture(1, name)) is None


def test_v1_legacy_splash_placeholder_reads_as_empty():
    """opencode 1.14.19 (opencode_cli_idle_splash.txt) writes the placeholder
    with three dots instead of an ellipsis; it is still an empty composer."""
    screen = (FIXTURES / "opencode_cli_idle_splash.txt").read_text()
    composer = _provider(1).extract_current_composer(screen)
    assert composer == ""
    assert isinstance(composer, ComposerBeforeFirstPrompt)


class TestComposerBeforeFirstPrompt:
    """Only an empty box in an unused session proves that a message never ran."""

    @pytest.mark.parametrize("major", [1, 2])
    def test_fresh_session(self, major):
        assert isinstance(_read(major, "empty"), ComposerBeforeFirstPrompt)

    @pytest.mark.parametrize("major", [1, 2])
    def test_empty_box_after_a_turn(self, major):
        assert _read(major, "transcript_only") == ""
        assert not isinstance(_read(major, "transcript_only"), ComposerBeforeFirstPrompt)

    def test_empty_box_after_a_rejected_turn(self):
        """Real 1.14.19 capture. Its marker has no duration, so the status reads IDLE:
        the status alone cannot say that no turn ran."""
        screen = (FIXTURES / "opencode_cli_idle_post_completion.txt").read_text()
        provider = OpenCodeCliProvider("t1", "s", "w")
        provider._cli_major = 1
        assert provider.get_status(screen) == TerminalStatus.IDLE
        composer = provider.extract_current_composer(screen)
        assert composer == ""
        assert not isinstance(composer, ComposerBeforeFirstPrompt)

    @pytest.mark.parametrize("major, prompt", [(1, "  ┃  PONG\n"), (2, "› PONG\n")])
    def test_placeholder_under_a_prompt(self, major, prompt):
        """Hand-written: no captured version shows the hint again after a prompt."""
        composer = _provider(major).extract_current_composer(
            prompt + "\n" + _capture(major, "empty")
        )
        assert composer == ""
        assert not isinstance(composer, ComposerBeforeFirstPrompt)


def test_v1_permission_dialog_is_not_a_composer():
    """The dialog guard does not cover OpenCode: it does not set
    blocks_orchestrated_input_while_waiting_user_answer. The direct probe takes an
    open dialog as started; this pins the second barrier. No composer is read from
    the dialog, so a bare Enter cannot answer it. Real 1.14.19 capture
    (OPENCODE_FIXTURES.md)."""
    screen = strip_terminal_escapes((FIXTURES / "opencode_cli_permission.ansi.txt").read_text())
    provider = OpenCodeCliProvider("t1", "s", "w")
    assert provider.get_status(screen) == TerminalStatus.WAITING_USER_ANSWER
    assert provider.extract_current_composer(screen) is None
