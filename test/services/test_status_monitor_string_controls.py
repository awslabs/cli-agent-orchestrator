"""The rendered screen draws nothing for terminal string controls (DCS, SOS, PM, APC).

Claude Code sends a desktop notification while a permission dialog waits. Inside tmux it wraps
the notification in a passthrough sequence, ``ESC P tmux; ESC ESC ] 9 ; ... BEL ESC \\``. tmux
draws nothing for it. pyte 0.8.2 has no handling for ``ESC P``, so CAO's copy of the screen drew
the contents as text over the row the cursor was on, which was the ``1. Yes`` row, and the
checked approve refused (#2072).

These tests feed the stream the way ``_feed_screen_locked`` does, whole and split at every
index, and read the rendered rows.
"""

from __future__ import annotations

import asyncio
from test.services.agui.test_claude_code_checked_approve import Delivery, Pane
from typing import List

import pytest

from cli_agent_orchestrator.services.agui.base import RecordingUiEmitter
from cli_agent_orchestrator.services.agui.handoff_approval import (
    AgentHandoffWithApproval,
    ApprovalDecision,
    _cursor_on_yes,
)
from cli_agent_orchestrator.services.status_monitor import StatusMonitor

ESC = "\x1b"
ST = ESC + "\\"

# What Claude Code sends inside tmux, as in the issue.
TMUX_NOTE = "\x1bPtmux;\x1b\x1b]9;Claude Code: Claude needs your permission\x07\x1b\\"
DIALOG = (
    "\x1b[2J\x1b[H Do you want to create hello.txt?\r\n \u276f 1. Yes\r\n"
    "   2. Yes, and switch to accept edits\r\n   3. No\r\n\r\n"
    " tab to amend \u00b7 esc to cancel\x1b[2;2H"
)
YES_ROW = " \u276f 1. Yes"


def _screen(chunks: List[str]) -> List[str]:
    """The non-blank rows, trailing space removed, after feeding the chunks one by one."""
    monitor = StatusMonitor()
    for chunk in chunks:
        with monitor._lock:
            monitor._feed_screen_locked("t1", chunk)
    rendered, _ = monitor._screen_lines("t1")
    assert rendered is not None
    return [row.rstrip() for row in rendered if row.strip()]


def _text(chunks: List[str]) -> str:
    return "\n".join(_screen(chunks))


def _splits(text: str) -> List[List[str]]:
    """The text whole, and cut in two at every index, and one character at a time."""
    return (
        [[text[:i], text[i:]] for i in range(len(text) + 1)]
        + [list(text)]
        + [[text[i : i + 3] for i in range(0, len(text), 3)]]
    )


def test_the_dialog_alone_is_drawn_as_the_other_tests_expect():
    """The control: without a notification the Yes row is there."""
    assert _screen([DIALOG])[1] == YES_ROW


def test_the_tmux_notification_leaves_the_yes_row_intact():
    rows = _screen([DIALOG, TMUX_NOTE])
    assert rows[1] == YES_ROW
    assert "tmux" not in "\n".join(rows) and "needs your permission" not in "\n".join(rows)


@pytest.mark.parametrize("chunks", _splits(TMUX_NOTE), ids=lambda c: f"{len(c)}-chunks-{len(c[0])}")
def test_the_tmux_notification_split_at_every_index_leaves_the_yes_row_intact(chunks):
    rows = _screen([DIALOG, *chunks])
    assert rows[1] == YES_ROW
    assert "tmux" not in "\n".join(rows) and "needs your permission" not in "\n".join(rows)


def test_a_notification_cut_before_its_first_escape_pair_is_not_drawn():
    """The held ESC: the chunk ends right after the ESC that may start a string."""
    assert _screen([DIALOG, "\x1b", "Ptmux;\x1b\x1b]9;LEAK\x07\x1b\\"])[1] == YES_ROW
    assert "LEAK" not in _text([DIALOG, "\x1b", "Ptmux;\x1b\x1b]9;LEAK\x07\x1b\\"])


def test_a_doubled_escape_does_not_end_the_string_and_an_inner_st_does_not_either():
    """tmux doubles every ESC it passes through, so ``ESC ESC \\`` stays inside."""
    note = "\x1bPtmux;\x1b\x1b]9;LEAK1\x1b\x1b\\LEAK2\x07\x1b\\after"
    for chunks in _splits(note):
        text = _text(["x", *chunks])
        assert "LEAK" not in text and "tmux" not in text, chunks
        assert text == "xafter", chunks


def test_a_string_control_runs_up_to_its_own_terminator_and_the_text_after_is_drawn():
    for chunks in _splits("\x1bPtmux;\x1b\x1b]9;LEAK\x07\x1b\\normal text"):
        assert _text(["start ", *chunks]) == "start normal text", chunks


