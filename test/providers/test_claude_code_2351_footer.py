"""Claude Code 2.1.351 permission prompts: the footer changed, the prompt did not.

2.1.310 ended a Write or Bash permission dialog with ``Esc to cancel · Tab to amend``.
2.1.351 draws ``tab to amend · ctrl+x r to report unwanted prompt · esc to cancel`` (and, on other
runs, ``tab to amend · esc to cancel``, also recorded): lower case, the other order, and sometimes
one more hint.
``WAITING_USER_ANSWER_PATTERN`` was case-sensitive and had the old order, so the status stayed
``processing`` and no AG-UI interrupt was raised while the agent waited for good.

The fixtures are real captures from 2.1.351 under ``--permission-mode default`` (the screens are
``tmux capture-pane -p``; the ``_raw`` one is the pipe-pane stream), scrubbed to the dialog.
"""

from __future__ import annotations

import logging
import re
import textwrap
from pathlib import Path
from unittest.mock import patch

import pytest

from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers.claude_code import (
    WAITING_USER_ANSWER_PATTERN,
    ClaudeCodeProvider,
)
from cli_agent_orchestrator.services.agui.handoff_approval import classify_reason

FIXTURES = Path(__file__).parent / "fixtures"
IDLE = [
    "────────────────────────────────────────────────────────",
    "❯ ",
    "────────────────────────────────────────────────────────",
    "  ⏸ manual mode on",
]


def _frame(name: str) -> list:
    return (FIXTURES / f"claude_code_2351_{name}.txt").read_text(encoding="utf-8").split("\n")


def _provider(mock_backend) -> ClaudeCodeProvider:
    mock_backend.get_native_status.return_value = None
    mock_backend.supports_event_inbox.return_value = False
    mock_backend.get_history.return_value = ""
    return ClaudeCodeProvider("test123", "test-session", "window-0")


def _dialog(footer: str) -> list:
    """A permission dialog body (no footer) with ``footer`` as its last row."""
    return [
        "⏺ Write(hello.txt)",
        "",
        " Do you want to create hello.txt?",
        " ❯ 1. Yes",
        "   2. Yes, and switch to accept edits (shift+tab)",
        "   3. No",
        "",
        f" {footer}",
    ]


WRITE_EDIT_BASH = ["write_permission_prompt", "edit_permission_prompt", "bash_permission_prompt"]
# The same Write dialog with the shorter footer ``tab to amend · esc to cancel``, captured live on
# 2.1.351 by another seat (``tmux capture-pane -p`` of the AG-UI e2e demo's pane), scrubbed to the
# dialog.
SHORT_FOOTER = "write_permission_prompt_short_footer"

# Every spelling of the permission footer the project knows: 2.1.310, 2.1.351 as captured, and
# the shorter form seen on another 2.1.351 pane. Case and order must not matter.
FOOTERS = [
    "Esc to cancel · Tab to amend",
    "esc to cancel · tab to amend",
    "tab to amend · esc to cancel",
    "Tab to Amend · ESC TO CANCEL",
    "tab to amend · ctrl+x r to report unwanted prompt · esc to cancel",
    "ctrl+x r to report unwanted prompt · esc to cancel · tab to amend",
    "esc to cancel · ctrl+x r to report unwanted prompt · tab to amend",
]


# ---------------------------------------------------------------------------
# The recorded dialogs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", WRITE_EDIT_BASH)
@patch("cli_agent_orchestrator.backends.registry._backend")
def test_recorded_permission_dialogs_are_waiting_on_both_paths(mock_backend, name):
    frame = _frame(name)
    provider = _provider(mock_backend)
    assert provider.get_status_from_screen(frame) == TerminalStatus.WAITING_USER_ANSWER
    assert provider.get_status("\n".join(frame)) == TerminalStatus.WAITING_USER_ANSWER


@pytest.mark.parametrize("name", WRITE_EDIT_BASH)
def test_recorded_permission_dialogs_are_a_permission_request(name):
    assert classify_reason("claude_code", "\n".join(_frame(name))) == (
        "claude-code:permission_request"
    )


@patch("cli_agent_orchestrator.backends.registry._backend")
def test_recorded_short_footer_is_waiting_on_both_paths_and_a_permission_request(mock_backend):
    frame = _frame(SHORT_FOOTER)
    assert frame[-2] == " tab to amend · esc to cancel"  # the premise: the short spelling
    provider = _provider(mock_backend)
    assert provider.get_status_from_screen(frame) == TerminalStatus.WAITING_USER_ANSWER
    assert provider.get_status("\n".join(frame)) == TerminalStatus.WAITING_USER_ANSWER
    assert classify_reason("claude_code", "\n".join(frame)) == "claude-code:permission_request"


