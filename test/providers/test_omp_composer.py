"""Visible input in real OMP band and box panes. See fixtures/COMPOSER_FIXTURES.md."""

from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers.omp import OmpProvider
from cli_agent_orchestrator.utils.text import strip_terminal_escapes

FIXTURES = Path(__file__).parent / "fixtures"
MSG1 = "MSG1: refactor module A so the retry policy lives in one place"


def capture(name):
    return (FIXTURES / f"omp_composer_{name}.txt").read_text(encoding="utf-8")


def read(pane):
    return OmpProvider("term-1", "s", "w").extract_current_composer(pane)


@pytest.mark.parametrize("shape", ["band", "box"])
def test_draft_repaint_is_processing_even_before_enter(shape):
    provider = OmpProvider("term-1", "s", "w")
    provider.mark_input_received()
    provider.record_dispatched_message(MSG1)
    pane = capture(f"{shape}_draft")
    assert provider.get_status_from_screen(pane.splitlines()) == TerminalStatus.PROCESSING
    assert provider.extract_current_composer(pane) == MSG1
    assert read(capture(f"{shape}_empty")) == ""


@pytest.mark.parametrize("version", ["17", "19"])
def test_other_captured_versions(version):
    assert read(capture(f"{version}_draft")) == MSG1


@pytest.mark.parametrize("shape", ["band", "box"])
@pytest.mark.parametrize("quoted", ["⟦esc⟧", "⟨esc⟩", "⠙ 2s", "⠇ Working… ⟦esc⟧"])
def test_quoting_an_indicator_in_a_draft_is_not_activity(shape, quoted):
    provider = OmpProvider("term-1", "s", "w")
    text = f"Explain the terminal indicator {quoted}"
    pane = capture(f"{shape}_draft").replace(MSG1, text.ljust(len(MSG1)))
    provider.mark_input_received()
    provider.record_dispatched_message(text)
    provider.record_status_chunk(pane, epoch=1)
    assert provider.get_status_from_screen(pane.splitlines()) == TerminalStatus.PROCESSING
    assert not provider.has_execution_evidence("")
    assert provider.extract_current_composer(pane) == text


@pytest.mark.parametrize("chunk_first", [True, False])
def test_omp_17_interrupt_hint_confirms_execution_and_releases_the_next_message(chunk_first):
    provider = OmpProvider("term-1", "s", "w")
    provider.mark_input_received()
    provider.record_dispatched_message(MSG1)
    working = capture("17_working")
    empty = capture("17_empty")
    if chunk_first:
        provider.record_status_chunk(working, epoch=1)
    assert provider.get_status_from_screen(working.splitlines()) == TerminalStatus.PROCESSING
    assert provider.has_execution_evidence("")
    assert provider.get_status_from_screen(working.splitlines()) == TerminalStatus.PROCESSING
    assert provider.get_status_from_screen(empty.splitlines()) == TerminalStatus.COMPLETED
    assert provider.extract_current_composer(empty) == ""


@pytest.mark.parametrize("shape", ["band", "box"])
def test_omp_18_ready_row_after_a_spinner_retires_a_stale_working_row(shape):
    provider = OmpProvider("term-1", "s", "w")
    provider.mark_input_received()
    provider.record_dispatched_message(MSG1)
    running = (FIXTURES / f"omp18_{shape}_processing.txt").read_text(encoding="utf-8")
    provider.record_status_chunk(running, epoch=1)
    # Without OSC reports the status row may be the only part repainted.
    rows = ["  ⎋ Working…", *capture(f"{shape}_empty").splitlines()[-2:]]
    assert provider.get_status_from_screen(rows) == TerminalStatus.COMPLETED


@pytest.mark.parametrize("shape", ["band", "box"])
def test_preserves_blank_lines_and_indentation(shape):
    assert read(capture(f"{shape}_multiline")) == (
        "Run the migration once.\n  Then report the row counts.\n\nDo not retry on failure."
    )


@pytest.mark.parametrize("line", ["π > 3", "⠋ 1s > Model", "⠋ Working… ⟦esc⟧"])
def test_band_continuation_that_looks_like_a_status_row_is_still_text(line):
    pane = capture("band_draft") + f"   {line}\n"
    text = f"{MSG1}\n{line}"
    provider = OmpProvider("term-1", "s", "w")
    provider.mark_input_received()
    provider.record_dispatched_message(text)
    provider.record_status_chunk(pane, epoch=1)
    assert provider.get_status_from_screen(pane.splitlines()) == TerminalStatus.PROCESSING
    assert not provider.has_execution_evidence("")
    assert provider.extract_current_composer(pane) == text


def test_soft_wraps_preserve_the_visual_rows_and_wide_characters():
    assert read(capture("band_wrapped")) == (
        "MSG2: write tests for module B covering the retry policy, the backoff schedule, "
        "the jitter bounds, the\nmax-attempts ceiling, the circuit breaker reset, and the "
        "metrics emitted on every attempt so the dashboard\ncan show failures per minute"
    )
    assert read(capture("box_wrapped")) == (
        "Inspect composer width for 界 and emojis and notify\nthe maintainer"
    )


@pytest.mark.parametrize("shape", ["band", "box"])
def test_only_a_right_aligned_shortcut_is_empty(shape):
    assert read(capture(f"{shape}_hint")) == ""
    text = " ⇧⇥ to change thinking effort"
    draft = capture(f"{shape}_draft").replace(MSG1, text.ljust(len(MSG1)))
    assert read(draft) == text


def test_collapsed_paste_is_occupied():
    assert read(capture("collapsed")) == "📄 #1"


@pytest.mark.parametrize(
    "name",
    [
        "omp_composer_17_working",
        "omp_composer_picker",
        "omp18_box_processing",
        "omp18_band_tool_running",
        "omp_waiting",
        "omp_error",
        "omp_idle",
    ],
)
def test_history_above_an_active_or_unknown_frame_is_never_a_draft(name):
    pane = strip_terminal_escapes((FIXTURES / f"{name}.txt").read_text(encoding="utf-8"))
    assert read(capture("band_draft") + pane) is None


@pytest.mark.parametrize(
    "name, original, replacement",
    [
        ("band_draft", " π >", " ⠋ 1s >"),
        ("band_draft", "▶", "─"),
        ("band_draft", "╰─ ", "╰─"),
        ("band_multiline", "   Do not", "  Do not"),
        ("box_multiline", "│  Run", "│ Run"),
        ("box_multiline", " │", "  "),
        ("box_empty", "──╮", "──"),
        ("box_draft", " ─╯", "─╯"),
    ],
)
def test_incomplete_or_unrecognized_composer_is_unknown(name, original, replacement):
    pane = capture(name)
    assert original in pane
    assert read(pane.replace(original, replacement)) is None


@given(st.text(alphabet="ab界💡  │>π╰─╯", min_size=1, max_size=32))
def test_only_the_last_composer_contributes_to_the_draft(text):
    """History and prompt-like characters inside the text cannot change the input boundary."""
    pane = capture("band_draft").replace(MSG1, text)
    assert read(capture("box_draft") + pane + "   \n\n") == text.rstrip()
