"""A swallowed Enter leaves a draft in Kimi Code's live input, below the transcript."""

from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from cli_agent_orchestrator.providers.kimi_cli import KimiCliProvider
from cli_agent_orchestrator.utils.text import strip_terminal_escapes

FIXTURES = Path(__file__).parent / "fixtures"
MESSAGE = "MSG1: refactor module A so the retry policy lives in one place"


def read(pane):
    return KimiCliProvider("term-1", "session", "window", "developer").extract_current_composer(
        pane
    )


def capture(name):
    return (FIXTURES / f"kimi_code_composer_{name}.txt").read_text()


def test_repeated_message_belongs_only_to_the_editable_box():
    assert read(capture("transcript_only")) == ""
    assert read(capture("transcript_and_draft")) == MESSAGE


def test_restored_legacy_session_cannot_mistake_a_printed_box_for_a_draft():
    provider = KimiCliProvider("term-1", "session", "window", "developer")
    pane = capture("transcript_and_draft")
    provider.restore_runtime_variant("legacy")
    assert provider.extract_current_composer(pane) is None
    provider.restore_runtime_variant("code")
    assert provider.extract_current_composer(pane) == MESSAGE


def test_preserves_indentation_blank_lines_and_soft_wraps():
    assert read(capture("multiline")) == (
        "Run the migration once.\n  Then report the row counts.\n\nDo not retry on failure."
    )
    assert read(capture("wrapped")) == (
        "MSG2: write tests for module B covering the retry policy, the backoff schedule, "
        "the jitter bounds,\nthe max-attempts ceiling, the circuit breaker reset, and the "
        "metrics emitted on every attempt so\nthe dashboard can show failures per minute"
    )


@pytest.mark.parametrize(
    "name",
    [
        "kimi_cli_idle_output",
        "kimi_cli_completed_output",
        "kimi_code_0431_02_processing_turn",
        "kimi_code_0431_06_workspace_trust_dialog_gated_mcp",
        "kimi_code_0431_08_command_approval_dialog",
        "kimi_code_composer_collapsed",
    ],
)
def test_unsupported_or_obscured_input_is_unknown(name):
    assert read(strip_terminal_escapes((FIXTURES / f"{name}.txt").read_text())) is None


def test_only_a_complete_live_frame_counts():
    draft = capture("transcript_and_draft")
    assert read(draft.replace("╰─", "╰")) is None
    assert read(draft.replace("╭", " ")) is None
    assert read(draft.replace(" │\n", "  \n")) is None
    assert read(draft.replace("│ > ", "│   ")) is None
    assert read(draft.replace("example  ", "│ → menu   ")) is None
    assert read(draft + "Choose an option\n") is None
    assert read(draft.split("╰")[0]) is None
    assert read(draft.replace(MESSAGE, "[paste #2 1954 chars]")) is None


def test_box_with_only_a_context_footer():
    pane = "╭────────────╮\n│ > draft    │\n╰────────────╯\ncontext: 5% (100/2000)"
    assert read(pane) == "draft"
    assert read(pane.replace("context:", "transcript:")) is None
    assert read(pane.replace("╰", "╭")) is None


@given(st.text(alphabet="ABC名词🔷 │>12", min_size=1, max_size=40))
def test_only_the_first_prompt_and_outer_box_are_removed(text):
    """Draft punctuation and wide glyphs are content, even when also printed above."""
    assert read(capture("transcript_and_draft").replace(MESSAGE, text)) == text.rstrip()