@patch("cli_agent_orchestrator.backends.registry._backend")
def test_recorded_ask_user_question_is_waiting_and_a_permission_request(mock_backend):
    frame = _frame("ask_user_question")
    provider = _provider(mock_backend)
    assert provider.get_status_from_screen(frame) == TerminalStatus.WAITING_USER_ANSWER
    assert classify_reason("claude_code", "\n".join(frame)) == "claude-code:permission_request"


@patch("cli_agent_orchestrator.backends.registry._backend")
def test_recorded_workspace_trust_dialog_stays_a_trust_prompt_and_is_not_waiting(mock_backend):
    """Its footer is ``enter to confirm · esc to cancel``, which now also matches in lower case,
    but CAO dismisses this dialog itself (``_handle_startup_prompts``): it must not be a
    question for a person."""
    frame = _frame("workspace_trust_dialog")
    provider = _provider(mock_backend)
    assert provider.get_status_from_screen(frame) != TerminalStatus.WAITING_USER_ANSWER
    assert provider.get_status("\n".join(frame)) != TerminalStatus.WAITING_USER_ANSWER
    assert classify_reason("claude_code", "\n".join(frame)) == "claude-code:trust_prompt"


def test_recorded_raw_stream_is_a_permission_request_through_the_bridge():
    from test.services.agui.test_approval_bridge_screen_input import _reason_through_bridge

    raw = (FIXTURES / "claude_code_2351_write_permission_prompt_raw.txt").read_text(
        encoding="utf-8"
    )
    assert "tab to amend · ctrl+x r to report unwanted prompt · esc to cancel" in raw
    assert _reason_through_bridge("claude_code", raw) == "claude-code:permission_request"
    assert _reason_through_bridge("claude_code", raw, screen=False) == (
        "claude-code:permission_request"
    )


# ---------------------------------------------------------------------------
# Every spelling of the footer
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("footer", FOOTERS)
@patch("cli_agent_orchestrator.backends.registry._backend")
def test_every_spelling_of_the_footer_is_waiting_and_a_permission_request(mock_backend, footer):
    frame = _dialog(footer)
    provider = _provider(mock_backend)
    assert provider.get_status_from_screen(frame) == TerminalStatus.WAITING_USER_ANSWER
    assert provider.get_status("\n".join(frame)) == TerminalStatus.WAITING_USER_ANSWER
    assert classify_reason("claude_code", "\n".join(frame)) == "claude-code:permission_request"


@pytest.mark.parametrize(
    "footer",
    [
        "enter to confirm · esc to cancel",
        "Enter to confirm · Esc to cancel",
        "ENTER TO CONFIRM · ESC TO CANCEL",
    ],
)
@patch("cli_agent_orchestrator.backends.registry._backend")
def test_the_confirm_footer_matches_in_any_case(mock_backend, footer):
    frame = [" Pick one", " ❯ 1. Option one", "   2. Option two", "", f" {footer}"]
    provider = _provider(mock_backend)
    assert provider.get_status_from_screen(frame) == TerminalStatus.WAITING_USER_ANSWER
    assert provider.get_status("\n".join(frame)) == TerminalStatus.WAITING_USER_ANSWER


@patch("cli_agent_orchestrator.backends.registry._backend")
def test_a_recognized_footer_logs_no_warning(mock_backend, caplog):
    """Numbered choices with a cursor and an unknown footer log no warning when the
    screen is a prompt CAO already recognises. Here the workspace trust prompt: a
    warning would tell the operator to report a dialog CAO handles."""
    frame = [
        "⏺ Workspace Trust",
        "",
        " Trusting this workspace so I can help you.",
        " Yes, I trust this folder",
        "",
        " Do you want to trust this folder?",
        " ❯ 1. Yes",
        "   2. No",
        "",
        " unknown footer text · something",
    ]
    provider = _provider(mock_backend)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        provider.get_status_from_screen(frame)
    assert _warnings(caplog) == []
    assert provider._warned_footers == set()


# ---------------------------------------------------------------------------
# Finished prose that mentions these words must still not match
# ---------------------------------------------------------------------------