def test_gnu_screen_wrapping_is_not_drawn():
    """GNU screen: ``ESC P`` straight into the payload, no ``tmux;`` and no doubled ESC."""
    note = "\x1bP\x1b]9;LEAK\x07\x1b\\"
    for chunks in _splits(note):
        assert _text([DIALOG, *chunks]).splitlines()[1] == YES_ROW, chunks
        assert "LEAK" not in _text([DIALOG, *chunks]), chunks


@pytest.mark.parametrize(
    "introducer, name",
    [("P", "DCS"), ("X", "SOS"), ("^", "PM"), ("_", "APC")],
)
def test_every_string_control_is_consumed(introducer, name):
    payload = f"\x1b{introducer}LEAK-{name};data\x1b\\"
    for chunks in _splits(payload + "visible"):
        assert _text(["a", *chunks]) == "avisible", (name, chunks)


def test_a_kitty_graphics_apc_is_not_drawn():
    apc = "\x1b_Gf=100,a=T;iVBORw0KGgo=\x1b\\"
    assert _text(["before ", apc, " after"]) == "before  after"


def test_a_string_control_does_not_move_the_cursor_or_run_its_control_characters():
    """A line feed or carriage return inside the string is part of the string."""
    assert _screen(["ab\x1bPx\r\ny\n\n\x1b\\cd"]) == ["abcd"]


@pytest.mark.parametrize("cancel", ["\x18", "\x1a"], ids=["CAN", "SUB"])
def test_can_or_sub_cancels_the_string(cancel):
    for chunks in _splits(f"\x1bPLEAK{cancel}shown"):
        assert _text(["a", *chunks]) == "ashown", chunks


def test_bel_does_not_end_a_string_control():
    """BEL ends an OSC, not a DCS, APC, PM or SOS; the terminal that wraps an OSC in a DCS sends
    the OSC's BEL inside the string."""
    for introducer in "PX^_":
        text = _text(["a", f"\x1b{introducer}LEAK\x07STILL-HIDDEN\x1b\\", "b"])
        assert text == "ab", introducer


def test_a_lost_terminator_followed_by_a_csi_redraw_still_renders_the_redraw():
    """Nothing ends the string but the next escape sequence, and that one is not lost. The
    redraw moves to a row and writes, with no screen clear that would hide a leak."""
    for chunks in _splits("\x1bPtmux;\x1b\x1b]9;LEAK\x1b[4;1HREDRAW"):
        rows = _screen([DIALOG, *chunks])
        assert rows[1] == YES_ROW, chunks
        assert "LEAK" not in "\n".join(rows), chunks
        assert rows[-2].startswith("REDRAW") or "REDRAW" in rows[-2], (chunks, rows)


def test_a_lost_terminator_followed_by_any_other_escape_sequence_resumes_it():
    # ESC 7 / ESC 8 (save and restore cursor) and ESC M (reverse index) are not the string's end.
    assert _text(["\x1b_LEAK\x1b7", "abc\x1b8X"]) == "Xbc"
    assert _text(["a\r\nb\x1bPLEAK\x1bMc"]) == "ac\nb"


def test_a_new_string_control_starts_when_a_lost_terminator_meets_one():
    assert _text(["a\x1bPLEAK1\x1b_LEAK2\x1b\\b"]) == "ab"


def test_an_escape_pair_inside_a_string_is_not_the_terminator_even_across_chunks():
    for chunks in _splits("\x1bPLEAK\x1b\x1b\\STILL\x1b\\ok"):
        assert _text(["a", *chunks]) == "aok", chunks


def test_an_escape_p_inside_an_osc_payload_is_not_a_string_control():
    """Only an ESC received at the ground state starts a string. Inside an OSC, pyte keeps
    ``ESC P`` as payload and the BEL ends the OSC, so the text after the BEL is drawn."""
    for chunks in _splits("\x1b]0;a\x1bPb\x07visible"):
        monitor = StatusMonitor()
        for chunk in chunks:
            with monitor._lock:
                monitor._feed_screen_locked("t1", chunk)
        screen = monitor._screens["t1"][0]
        assert screen.title == "a\x1bPb", chunks
        rendered, _ = monitor._screen_lines("t1")
        assert rendered is not None and rendered[0].rstrip() == "visible", chunks


def test_an_escape_p_inside_a_csi_is_not_a_string_control():
    """``ESC`` ends a CSI in pyte (the CSI is dropped) and the next character is drawn."""
    assert _text(["\x1b[1;\x1bPvisible"]) == "Pvisible"