PROSE = [
    "  you can press esc to cancel or tab to amend the command.",
    "  The footer reads: press esc to cancel · tab to amend, all on one line.",
    "  Press tab to amend · esc to cancel to leave the dialog.",
    "  Use tab to amend, then press enter to confirm · to send.",
    "  tab to amend",
    "  esc to cancel",
    "  esc to cancel · ctrl+x r to report unwanted prompt",
    "  tab to amend · ctrl+x r to report unwanted prompt",
    "  esc to cancel ·",
    "  note: esc to cancel · tab to amend",
]


@pytest.mark.parametrize("line", PROSE)
@patch("cli_agent_orchestrator.backends.registry._backend")
def test_prose_with_footer_words_is_not_waiting(mock_backend, line):
    frame = ["❯ Explain the permission prompt", "", f"⏺{line}"] + IDLE
    provider = _provider(mock_backend)
    assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED
    assert provider.get_status("\n".join(frame)) == TerminalStatus.COMPLETED


@patch("cli_agent_orchestrator.backends.registry._backend")
def test_footer_words_split_across_lines_do_not_match(mock_backend):
    frame = [
        "⏺ It reads tab to amend",
        "· esc to cancel",
        "",
        "⏺ and esc to cancel",
        "· tab to amend",
    ]
    frame += IDLE
    provider = _provider(mock_backend)
    assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED
    assert provider.get_status("\n".join(frame)) == TerminalStatus.COMPLETED


# ---------------------------------------------------------------------------
# The next wording change: numbered choices with a cursor and no known footer
# ---------------------------------------------------------------------------

UNKNOWN_FOOTER = "press x to do something else · ctrl+q to quit the dialog"
LOGGER = "cli_agent_orchestrator.providers.claude_code"


def _warnings(caplog) -> list:
    return [r.getMessage() for r in caplog.records if "unrecognised footer" in r.getMessage()]


@patch("cli_agent_orchestrator.backends.registry._backend")
def test_unknown_footer_on_a_dialog_is_not_waiting_but_it_warns(mock_backend, caplog):
    """A shape-only rule (a question, a cursor, numbered rows) cannot tell a dialog from a
    numbered list a user typed into the composer, so it is not used to decide the status. It is
    used to say so: the terminal is not reported waiting, and a warning names the footer."""
    frame = _dialog(UNKNOWN_FOOTER)
    provider = _provider(mock_backend)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        status = provider.get_status_from_screen(frame)
    assert status != TerminalStatus.WAITING_USER_ANSWER
    assert any("ctrl+q to quit the dialog" in w for w in _warnings(caplog))


@patch("cli_agent_orchestrator.backends.registry._backend")
def test_the_unknown_footer_warning_is_given_once_per_footer(mock_backend, caplog):
    frame = _dialog(UNKNOWN_FOOTER)
    provider = _provider(mock_backend)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        provider.get_status_from_screen(frame)
        provider.get_status_from_screen(frame)
    assert len(_warnings(caplog)) == 1


@patch("cli_agent_orchestrator.backends.registry._backend")
def test_the_raw_path_never_warns(mock_backend, caplog):
    """A raw row can be many rows merged, and its text can be a user's own."""
    frame = _dialog(UNKNOWN_FOOTER)
    provider = _provider(mock_backend)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        provider.get_status("\n".join(frame))
        provider.get_status("\x1b[B".join(frame))
    assert _warnings(caplog) == []


@patch("cli_agent_orchestrator.backends.registry._backend")
def test_a_known_footer_and_an_ordinary_screen_do_not_warn(mock_backend, caplog):
    provider = _provider(mock_backend)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        provider.get_status_from_screen(_frame("write_permission_prompt"))
        provider.get_status_from_screen(["⏺ done"] + IDLE)
        # A numbered list a user typed into the composer, with the ordinary idle footer.
        provider.get_status_from_screen(
            [
                "────────────────────────────────────────────────────────",
                "❯ 1. first thing",
                "  2. second thing",
                "────────────────────────────────────────────────────────",
                "  ? for shortcuts",
            ]
        )
    assert _warnings(caplog) == []


@patch("cli_agent_orchestrator.backends.registry._backend")
def test_a_numbered_brief_with_a_changing_status_line_never_warns(mock_backend, caplog):
    """The new TUI echoes a sent message as ``❯ <message>``. A CAO brief that starts ``1. ...`` /
    ``2. ...`` has the rows of a dialog, and a status line that carries a ``·`` and changes (a
    cost or token counter) would make every frame a new footer. The idle prompt box is on screen,
    so there is no dialog: nothing warns, and nothing is remembered."""
    provider = _provider(mock_backend)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        for n in range(200):
            frame = (
                [
                    "❯ 1. Read the failing test",
                    "  2. Fix it",
                    "  3. Run the suite",
                    "",
                    "⏺ Working on it.",
                ]
                + IDLE[:3]
                + [f"  ⏸ manual mode on · ctx:{n}% · ${n}.00"]
            )
            assert provider.get_status_from_screen(frame) != TerminalStatus.WAITING_USER_ANSWER
    assert _warnings(caplog) == []
    assert provider._warned_footers == set()


@patch("cli_agent_orchestrator.backends.registry._backend")
def test_the_same_brief_with_no_prompt_box_is_capped_and_cut(mock_backend, caplog):
    """Without a box the rows are a dialog shape. Even then the set stops at 32 footers and no
    warning is longer than 120 characters of the footer."""
    provider = _provider(mock_backend)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        for n in range(200):
            footer = f"counter {n} · " + "x" * 400
            provider.get_status_from_screen(_dialog(footer))
    assert len(provider._warned_footers) == 32
    assert len(_warnings(caplog)) == 32
    assert all(len(f) <= 120 for f in provider._warned_footers)
    assert all("x" * 121 not in w for w in _warnings(caplog))


def test_the_pattern_is_still_one_regular_expression_for_every_reader():
    """``handoff_approval`` and ``claude_code`` both ``re.search`` this one string."""
    assert isinstance(WAITING_USER_ANSWER_PATTERN, str)
    re.compile(WAITING_USER_ANSWER_PATTERN)


# ---------------------------------------------------------------------------
# The raw pipe-pane stream, fed to ``get_status`` itself
# ---------------------------------------------------------------------------


def _raw(name: str) -> str:
    # Bytes, not text: read_text() turns the stream's carriage returns into newlines.
    return (FIXTURES / name).read_bytes().decode("utf-8")


@patch("cli_agent_orchestrator.backends.registry._backend")
def test_the_recorded_raw_2351_stream_is_waiting_through_get_status(mock_backend):
    """The recorded stream, as ``get_status`` reads it from the monitor's rolling buffer."""
    raw = _raw("claude_code_2351_write_permission_prompt_raw.txt")
    assert "3. \x1b[mNo\x1b[K\r\x1b[B\x1b[K\x1b[B \x1b[38;5;248mtab to amend" in raw
    assert _provider(mock_backend).get_status(raw) == TerminalStatus.WAITING_USER_ANSWER


@patch("cli_agent_orchestrator.backends.registry._backend")
def test_a_stream_that_moves_down_a_row_with_no_carriage_return_is_waiting(mock_backend):
    """The same recorded stream with its carriage returns removed: rows are separated only by
    ESC[B, which ``strip_terminal_escapes`` drops with no gap, so ``3. No`` and the footer arrive
    as one run of text and a line-start anchor never holds. ``get_status`` searches the dialog in
    text where those row moves are newlines (``utils.text.plain_screen_text``), the same helper
    the approval bridge reads the stream with."""
    raw = _raw("claude_code_2351_write_permission_prompt_raw.txt").replace("\r", "")
    assert "No\x1b[K\x1b[B\x1b[K\x1b[B" in raw  # the premise: no newline before the footer
    assert _provider(mock_backend).get_status(raw) == TerminalStatus.WAITING_USER_ANSWER


def test_get_status_and_the_bridge_share_one_normaliser():
    from cli_agent_orchestrator.services.agui.handoff_approval import _plain_text
    from cli_agent_orchestrator.utils.text import plain_screen_text

    raw = _raw("claude_code_2351_write_permission_prompt_raw.txt")
    assert _plain_text(raw) == plain_screen_text(raw)


# ---------------------------------------------------------------------------
# A footer the agent printed, above an idle prompt box
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("footer", ["tab to amend · esc to cancel", "Esc to cancel · Tab to amend"])
@patch("cli_agent_orchestrator.backends.registry._backend")
def test_a_footer_quoted_above_the_idle_prompt_box_is_not_waiting(mock_backend, footer):
    """A line that is exactly a footer, in a code block of the agent's answer, matches the
    pattern by itself. A real dialog replaces the prompt box, so a box below it means the line
    was printed text."""
    frame = [
        "❯ What does the permission footer look like?",
        "",
        "⏺ It looks like this:",
        "",
        f"    {footer}",
        "",
        "",
    ] + IDLE
    provider = _provider(mock_backend)
    assert provider.get_status_from_screen(frame) == TerminalStatus.COMPLETED
    assert provider.get_status("\n".join(frame)) == TerminalStatus.COMPLETED