def test_ordinary_escape_sequences_are_unchanged_when_split_after_the_escape():
    assert _text(["\x1b", "[1;1Hx", "\x1b", "7", "\x1b", "[2;1Hy", "\x1b", "8", "z"]) == "xz\ny"
    assert _text(["\x1b[31", "mred\x1b", "[0m plain"]) == "red plain"


def test_a_parser_error_resets_the_stream_and_a_string_after_it_is_still_consumed():
    monitor = StatusMonitor()
    with monitor._lock:
        monitor._feed_screen_locked("t1", "a")
    screen, stream = monitor._screens["t1"]
    real = screen.cursor_position

    def boom(*args, **kwargs):
        screen.cursor_position = real
        raise RuntimeError("torn")

    screen.cursor_position = boom
    stream._initialize_parser()  # the parser binds the screen's methods when it is created
    with pytest.raises(RuntimeError):
        stream.feed("\x1b[1;1H")
    stream.feed("b\x1bPLEAK\x1b\\c")
    rendered, _ = monitor._screen_lines("t1")
    assert rendered is not None and rendered[0].rstrip() == "abc"


def test_the_ris_reset_after_a_string_control_still_works():
    assert _text(["abc\x1bPLEAK\x1b\\\x1bcdef"]) == "def"


# ---------------------------------------------------------------------------
# The approval level
# ---------------------------------------------------------------------------

PERMISSION_DIALOG = (
    "\x1b[2J\x1b[H\u23fa Write(hello.txt)\r\n\r\n"
    " Create file\r\n hello.txt\r\n\r\n"
    " Do you want to create hello.txt?\r\n"
    " \u276f 1. Yes\r\n"
    "   2. Yes, allow all edits during this session (shift+tab)\r\n"
    "   3. No, and tell Claude what to do differently (esc)\r\n\r\n"
    " tab to amend \u00b7 esc to cancel\x1b[7;2H"
)


def _approve_after(dialog: str, notification: List[str]):
    """Raise the card on the dialog, let the notification arrive, then approve.

    That is the order of the bug: the card is raised from the screen before the notification and
    the operator answers later. Returns the keys sent, the refusal message (None when the key
    was delivered) and the screen the check read.
    """
    monitor = StatusMonitor()
    with monitor._lock:
        monitor._feed_screen_locked("t1", dialog)
    shown = monitor.get_screen_text("t1")
    assert shown is not None
    # The model of the pane that takes the keys; what the check reads is the rendered screen.
    pane = Pane(
        "Do you want to create hello.txt?\n \u276f 1. Yes\n   2. Yes, allow all edits during "
        "this session (shift+tab)\n   3. No, and tell Claude what to do differently (esc)\n\n"
        " tab to amend \u00b7 esc to cancel"
    )
    delivery = Delivery(pane)
    construct = AgentHandoffWithApproval(
        RecordingUiEmitter(),
        answer_delivery=delivery,
        get_screen_fn=lambda terminal_id: monitor.get_screen_text(terminal_id),
    )
    interrupt = construct.on_provider_waiting("t1", "claude_code", shown, "s")
    assert interrupt.approve_needs_yes and "approve" in interrupt.options
    for chunk in notification:
        with monitor._lock:
            monitor._feed_screen_locked("t1", chunk)
    now = monitor.get_screen_text("t1")
    try:
        asyncio.run(construct.resume(interrupt.id, ApprovalDecision.APPROVE))
    except ValueError as exc:
        return pane.keys, str(exc), now
    return pane.keys, None, now


@pytest.fixture
def _fast_polls(monkeypatch):
    from cli_agent_orchestrator.services.agui import handoff_approval

    monkeypatch.setattr(handoff_approval, "_CURSOR_POLL_SECONDS", 0.0)


def test_the_cursor_is_on_yes_after_the_notification(_fast_polls):
    monitor = StatusMonitor()
    with monitor._lock:
        monitor._feed_screen_locked("t1", PERMISSION_DIALOG)
        monitor._feed_screen_locked("t1", TMUX_NOTE)
    assert _cursor_on_yes(monitor.get_screen_text("t1") or "")


def test_approve_after_the_notification_sends_enter(_fast_polls):
    keys, refusal, screen = _approve_after(PERMISSION_DIALOG, [TMUX_NOTE])
    assert refusal is None, (refusal, screen)
    assert keys == ["Enter"]


def test_approve_after_a_notification_split_in_two_sends_enter(_fast_polls):
    for cut in range(0, len(TMUX_NOTE) + 1, 5):
        keys, refusal, screen = _approve_after(
            PERMISSION_DIALOG, [TMUX_NOTE[:cut], TMUX_NOTE[cut:]]
        )
        assert refusal is None, (cut, refusal, screen)
        assert keys == ["Enter"], cut