@patch("cli_agent_orchestrator.backends.registry._backend")
def test_the_same_footer_with_no_box_below_it_is_waiting(mock_backend):
    frame = ["⏺ It looks like this:", "", "    tab to amend · esc to cancel"]
    provider = _provider(mock_backend)
    assert provider.get_status_from_screen(frame) == TerminalStatus.WAITING_USER_ANSWER


# ---------------------------------------------------------------------------
# A narrow pane wraps or cuts the footer
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["write_permission_prompt_wrapped", "write_permission_prompt_cut"])
@patch("cli_agent_orchestrator.backends.registry._backend")
def test_a_wrapped_or_cut_footer_on_a_choice_dialog_is_waiting(mock_backend, name):
    """The wrapped and cut fixtures are the recorded Write dialog with its footer wrapped at 44
    columns and cut with an ellipsis (derived by hand, not recorded). Neither row has both
    phrases; the cursor on numbered choices, no prompt box and a whole ``esc to cancel`` or
    ``tab to amend`` segment do."""
    frame = _frame(name)
    assert _provider(mock_backend).get_status_from_screen(frame) == (
        TerminalStatus.WAITING_USER_ANSWER
    )


@pytest.mark.parametrize(
    "rows",
    [
        # no cursor on a numbered row
        ["⏺ options:", "  1. one", "  2. two", "", " prompt · esc to cancel"],
        # a cursor on one numbered row only
        ["⏺ pick:", " ❯ 1. only", "", " prompt · esc to cancel"],
        # the footer words are in prose, not a whole segment
        [
            " Do you want to proceed?",
            " ❯ 1. Yes",
            "   2. No",
            "",
            " you can press esc to cancel the dialog",
        ],
        [" Do you want to proceed?", " ❯ 1. Yes", "   2. No", "", " press esc to cancel · or wait"],
    ],
)
@patch("cli_agent_orchestrator.backends.registry._backend")
def test_the_wrapped_footer_rule_is_not_a_general_rule(mock_backend, rows):
    assert _provider(mock_backend).get_status_from_screen(rows) != (
        TerminalStatus.WAITING_USER_ANSWER
    )


@patch("cli_agent_orchestrator.backends.registry._backend")
def test_a_numbered_brief_echoed_above_an_idle_box_is_not_a_dialog(mock_backend):
    frame = ["❯ 1. Read the test", "  2. Fix it", "", "⏺ Done."] + IDLE[:3]
    frame += ["  ⏸ manual mode on · esc to cancel"]
    assert (
        _provider(mock_backend).get_status_from_screen(frame) != TerminalStatus.WAITING_USER_ANSWER
    )


# ---------------------------------------------------------------------------
# The three exclusions are what they were: case-sensitive
# ---------------------------------------------------------------------------


def test_the_three_exclusion_patterns_are_unchanged():
    from cli_agent_orchestrator.providers import claude_code as mod

    # #1958 added the repository row (2.1.354 in a git worktree); nothing else changed.
    assert mod.TRUST_PROMPT_PATTERN == r"Yes, I trust this (?:folder|repository)"
    assert mod.BYPASS_PROMPT_PATTERN == r"Yes, I accept"
    assert mod.MODEL_UPGRADE_PROMPT_PATTERN == r"Newer \S+ model available"


@pytest.mark.parametrize(
    "phrase",
    [
        "yes, i accept",
        "yes, i trust this folder",
        "yes, i trust this repository",
        "newer opus model available",
    ],
)
@patch("cli_agent_orchestrator.backends.registry._backend")
def test_a_write_preview_with_a_lower_case_phrase_stays_waiting(mock_backend, phrase):
    """The dialog shows the file's contents, so a file that contains one of the exclusion phrases
    in another case must not hide the dialog."""
    frame = _frame("write_permission_prompt")
    frame.insert(frame.index(" Do you want to create hello.txt?") - 3, f"  1 {phrase}")
    provider = _provider(mock_backend)
    assert provider.get_status_from_screen(frame) == TerminalStatus.WAITING_USER_ANSWER
    assert provider.get_status("\n".join(frame)) == TerminalStatus.WAITING_USER_ANSWER


# ---------------------------------------------------------------------------
# What the 2.1.310 arms and the raw window still do
# ---------------------------------------------------------------------------


@patch("cli_agent_orchestrator.backends.registry._backend")
def test_the_recorded_raw_stream_followed_by_row_clears_is_still_waiting(mock_backend):
    """Clearing rows below a dialog that shrank (ESC[K ESC[B, eight times) adds blank rows after
    the footer. The window is the last six NON-BLANK rows, so the footer is still in it."""
    raw = _raw("claude_code_2351_write_permission_prompt_raw.txt") + "\x1b[K\x1b[B" * 8
    assert _provider(mock_backend).get_status(raw) == TerminalStatus.WAITING_USER_ANSWER


@patch("cli_agent_orchestrator.backends.registry._backend")
def test_the_2310_literal_footer_still_matches_in_the_middle_of_a_row(mock_backend):
    """A raw stream that places the footer with a cursor move above column 1 leaves it in the
    middle of a merged row. The 2.1.310 literal arm needs no line start."""
    raw = "Do you want to proceed?\n ❯ 1. Yes\n   2. No\n   3. No Esc to cancel · Tab to amend"
    assert re.search(WAITING_USER_ANSWER_PATTERN, raw)
    assert _provider(mock_backend).get_status(raw) == TerminalStatus.WAITING_USER_ANSWER


# ---------------------------------------------------------------------------
# Cost
# ---------------------------------------------------------------------------


def test_the_line_start_runs_are_possessive():
    """``^[ \\t]*+`` cannot give back its spaces to the lookaheads, so a long line of spaces
    that does not match costs one pass, not spaces x length."""
    assert WAITING_USER_ANSWER_PATTERN.count("^[ \\t]*+") == 2
    assert re.search(WAITING_USER_ANSWER_PATTERN, " " * 50_000 + "tab to amend") is None
    assert re.search(WAITING_USER_ANSWER_PATTERN, " " * 50_000 + "x · esc to cancel") is None


# ---------------------------------------------------------------------------
# Plan approval, which the capture also showed
# ---------------------------------------------------------------------------


@patch("cli_agent_orchestrator.backends.registry._backend")
def test_plan_approval_is_waiting_on_both_paths(mock_backend):
    """The raw path has a plan rule. The screen path has none, but the dialog is a choice dialog
    with no prompt box on screen and a footer whose ``esc to cancel`` stands alone, which is the
    same shape rule that reads a wrapped or cut permission footer."""
    frame = _frame("plan_approval")
    provider = _provider(mock_backend)
    assert provider.get_status("\n".join(frame)) == TerminalStatus.WAITING_USER_ANSWER
    assert provider.get_status_from_screen(frame) == TerminalStatus.WAITING_USER_ANSWER


# ---------------------------------------------------------------------------
# Project review of PR 1783 (f80c1483): F7, F9, F10, F11
# ---------------------------------------------------------------------------

_FOOTER = "tab to amend · ctrl+x r to report unwanted prompt · esc to cancel"


def _word_wrapped(width: int, footer: str = _FOOTER) -> list:
    """The recorded Write dialog with its footer word-wrapped at ``width`` columns, a one-column
    indent kept on every row. Hand-made: the rows above the footer are the recorded ones."""
    frame = _frame("write_permission_prompt")
    rows = frame[: frame.index(f" {_FOOTER}")]
    wrapped = textwrap.wrap(footer, width - 1, initial_indent=" ", subsequent_indent=" ")
    return rows + wrapped + [""]


# F7: the trust, bypass and model-upgrade exclusion window ---------------------------------

_STARTUP_DIALOGS = {
    "trust": "\n".join(_frame("workspace_trust_dialog")).rstrip("\n"),
    "bypass": (
        " WARNING: Claude Code running in Bypass Permissions mode\n\n"
        " ❯ 1. No, exit\n   2. Yes, I accept\n\n enter to confirm · esc to cancel"
    ),
    "upgrade": (
        "Newer Opus model available\nCurrently pinned: Opus 4.6\n"
        "Update settings to use Opus 5? Claude Code will restart to apply.\n"
        "❯ 1. Yes\n  2. No\nEnter to confirm · Esc to cancel"
    ),
}


@pytest.mark.parametrize("blank_rows", [0, 6, 12, 13, 14, 30])
@pytest.mark.parametrize("name", list(_STARTUP_DIALOGS))
@patch("cli_agent_orchestrator.backends.registry._backend")
def test_a_startup_dialog_followed_by_blank_rows_is_not_waiting_on_the_raw_path(
    mock_backend, name, blank_rows
):
    """The footer stays in the match window (the last six non-blank rows) however many blank
    rows follow it, so the exclusion window has to be cut from the same non-blank rows. Cut
    from the last 15 lines, the trust row fell out of it at 13 blank rows."""
    raw = _STARTUP_DIALOGS[name] + "\n" * (blank_rows + 1)
    assert _provider(mock_backend).get_status(raw) != TerminalStatus.WAITING_USER_ANSWER


@pytest.mark.parametrize("blank_rows", [0, 13, 30])
@patch("cli_agent_orchestrator.backends.registry._backend")
def test_a_permission_dialog_followed_by_blank_rows_is_still_waiting_on_the_raw_path(
    mock_backend, blank_rows
):
    raw = "\n".join(_frame("write_permission_prompt")).rstrip("\n") + "\n" * (blank_rows + 1)
    assert _provider(mock_backend).get_status(raw) == TerminalStatus.WAITING_USER_ANSWER


# F9: a footer wrapped just after its last separator ----------------------------------------


@pytest.mark.parametrize("width", [53, 54, 55, 56])
@patch("cli_agent_orchestrator.backends.registry._backend")
def test_a_footer_wrapped_after_its_last_separator_is_waiting(mock_backend, width):
    """From 53 to 56 columns the word wrap leaves ``esc to cancel`` alone on the last row."""
    frame = _word_wrapped(width)
    assert [r for r in frame if r][-1].strip() == "esc to cancel", frame[-4:]
    assert _provider(mock_backend).get_status_from_screen(frame) == (
        TerminalStatus.WAITING_USER_ANSWER
    )
    assert classify_reason("claude_code", "\n".join(frame)) == "claude-code:permission_request"


@pytest.mark.parametrize("width", [57, 58, 59, 60, 61, 62, 63, 64, 65, 66])
@patch("cli_agent_orchestrator.backends.registry._backend")
def test_a_footer_wrapped_inside_its_last_hint_is_waiting(mock_backend, width):
    """From 57 columns up the wrap falls inside ``esc to cancel`` (``to cancel`` or ``cancel``
    on the last row), so the footer is the last two rows read together."""
    frame = _word_wrapped(width)
    assert [r for r in frame if r][-1].strip() in ("to cancel", "cancel"), frame[-4:]
    assert _provider(mock_backend).get_status_from_screen(frame) == (
        TerminalStatus.WAITING_USER_ANSWER
    )
    assert classify_reason("claude_code", "\n".join(frame)) == "claude-code:permission_request"


@pytest.mark.parametrize("width", [54, 58, 61])
@patch("cli_agent_orchestrator.backends.registry._backend")
def test_the_2_1_310_order_wrapped_before_or_inside_tab_to_amend_is_waiting(mock_backend, width):
    frame = _word_wrapped(
        width, "esc to cancel · ctrl+x r to report unwanted prompt · tab to amend"
    )
    assert [r for r in frame if r][-1].strip() in ("tab to amend", "to amend", "amend"), frame[-4:]
    assert _provider(mock_backend).get_status_from_screen(frame) == (
        TerminalStatus.WAITING_USER_ANSWER
    )


@pytest.mark.parametrize(
    "last", [" to cancel", " you can press esc to cancel", " cancel", " esc to cancel the dialog"]
)
@patch("cli_agent_orchestrator.backends.registry._backend")
def test_a_last_row_with_no_footer_row_above_it_is_not_the_wrapped_footer(mock_backend, last):
    """The row above is an option, not the first half of a footer, so nothing is joined."""
    frame = _frame("write_permission_prompt")
    frame = frame[: frame.index(f" {_FOOTER}")] + [last]
    assert _provider(mock_backend).get_status_from_screen(frame) != (
        TerminalStatus.WAITING_USER_ANSWER
    )


@patch("cli_agent_orchestrator.backends.registry._backend")
def test_a_choice_dialog_whose_last_row_is_an_option_has_no_footer_shape(mock_backend):
    """The recorded Write dialog cut before its footer row ends in ``3. No``: the cursor is on a
    numbered row and there are three options, but no footer has been drawn yet. The last row is
    an option, so it is not a footer even when its text holds a ``·`` (a footer is told by that
    separator). Without the check the row is returned as the footer, and the status reads it."""
    frame = _frame("write_permission_prompt")
    frame = [r for r in frame[: frame.index(f" {_FOOTER}")] if r.strip()]
    assert frame[-1].strip() == "3. No"  # the premise: the last row is a numbered option
    frame[-1] = "   3. No · keep asking"
    assert ClaudeCodeProvider._choice_dialog_shape(frame) is None
    assert _provider(mock_backend).get_status_from_screen(frame) != (
        TerminalStatus.WAITING_USER_ANSWER
    )


@pytest.mark.parametrize("width", range(44, 71))
@patch("cli_agent_orchestrator.backends.registry._backend")
def test_word_wrapped_footers_at_every_width_agree_with_their_reason(mock_backend, width):
    """The status and the AG-UI reason are one answer, wrapped or not."""
    frame = _word_wrapped(width)
    waiting = _provider(mock_backend).get_status_from_screen(frame) == (
        TerminalStatus.WAITING_USER_ANSWER
    )
    reason = classify_reason("claude_code", "\n".join(frame))
    assert waiting == (reason == "claude-code:permission_request"), (width, frame[-4:])


# F10: classify_reason gives the status's answer for a wrapped or cut footer -------------------


@pytest.mark.parametrize("name", ["write_permission_prompt_wrapped", "write_permission_prompt_cut"])
@patch("cli_agent_orchestrator.backends.registry._backend")
def test_classify_reason_reads_a_wrapped_or_cut_footer_like_the_status(mock_backend, name):
    frame = _frame(name)
    assert _provider(mock_backend).get_status_from_screen(frame) == (
        TerminalStatus.WAITING_USER_ANSWER
    )
    assert classify_reason("claude_code", "\n".join(frame)) == "claude-code:permission_request"


# F11: narrow-pane renderings made from the recorded stream ------------------------------------


def _render_recorded_stream_at(width: int) -> list:
    """Feed the recorded 2.1.351 Write stream to CAO's own pyte renderer at ``width`` columns.

    This is the recorded bytes drawn by a terminal ``width`` columns wide: the terminal wraps
    every row at the last column, so the rails, option 2 and the footer all wrap, which a
    hand-made fixture with only the footer wrapped does not. It is not what Claude Code itself
    draws in a pane that narrow (Ink would lay the rows out again, word by word); no such
    capture exists. The stream was drawn for a wide pane, so rows below a wrapped one are also
    indented by the columns the wrap used.
    """
    from cli_agent_orchestrator.services.status_monitor import StatusMonitor

    raw = (FIXTURES / "claude_code_2351_write_permission_prompt_raw.txt").read_text("utf-8")
    with (
        patch("cli_agent_orchestrator.services.status_monitor.PYTE_SCREEN_COLS", width),
        patch("cli_agent_orchestrator.services.status_monitor.PYTE_SCREEN_ROWS", 60),
    ):
        monitor = StatusMonitor()
        monitor._feed_screen_locked("t", raw)
        lines, _ = monitor._screen_lines("t")
    return [ln.rstrip() for ln in (lines or []) if ln.strip()]


@pytest.mark.parametrize("width", [44, 52])
@patch("cli_agent_orchestrator.backends.registry._backend")
def test_the_recorded_stream_rendered_at_a_narrow_width_is_waiting(mock_backend, width):
    rows = _render_recorded_stream_at(width)
    assert all(len(r) <= width for r in rows)
    assert "❯ 1. Yes" in "\n".join(rows)
    assert not any(_FOOTER in r for r in rows), "the footer must have been wrapped"
    assert _provider(mock_backend).get_status_from_screen(rows) == (
        TerminalStatus.WAITING_USER_ANSWER
    )
    assert classify_reason("claude_code", "\n".join(rows)) == "claude-code:permission_request"


@pytest.mark.parametrize("width", range(40, 72))
@patch("cli_agent_orchestrator.backends.registry._backend")
def test_the_recorded_stream_at_every_width_has_one_answer_for_status_and_reason(
    mock_backend, width
):
    """A character-wrapped footer can split inside the word ``cancel`` (``el``, ``cel`` or ``l``
    on the last row), and then nothing recognises it: a known gap, so this pins only that the
    status and the reason do not disagree. ``to cancel`` alone on the last row is recognised
    now (the last two rows are read together), so it is no longer an example of the gap."""
    rows = _render_recorded_stream_at(width)
    waiting = _provider(mock_backend).get_status_from_screen(rows) == (
        TerminalStatus.WAITING_USER_ANSWER
    )
    reason = classify_reason("claude_code", "\n".join(rows[-25:]))
    assert waiting == (reason == "claude-code:permission_request"), (width, rows[-3:])
