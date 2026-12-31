"""#896 case 2: a dialog the backend's native status did not report.

On the herdr backends CAO does not read the screen to decide status: the
provider returns herdr's own agent state. herdr has reported ``idle`` and
``done`` with a Claude Code dialog open (herdrdev/herdr#4573, #5741), so the
#973 guard, which tests the status, saw a ready terminal and the inbox message
was typed into the dialog: the paste was swallowed and the trailing Enter
selected the highlighted option.

The backstop under test reads the pane once before typing orchestrated input
and asks the provider whether a user-answer dialog is on screen
(``BaseProvider.shows_user_answer_dialog``).

Frames. ``claude_code_896_herdr_*`` in test/providers/fixtures are what CAO
itself read in a live run (Claude Code 2.1.330, herdr 0.9.5): the output of
``herdr pane read <pane> --source recent --lines 50 --format text`` with the
dialog open, scrubbed of a user name and an organisation banner at unchanged
line lengths. They cover every AskUserQuestion page seen there, in a named and
an unnamed session, plan approval, and ready panes. The two permission prompts
and their ready pane are the ``tmux capture-pane`` fixtures of 2.1.310.

That run found two pages the first version of this check did not recognise, and
typed a message into one of them: the footer of a multi-question page without
previews, and the "Review your answers" page, which has no footer at all.
``TestLiveMisses`` pins both.
"""

from __future__ import annotations

import threading
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, Iterator, List, Optional
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from cli_agent_orchestrator.backends.herdr_backend import HerdrBackend
from cli_agent_orchestrator.models.inbox import InboxMessage, MessageStatus, OrchestrationType
from cli_agent_orchestrator.models.terminal import (
    TerminalInputBlockedError,
    TerminalInputBlockedReason,
    TerminalStatus,
)
from cli_agent_orchestrator.providers.base import BaseProvider
from cli_agent_orchestrator.providers.claude_code import ClaudeCodeProvider
from cli_agent_orchestrator.providers.codex import CodexProvider
from cli_agent_orchestrator.services import terminal_service as ts
from cli_agent_orchestrator.services.inbox_service import InboxService

FIXTURES = Path(__file__).parent.parent / "providers" / "fixtures"
MESSAGE = "MSG1: refactor module A so the retry policy lives in one place"


@pytest.fixture(autouse=True)
def _no_pane_check_hold_crosses_a_test():
    """The hold episodes are module state in terminal_service: start and end clean."""
    with ts._pane_check_holding_lock:
        ts._pane_check_holding.clear()
    yield
    with ts._pane_check_holding_lock:
        ts._pane_check_holding.clear()


def _fixture(name: str) -> str:
    return (FIXTURES / f"{name}.txt").read_text(encoding="utf-8")


def _herdr(shape: str) -> str:
    return _fixture(f"claude_code_896_herdr_{shape}")


def _cut_chat_dialog(shape: str, height: int) -> list[str]:
    """Cut existing captures to phone height. No capture shows these exact screens."""
    rows = _herdr(shape).rstrip("\n").split("\n")[-height:]
    if shape != "named_session_focus_chat":
        # The preview captures have the cursor on choice 1, above the cut.
        chat = rows.index("  Chat about this")
        rows[chat] = "❯ Chat about this"
    return rows


# Every dialog page captured through herdr. "named_session" frames have the
# session-name rule under the dialog, which moves the footer off the last row.
HERDR_DIALOG_SHAPES = [
    "single_question",
    "preview",
    "two_question_page1",
    "two_question_page2",
    "review_page",
    "named_session_single",
    "named_session_focus_type_something",
    "named_session_focus_chat",
    "named_session_typed_in_other",
    "named_session_preview",
    "named_session_two_question_preview_page1",
    "named_session_two_question_preview_page2",
    "review_page_named_session",
    "plan_approval",
]
HERDR_READY_SHAPES = ["idle", "finished_turn", "named_session_idle"]

DIALOG_PANES = {
    "bash_permission_prompt": _fixture("claude_code_310_bash_permission_prompt"),
    "write_permission_prompt": _fixture("claude_code_310_write_permission_prompt"),
    **{f"herdr_{shape}": _herdr(shape) for shape in HERDR_DIALOG_SHAPES},
}
ASK_USER_QUESTION = "herdr_single_question"
PLAN_APPROVAL = "herdr_plan_approval"
# The two pages the live run showed the first version of the check missing.
TWO_QUESTION_FOOTER = "herdr_two_question_page1"
REVIEW_PAGE_NAMED = "herdr_review_page_named_session"

# test_claude_code_unit.py::TestClaudeCodeDialogDetection::
# test_agent_prose_with_nav_text_in_footer_false_waiting (strict xfail there).
PROSE_IN_FOOTER_WINDOW = (
    "⏺ The dialog shows:\n"
    "Enter to select · ↑/↓ to navigate · Esc to cancel\n"
    "────────────────────────\n"
    "❯ "
)

# What an agent that had just described the dialogs would leave in its reply.
# The last three blocks are the wording #896's live run added to the detection.
_DIALOG_PROSE = [
    "● The dialog shows:",
    "  Enter to select · ↑/↓ to navigate · Esc to cancel",
    "  Would you like to proceed?",
    "  Esc to cancel · Tab to amend",
    "  Enter to select · Tab/Arrow keys to navigate · Esc to cancel",
    "  Review your answers",
    "   ● Pick a color:",
    "     → Red",
    "  ❯ 1. Submit answers",
    "    2. Cancel",
]


def _prose_above_idle_prompt(fixture: str, prose: List[str], rows_above_prompt: int) -> str:
    """``prose`` spliced into a real ready pane, ``rows_above_prompt`` rows above
    the top rail of its input box."""
    rows = fixture.rstrip("\n").split("\n")
    top_rail = max(i for i, row in enumerate(rows) if row.startswith("────")) - 2
    assert rows[top_rail].startswith("────") and rows[top_rail + 1].startswith("❯")
    at = top_rail - rows_above_prompt
    return "\n".join(rows[:at] + prose + rows[at:])


READY_PANES = {
    "startup_idle": _fixture("claude_code_865_startup_idle"),
    "idle_after_permission": _fixture("claude_code_310_permission_idle_after"),
    "turn_ended": _fixture("claude_code_865_turn_ended"),
    **{f"herdr_{shape}": _herdr(shape) for shape in HERDR_READY_SHAPES},
    # Far up the transcript, and then as the newest output, directly above the
    # input box, where all of it is inside every bottom region the detection reads.
    "dialog_wording_in_transcript": _prose_above_idle_prompt(
        _herdr("finished_turn"), _DIALOG_PROSE, 16
    ),
    "dialog_wording_directly_above_prompt": _prose_above_idle_prompt(
        _herdr("finished_turn"), _DIALOG_PROSE, 0
    ),
    "dialog_wording_directly_above_prompt_named_session": _prose_above_idle_prompt(
        _herdr("named_session_idle"), _DIALOG_PROSE, 0
    ),
}


_RAIL = "─" * 60
# Ordinary screens with the words of a dialog. The rule for agents' messages, which are
# tried again, reads each of them as a dialog.
LOOKALIKE_PANES = {
    "footer_words_above_an_unboxed_prompt": "● Move through the list with\n  ↑/↓ to navigate\n❯ ",
    "footer_words_while_it_works": "● Move through the list with\n  ↑/↓ to navigate\n\n✻ Thinking…",
    "footer_words_as_the_last_row": "● The help says:\n  Enter to select · ↑/↓ to navigate",
    "draft_with_footer_words": f"● Done.\n\n{_RAIL}\n❯ say ↑/↓ to navigate there\n{_RAIL}\n  Sonnet 5",
    "numbered_draft_with_footer_words": (
        f"● Done.\n\n{_RAIL}\n❯ 1. fix the label\n  2. say ↑/↓ to navigate\n{_RAIL}\n  Sonnet 5"
    ),
    "numbered_draft_in_a_named_session": (
        f"● Done.\n\n{_RAIL}\n❯ 1. fix the label\n  2. say ↑/↓ to navigate\n{_RAIL} add-readme ─"
    ),
    "draft_that_starts_at_2_in_a_named_session": (
        f"● Done.\n\n{_RAIL}\n❯ 2. fix the label\n  3. say ↑/↓ to navigate\n{_RAIL} add-readme ─"
    ),
    "draft_that_starts_at_2_below_a_list": (
        f"● Two points:\n  1. label\n  2. text\n\n{_RAIL}\n❯ 2. fix the label\n"
        f"  3. say ↑/↓ to navigate\n{_RAIL} add-readme ─"
    ),
    "quoted_end_of_a_preview_while_it_works": (
        f"● It ends with:\n{_RAIL}\n  Chat about this\n"
        "Enter to select · ↑/↓ to navigate · Esc to cancel\n\n✻ Thinking…"
    ),
    "quoted_dialog_while_it_works": (
        "● The dialog was:\n  Pick a color:\n  ❯ 1. Red\n    2. Blue\n"
        "  Enter to select · ↑/↓ to navigate · Esc to cancel\n\n✻ Thinking…"
    ),
    "quoted_dialog_above_an_unboxed_prompt": (
        "● The dialog was:\n  Pick a color:\n  ❯ 1. Red\n    2. Blue\n"
        "  Enter to select · ↑/↓ to navigate · Esc to cancel\n❯ "
    ),
    "numbered_turn_then_output": (
        "❯ 1. read the help\n  2. quote it\n● It says:\n  ↑/↓ to navigate\n\n✻ Thinking…"
    ),
    "plan_words_above_an_unboxed_prompt": ("● Would you like to proceed?\n  1. Yes\n  2. No\n❯ "),
}
# Every captured dialog in the fixtures that the detection sees, also those of newer versions.
CAPTURED_DIALOGS = {
    path.stem: text
    for path in sorted(FIXTURES.glob("claude_code_*.txt"))
    if ClaudeCodeProvider("t", "s", "w").shows_user_answer_dialog(
        text := path.read_text(encoding="utf-8")
    )
}


def _claude() -> ClaudeCodeProvider:
    return ClaudeCodeProvider("term-1", "cao-session", "developer-abcd")


def _backend(pane: Any, *, native: Optional[TerminalStatus], event_inbox: bool = True) -> MagicMock:
    """A backend double. ``event_inbox=True`` with a native status is herdr's shape."""
    backend = MagicMock()
    backend.supports_event_inbox.return_value = event_inbox
    backend.event_inbox_confirms_submit.return_value = False
    backend.get_native_status.return_value = native
    if isinstance(pane, BaseException):
        backend.get_history.side_effect = pane
    else:
        backend.get_history.return_value = pane
    return backend


def _screen_reads(backend: MagicMock) -> List[Any]:
    """The backstop's reads: the only caller here that asks for the visible screen."""
    return [c for c in backend.get_history.call_args_list if c.kwargs.get("visible_only")]


@contextmanager
def _terminal(
    provider: Any, backend: MagicMock, status: Optional[TerminalStatus] = None
) -> Iterator[MagicMock]:
    """Patch ``dispatch_input``'s collaborators around one provider and one backend.

    With ``status`` None the monitor answers the way StatusMonitor.get_status
    does on an event-inbox backend: by asking the provider, which returns the
    backend's native state without looking at the pane. That is the path the bug
    lives on, so the tests go through it and not through a canned status.
    """
    monitor = MagicMock()
    monitor.output_generation.return_value = 7
    if status is None:
        monitor.get_status.side_effect = lambda _tid: provider.get_status("")
    else:
        monitor.get_status.return_value = status
    with ExitStack() as stack:
        stack.enter_context(patch("cli_agent_orchestrator.backends.registry._backend", backend))
        stack.enter_context(patch.object(ts, "status_monitor", monitor))
        stack.enter_context(
            patch.object(
                ts,
                "get_terminal_metadata",
                return_value={
                    "tmux_session": "cao-session",
                    "tmux_window": "developer-abcd",
                    "provider": "claude_code",
                },
            )
        )
        stack.enter_context(
            patch.object(ts.provider_manager, "get_provider", return_value=provider)
        )
        stack.enter_context(patch.object(ts, "inject_memory_context", side_effect=lambda m, *a: m))
        stack.enter_context(patch.object(ts, "update_last_active"))
        yield monitor


def _assert_refused(backend: MagicMock, **dispatch: Any) -> None:
    with pytest.raises(TerminalInputBlockedError, match="waiting for a user answer") as exc:
        ts.dispatch_input("term-1", MESSAGE, **dispatch)
    assert exc.value.reason is TerminalInputBlockedReason.WAITING_USER_ANSWER
    backend.send_keys.assert_not_called()
    backend.send_special_key.assert_not_called()


class TestProviderDialogCheck:
    """``shows_user_answer_dialog``: the provider's own detection, on a pane read."""

    def test_default_is_cannot_tell(self):
        assert BaseProvider.shows_user_answer_dialog(MagicMock(), DIALOG_PANES[PLAN_APPROVAL]) is (
            False
        )

    @pytest.mark.parametrize("name", sorted(DIALOG_PANES))
    def test_claude_code_sees_each_dialog(self, name):
        assert _claude().shows_user_answer_dialog(DIALOG_PANES[name]) is True

    @pytest.mark.parametrize("name", sorted(READY_PANES))
    def test_claude_code_does_not_see_a_dialog_on_a_ready_pane(self, name):
        assert _claude().shows_user_answer_dialog(READY_PANES[name]) is False

    @pytest.mark.parametrize("pane", ["", "\n\n   \n"])
    def test_blank_pane_is_not_a_dialog(self, pane):
        assert _claude().shows_user_answer_dialog(pane) is False

    def test_plan_approval_is_seen_only_by_the_buffer_path_detection(self):
        """Why the method reuses get_status's detection, not get_status_from_screen (#405)."""
        provider = _claude()
        rows = DIALOG_PANES[PLAN_APPROVAL].split("\n")
        assert provider.get_status_from_screen(rows) != TerminalStatus.WAITING_USER_ANSWER
        assert provider.shows_user_answer_dialog(DIALOG_PANES[PLAN_APPROVAL]) is True

    @pytest.mark.parametrize("name", sorted(DIALOG_PANES))
    def test_agrees_with_get_status_on_the_real_dialog_captures(self, name):
        """One definition: the method and the tmux buffer path cannot disagree."""
        backend = _backend("", native=None, event_inbox=False)
        with patch("cli_agent_orchestrator.backends.registry._backend", backend):
            assert _claude().get_status(DIALOG_PANES[name]) == TerminalStatus.WAITING_USER_ANSWER

    @pytest.mark.parametrize("name", sorted(READY_PANES))
    def test_agrees_with_get_status_on_the_ready_panes(self, name):
        backend = _backend("", native=None, event_inbox=False)
        with patch("cli_agent_orchestrator.backends.registry._backend", backend):
            assert _claude().get_status(READY_PANES[name]) != TerminalStatus.WAITING_USER_ANSWER

    def test_startup_trust_dialog_is_excluded_as_in_get_status(self):
        """Parity with the status guard: ``initialize`` answers this one itself."""
        pane = _fixture("claude_code_1277_resume_trust_dialog")
        assert _claude().shows_user_answer_dialog(pane) is False

    @pytest.mark.xfail(
        reason="Inherited from get_status (#405 residual, strict xfail in "
        "test_claude_code_unit.py): prose quoting the footer inside the last 6 "
        "rows reads as a dialog. Here that holds a message; it does not lose one.",
        strict=True,
    )
    def test_prose_quoting_the_footer_in_the_last_six_rows(self):
        assert _claude().shows_user_answer_dialog(PROSE_IN_FOOTER_WINDOW) is False


@pytest.mark.parametrize("height", [12, 9, 5])
@pytest.mark.parametrize("shape", ["named_session_focus_chat", "preview", "named_session_preview"])
def test_cut_dialog_is_certain_with_the_cursor_on_chat(shape, height):
    rows = _cut_chat_dialog(shape, height)
    if shape == "named_session_focus_chat" and height == 12:
        assert any(row.startswith("  1. ") for row in rows)
    else:
        assert not any(row.startswith("  1. ") for row in rows)
    assert _claude().user_answer_dialog_is_certain("\n".join(rows)) is True


@pytest.mark.parametrize("missing_row", ["rail", "footer"])
def test_cut_dialog_needs_its_rail_and_footer_even_with_other_choices_visible(missing_row):
    rows = _cut_chat_dialog("named_session_focus_chat", 9)
    assert any(row.startswith("  2. ") for row in rows)
    chat = rows.index("❯ 4. Chat about this")
    del rows[chat - 1 if missing_row == "rail" else chat + 2]
    assert _claude().user_answer_dialog_is_certain("\n".join(rows)) is False


@pytest.mark.parametrize("later_row", ["❯ draft", "● An answer", "✻ Thinking…", _RAIL])
def test_cut_chat_dialog_is_uncertain_if_the_screen_moved_on(later_row):
    rows = _cut_chat_dialog("preview", 12)
    assert _claude().user_answer_dialog_is_certain("\n".join([*rows, later_row])) is False


def _last_reply_above_idle_prompt(reply: List[str]) -> str:
    """A real ready pane whose newest output, directly above the input box, is ``reply``."""
    return _prose_above_idle_prompt(_herdr("finished_turn"), reply, 0)


class TestLiveMisses:
    """The two pages the live run on Claude Code 2.1.330 showed the check missing.

    Each pair of tests is the regression and its false-positive bound. The
    regressions fail on 0edfce1d, where the pane check exists but does not know
    these pages.
    """

    def test_review_page_in_a_named_session_is_refused_and_nothing_is_typed(self):
        """THE LIVE MISS. herdr said ``idle`` on this exact frame; CAO typed the
        message into it and the Enter submitted the answers."""
        provider = _claude()
        backend = _backend(DIALOG_PANES[REVIEW_PAGE_NAMED], native=TerminalStatus.IDLE)
        with _terminal(provider, backend) as monitor:
            assert monitor.get_status("term-1") == TerminalStatus.IDLE
            _assert_refused(backend, orchestration_type=OrchestrationType.SEND_MESSAGE)
        assert len(_screen_reads(backend)) == 1

    def test_two_question_footer_is_refused_and_nothing_is_typed(self):
        """``Enter to select · Tab/Arrow keys to navigate · Esc to cancel``."""
        provider = _claude()
        backend = _backend(DIALOG_PANES[TWO_QUESTION_FOOTER], native=TerminalStatus.IDLE)
        with _terminal(provider, backend) as monitor:
            assert monitor.get_status("term-1") == TerminalStatus.IDLE
            _assert_refused(backend, orchestration_type=OrchestrationType.SEND_MESSAGE)
        assert len(_screen_reads(backend)) == 1

    def test_review_page_layout_the_region_has_to_cover(self):
        """Why the review page is counted in non-blank rows, pinned on the capture.

        Named session: 8 blank rows and the session-name rule sit under the
        choices, so the heading is 18 screen rows from the bottom, outside both
        the 6-row footer window and the 15-row plan-approval region.
        """
        rows = DIALOG_PANES[REVIEW_PAGE_NAMED].rstrip().split("\n")
        from_bottom = {row.strip(): len(rows) - i for i, row in enumerate(rows)}
        assert from_bottom["Review your answers"] == 18
        assert from_bottom["❯ 1. Submit answers"] == 11
        assert from_bottom["2. Cancel"] == 10
        assert "add-readme-file" in rows[-1]
        non_blank = [row for row in rows if row.strip()]
        assert [row.strip() for row in non_blank[-8:-1]] == [
            "Review your answers",
            "● Which layout is better?",
            "→ Sidebar",
            "● Which theme is better?",
            "→ Light",
            "❯ 1. Submit answers",
            "2. Cancel",
        ]

    def test_review_page_with_the_cursor_on_cancel(self):
        """Down-arrow moves the cursor; the page is as live as before."""
        pane = DIALOG_PANES[REVIEW_PAGE_NAMED]
        moved = pane.replace("❯ 1. Submit answers", "  1. Submit answers").replace(
            "  2. Cancel", "❯ 2. Cancel"
        )
        assert moved != pane
        assert _claude().shows_user_answer_dialog(moved) is True

    @pytest.mark.parametrize(
        "reply",
        [
            # The phrases, as an agent mentions them.
            ["● Use Tab/Arrow keys to navigate, then Review your answers and Submit answers."],
            ["● Review your answers", "  1. Submit answers", "  2. Cancel"],
            # A list with the two labels but no heading.
            ["● Pick one:", "  ❯ 1. Submit answers", "    2. Cancel"],
            # The heading and the labels, not as the two numbered choices.
            ["● Review your answers", "  - Submit answers", "  - Cancel"],
            # The whole page quoted, cursor and all: the input box is under it.
            [
                "● The last page reads:",
                "  Review your answers",
                "   ● Pick a color:",
                "     → Red",
                "  ❯ 1. Submit answers",
                "    2. Cancel",
            ],
        ],
        ids=["phrases", "no-cursor", "no-heading", "not-numbered", "quoted-page"],
    )
    def test_new_wording_as_the_last_reply_above_an_idle_prompt_is_delivered(self, reply):
        pane = _last_reply_above_idle_prompt(reply)
        assert _claude().shows_user_answer_dialog(pane) is False
        backend = _backend(pane, native=TerminalStatus.IDLE)
        with _terminal(_claude(), backend):
            ts.dispatch_input("term-1", MESSAGE, orchestration_type=OrchestrationType.SEND_MESSAGE)
        backend.send_keys.assert_called_once()

    def test_a_user_turn_that_says_review_your_answers_is_not_the_heading(self):
        pane = _last_reply_above_idle_prompt(
            ["❯ Review your answers", "", "● ❯ 1. Submit answers", "    2. Cancel"]
        )
        assert _claude().shows_user_answer_dialog(pane) is False

    # Was a strict xfail (the same class as the '↑/↓ to navigate' residual, #405): a reply whose
    # LAST row quotes the whole multi-question footer sits in the 6-row footer window of an idle
    # prompt, and a footer was recognised by its text alone. A footer row is no longer waiting when
    # an idle prompt box is drawn below it (a real dialog replaces the box, see ``_footer_waiting``),
    # so a quoted footer above the idle box is delivered.
    def test_whole_two_question_footer_quoted_on_the_last_row_of_a_reply(self):
        pane = _last_reply_above_idle_prompt(
            [
                "● The footer reads:",
                "  Enter to select · Tab/Arrow keys to navigate · Esc to cancel",
            ]
        )
        assert _claude().shows_user_answer_dialog(pane) is False

    @pytest.mark.xfail(
        reason="The review page has no footer, so it is recognised by structure, and "
        "a verbatim quote of the page (heading, the two numbered choices, the "
        "cursor) with NOTHING under it is that structure. An idle Claude Code "
        "always draws its input box under the reply, which is the case "
        "test_new_wording_as_the_last_reply_above_an_idle_prompt_is_delivered[quoted-page] "
        "shows is delivered; this frame needs the quote to be the last thing on "
        "screen. Cost: the message is held until the screen changes, which for an "
        "idle agent means until someone types into it; it is not lost.",
        strict=True,
    )
    def test_review_page_quoted_verbatim_with_nothing_under_it(self):
        rows = _herdr("finished_turn").rstrip("\n").split("\n")[:24]
        pane = "\n".join(
            rows
            + [
                "",
                "● The last page reads:",
                "  Review your answers",
                "   ● Pick a color:",
                "     → Red",
                "  ❯ 1. Submit answers",
                "    2. Cancel",
            ]
        )
        assert _claude().shows_user_answer_dialog(pane) is False


def _is_session_name_rule(row: str) -> bool:
    return row.startswith("────") and row.rstrip().endswith(" add-readme-file ─")


def _padded_above_session_rule(pane: str, blank_rows: int) -> str:
    """A real named-session capture with ``blank_rows`` more blank rows above its rule."""
    rows = pane.rstrip("\n").split("\n")
    assert _is_session_name_rule(rows[-1])
    return "\n".join(rows[:-1] + [""] * blank_rows + rows[-1:])


def _mixed_height_second_page() -> str:
    """Question 2 of a call whose question 1 was taller, in a named session.

    Built from two real captures, not captured: the transcript and the session
    rule of ``named_session_two_question_preview_page1`` (a 19-row preview page)
    around the dialog rows of ``two_question_page2`` (13 rows, no preview),
    padded by the 6 rows of difference where Claude Code puts them, under the
    footer and above the rule.
    """
    tall = _herdr("named_session_two_question_preview_page1").rstrip("\n").split("\n")
    short = _herdr("two_question_page2").rstrip("\n").split("\n")
    tall_top = next(i for i, row in enumerate(tall) if row.startswith("←")) - 1
    short_top = next(i for i, row in enumerate(short) if row.startswith("←")) - 1
    assert tall[tall_top].startswith("────") and short[short_top].startswith("────")
    assert _is_session_name_rule(tall[-1])
    tall_dialog, short_dialog = tall[tall_top:-1], short[short_top:]
    assert (len(tall_dialog), len(short_dialog)) == (20, 14)  # top rule included
    padding = [""] * (len(tall_dialog) - len(short_dialog))
    return "\n".join(tall[:tall_top] + short_dialog + padding + tall[-1:])


class TestNamedSessionPadding:
    """A page shorter than an earlier page of the same call, in a named session (#896 review).

    All pages of one AskUserQuestion call keep the height of the tallest. The
    spare rows are blank, under the footer and above the session-name rule, as
    two captures show: ``named_session_two_question_preview_page2`` (1 blank row)
    and ``review_page_named_session`` (8). The rule is the last row, so stripping
    trailing blanks does not reach them, and 5 of them put a one-row footer
    outside the 6-row footer window. herdr reports ``idle`` on these pages.

    The frames in ``PADDED`` and the mixed page are real captures with blank rows
    added above the rule, or two real captures joined. The two in ``LIVE`` were
    captured at their real height afterwards.
    """

    PADDED = [
        ("named_session_single", 5),
        ("named_session_preview", 5),
        ("named_session_focus_chat", 5),
        ("named_session_focus_type_something", 5),
        ("named_session_two_question_preview_page2", 4),
        ("named_session_single", 20),
        ("review_page_named_session", 20),
    ]

    @pytest.mark.parametrize("shape,blank_rows", PADDED)
    def test_padded_page_is_seen(self, shape, blank_rows):
        pane = _padded_above_session_rule(_herdr(shape), blank_rows)
        assert _claude().shows_user_answer_dialog(pane) is True

    @pytest.mark.parametrize("shape,blank_rows", PADDED)
    def test_padded_page_agrees_on_all_three_readers(self, shape, blank_rows):
        """Before the fix the buffer path said COMPLETED and the screen path WAITING."""
        pane = _padded_above_session_rule(_herdr(shape), blank_rows)
        backend = _backend("", native=None, event_inbox=False)
        with patch("cli_agent_orchestrator.backends.registry._backend", backend):
            provider = _claude()
            assert provider.get_status(pane) == TerminalStatus.WAITING_USER_ANSWER
            assert (
                provider.get_status_from_screen(pane.split("\n"))
                == TerminalStatus.WAITING_USER_ANSWER
            )

    # Captured live after the review (herdr 0.9.5, Claude Code 2.1.330, 120x40,
    # session named with /rename). herdr reported ``idle`` on both.
    # - page 2 of a two-question call whose page 1 had a tall preview, cursor on
    #   "Chat about this": 13 blank rows between the footer and the rule.
    # - the review page of a four-question call whose questions and answers all
    #   wrap: the heading is 19 non-blank rows above the choices. The capture's
    #   first three rows (a startup notice and a blank) are cut.
    LIVE = [
        "named_session_page2_padded_13_rows",
        "review_page_wrapped_named_session",
    ]

    @pytest.mark.parametrize("shape", LIVE)
    def test_live_capture_is_seen_by_all_three_readers(self, shape):
        pane = _herdr(shape)
        backend = _backend("", native=None, event_inbox=False)
        with patch("cli_agent_orchestrator.backends.registry._backend", backend):
            provider = _claude()
            assert provider.shows_user_answer_dialog(pane) is True
            assert provider.get_status(pane) == TerminalStatus.WAITING_USER_ANSWER
            assert (
                provider.get_status_from_screen(pane.split("\n"))
                == TerminalStatus.WAITING_USER_ANSWER
            )

    @pytest.mark.parametrize("shape", LIVE)
    def test_live_capture_is_refused_and_nothing_is_typed(self, shape):
        pane = _herdr(shape)
        backend = _backend(pane, native=TerminalStatus.IDLE)
        with _terminal(_claude(), backend) as monitor:
            assert monitor.get_status("term-1") == TerminalStatus.IDLE
            _assert_refused(backend, orchestration_type=OrchestrationType.SEND_MESSAGE)

    def test_shorter_second_page_is_refused_and_nothing_is_typed(self):
        pane = _mixed_height_second_page()
        assert _claude().shows_user_answer_dialog(pane) is True
        backend = _backend(pane, native=TerminalStatus.IDLE)
        with _terminal(_claude(), backend) as monitor:
            assert monitor.get_status("term-1") == TerminalStatus.IDLE
            _assert_refused(backend, orchestration_type=OrchestrationType.SEND_MESSAGE)

    def test_plan_approval_with_the_session_rule_under_it_is_seen(self):
        """Composed: the plan capture with the rule of a named-session capture under it.

        The rule used to read as "a rule after the question: the agent moved on".
        """
        rows = DIALOG_PANES[PLAN_APPROVAL].rstrip("\n").split("\n")
        rule = _herdr("named_session_single").rstrip("\n").split("\n")[-1]
        assert _is_session_name_rule(rule)
        assert _claude().shows_user_answer_dialog("\n".join(rows + [rule])) is True

    @pytest.mark.parametrize("name", sorted(READY_PANES))
    def test_a_ready_pane_has_no_session_rule_to_drop(self, name):
        """An idle named session draws its name on the input box's TOP rail, so the
        last row is never the session-name rule and nothing is dropped."""
        rows = READY_PANES[name].split("\n")
        assert ClaudeCodeProvider._without_session_name_rule(rows) is rows

    def test_trailing_blank_rows_of_a_pane_read_are_dropped(self):
        """A rendered pane pads under the TUI with blank rows, which would push
        the footer out of the window. No capture ends that way, so they are added."""
        for name in (ASK_USER_QUESTION, TWO_QUESTION_FOOTER, PLAN_APPROVAL):
            pane = DIALOG_PANES[name].rstrip("\n") + "\n" * 20
            assert _claude().shows_user_answer_dialog(pane) is True, name


def _review_page_with(questions: int, rows_each: int, *, named: bool = True) -> str:
    """The captured review page with ``questions`` answered questions of ``rows_each`` rows.

    Built from ``review_page_named_session`` (or ``review_page``), not captured:
    the question block between the heading and the choices is replaced. A
    question or an answer longer than the pane wraps, which is what the extra
    rows stand for; how 2.1.330 indents a wrapped row was not captured.
    """
    rows = _herdr("review_page_named_session" if named else "review_page").rstrip("\n").split("\n")
    heading = next(i for i, row in enumerate(rows) if row.strip() == "Review your answers")
    submit = next(i for i, row in enumerate(rows) if row.strip() == "❯ 1. Submit answers")
    block: List[str] = []
    for q in range(questions):
        block.append(f" ● Question {q + 1}, long enough that the pane has to wrap it onto")
        block.extend(f"   continuation row {r + 1} of the question" for r in range(rows_each - 2))
        block.append("   → The answer that was picked")
    return "\n".join(rows[: heading + 1] + [""] + block + [""] + rows[submit:])


class TestWrappedReviewPage:
    """The review page prints every question and answer in full, so it has no fixed height (#896 review)."""

    @pytest.mark.parametrize(
        "questions,rows_each,named",
        [(2, 2, True), (4, 2, True), (3, 4, True), (4, 3, True), (4, 4, True), (4, 4, False)],
    )
    def test_review_page_of_any_height_is_seen(self, questions, rows_each, named):
        pane = _review_page_with(questions, rows_each, named=named)
        provider = _claude()
        assert provider.shows_user_answer_dialog(pane) is True
        backend = _backend("", native=None, event_inbox=False)
        with patch("cli_agent_orchestrator.backends.registry._backend", backend):
            assert provider.get_status(pane) == TerminalStatus.WAITING_USER_ANSWER
            assert (
                provider.get_status_from_screen(pane.split("\n"))
                == TerminalStatus.WAITING_USER_ANSWER
            )

    def test_tall_review_page_is_refused_and_nothing_is_typed(self):
        pane = _review_page_with(4, 4)
        non_blank = [row for row in pane.split("\n") if row.strip()]
        heading = max(i for i, row in enumerate(non_blank) if row.strip() == "Review your answers")
        assert len(non_blank) - heading == 20  # outside the old 15-row budget
        backend = _backend(pane, native=TerminalStatus.IDLE)
        with _terminal(_claude(), backend):
            _assert_refused(backend, orchestration_type=OrchestrationType.SEND_MESSAGE)

    @pytest.mark.parametrize("rows_under,seen", [(3, True), (4, False)])
    def test_choices_are_looked_for_in_the_last_six_non_blank_rows(self, rows_under, seen):
        """The two choices, the session rule, and room for three rows under it.

        Nothing is drawn under the rule in any capture; the room is slack for a
        status line. Further up than that, the pair is transcript.
        """
        pane = _herdr("review_page_named_session").rstrip("\n")
        under = "\n".join(f"  status row {n}" for n in range(rows_under))
        assert _claude().shows_user_answer_dialog(f"{pane}\n{under}") is seen

    @pytest.mark.parametrize("shape", ["review_page", "review_page_named_session"])
    def test_page_without_the_heading_is_not_the_review_page(self, shape):
        """The capture with its heading row blanked: two numbered choices under a tab row."""
        pane = _herdr(shape)
        assert pane.count("\nReview your answers\n") == 1
        assert (
            _claude().shows_user_answer_dialog(pane.replace("\nReview your answers\n", "\n\n"))
            is False
        )

    def test_heading_above_the_dialog_is_not_its_heading(self):
        """The heading search stops at the dialog's top: a "Review your answers"
        row in the transcript above it does not stand in for the page's own."""
        pane = _herdr("review_page_named_session")
        rows = pane.replace("\nReview your answers\n", "\n\n").split("\n")
        top = next(i for i, row in enumerate(rows) if row.startswith("←")) - 1
        assert rows[top].startswith("────")
        rows[top - 1 : top - 1] = ["Review your answers"]
        assert _claude().shows_user_answer_dialog("\n".join(rows)) is False

    @pytest.mark.parametrize("shape", ["review_page", "review_page_named_session"])
    @pytest.mark.parametrize("cursors", ["neither", "both"])
    def test_page_without_exactly_one_cursor_is_not_live(self, shape, cursors):
        """A live Select has exactly one cursor. The capture with it blanked, or
        on both choices, and nothing under the page to rule it out otherwise."""
        pane = _herdr(shape)
        assert pane.count("❯ 1. Submit answers") == 1 and pane.count("\n  2. Cancel") == 1
        if cursors == "neither":
            changed = pane.replace("❯ 1. Submit answers", "  1. Submit answers")
        else:
            changed = pane.replace("\n  2. Cancel", "\n❯ 2. Cancel")
        assert _claude().shows_user_answer_dialog(changed) is False


REVIEW_PAGE_SHAPES = [
    "review_page",
    "review_page_named_session",
    "review_page_wrapped_named_session",
]


def _read_cut_below_the_heading(shape: str, rows_below: int = 0) -> str:
    """What a read too short for the page returns: a real capture from
    ``rows_below`` rows under its "Review your answers" heading to its last row.

    The heading, the tab row and the rule above it are gone, with the whole
    transcript. Nothing is added or changed in the rows that are kept.
    """
    rows = _herdr(shape).rstrip("\n").split("\n")
    heading = next(i for i, row in enumerate(rows) if row.strip() == "Review your answers")
    kept = rows[heading + 1 + rows_below :]
    assert not any(row.strip() == "Review your answers" for row in kept)
    assert not any(row.startswith(("←", "────────────────────")) for row in kept[:-1])
    return "\n".join(kept)


class TestReviewPageTallerThanTheRead:
    """The pane read is bounded and the review page is not (#896 review).

    herdr's TUI backend returns the last 50 lines and the Herdr app the screen
    only. A page with more rows than that (long answers, a short or narrow
    pane) is read from somewhere inside its answers: the heading, the tab row
    and the top rule are above the first row of the read. The page has no
    footer, so nothing else recognises it, and before this was handled the
    message was typed into it and the Enter submitted the answers.

    Every frame here is a real capture with its top rows cut off.
    """

    @pytest.mark.parametrize("shape", REVIEW_PAGE_SHAPES)
    def test_page_cut_just_below_its_heading_is_seen(self, shape):
        pane = _read_cut_below_the_heading(shape)
        assert _claude().shows_user_answer_dialog(pane) is True

    @pytest.mark.parametrize("shape", REVIEW_PAGE_SHAPES)
    def test_cut_page_reads_as_waiting_on_the_buffer_and_screen_paths(self, shape):
        """tmux reads through the same helper, so a cut capture agrees there."""
        pane = _read_cut_below_the_heading(shape)
        backend = _backend("", native=None, event_inbox=False)
        with patch("cli_agent_orchestrator.backends.registry._backend", backend):
            provider = _claude()
            assert provider.get_status(pane) == TerminalStatus.WAITING_USER_ANSWER
            assert (
                provider.get_status_from_screen(pane.split("\n"))
                == TerminalStatus.WAITING_USER_ANSWER
            )

    def test_page_cut_inside_a_wrapped_answer_is_seen(self):
        """The wrapped capture read through a pane 12 rows high: the read starts
        on the continuation row of an answer, not on a question or an arrow."""
        pane = _read_cut_below_the_heading("review_page_wrapped_named_session", rows_below=8)
        rows = pane.split("\n")
        assert len(rows) == 12
        assert rows[0].lstrip().startswith("system to confirm no records")
        assert _claude().shows_user_answer_dialog(pane) is True

    def test_read_that_holds_only_the_two_choices_is_seen(self):
        pane = "\n".join(_herdr("review_page").rstrip("\n").split("\n")[-2:])
        assert pane.split("\n") == ["❯ 1. Submit answers", "  2. Cancel"]
        assert _claude().shows_user_answer_dialog(pane) is True

    @pytest.mark.parametrize("shape", REVIEW_PAGE_SHAPES)
    def test_cut_page_is_refused_and_nothing_is_typed(self, shape):
        """THE REGRESSION: herdr says ``idle`` and the read starts below the heading."""
        backend = _backend(_read_cut_below_the_heading(shape), native=TerminalStatus.IDLE)
        with _terminal(_claude(), backend) as monitor:
            assert monitor.get_status("term-1") == TerminalStatus.IDLE
            _assert_refused(backend, orchestration_type=OrchestrationType.SEND_MESSAGE)
        assert len(_screen_reads(backend)) == 1

    @pytest.mark.parametrize("shape", REVIEW_PAGE_SHAPES)
    @pytest.mark.parametrize("cursors", ["neither", "both"])
    def test_cut_page_without_exactly_one_cursor_is_not_live(self, shape, cursors):
        pane = _read_cut_below_the_heading(shape)
        assert pane.count("❯ 1. Submit answers") == 1 and pane.count("\n  2. Cancel") == 1
        if cursors == "neither":
            changed = pane.replace("❯ 1. Submit answers", "  1. Submit answers")
        else:
            changed = pane.replace("\n  2. Cancel", "\n❯ 2. Cancel")
        assert _claude().shows_user_answer_dialog(changed) is False

    def test_cut_page_with_an_input_box_under_it_is_transcript(self):
        """Composed of two captures: the cut page, then the input box of the
        ready pane. A box under the choices means the screen has moved on."""
        ready = _herdr("finished_turn").rstrip("\n").split("\n")
        box = ready[max(i for i, row in enumerate(ready) if row.startswith("────")) - 2 :]
        assert box[0].startswith("────") and box[1].startswith("❯")
        pane = _read_cut_below_the_heading("review_page") + "\n\n" + "\n".join(box)
        assert _claude().shows_user_answer_dialog(pane) is False
        backend = _backend(pane, native=TerminalStatus.IDLE)
        with _terminal(_claude(), backend):
            ts.dispatch_input("term-1", MESSAGE, orchestration_type=OrchestrationType.SEND_MESSAGE)
        backend.send_keys.assert_called_once()

    @pytest.mark.xfail(
        reason="The cost of holding a page whose top is above the read: a pane whose "
        "LAST rows are the two numbered choices with one cursor, with nothing under "
        "them and no rule or tab row anywhere above them in the read, is held "
        "without a heading. An idle Claude Code draws its input box under the "
        "reply, and that box is what "
        "test_new_wording_as_the_last_reply_above_an_idle_prompt_is_delivered[no-heading] "
        "shows is delivered; this frame needs the list to be the last thing on "
        "screen. Cost: the message is held until the screen changes; it is not lost.",
        strict=True,
    )
    def test_cursor_marked_pair_as_the_last_rows_of_a_pane_with_no_rule_above(self):
        rows = _herdr("finished_turn").rstrip("\n").split("\n")[:24]
        assert not any(row.startswith("────") for row in rows)
        pane = "\n".join(rows + ["", "● Pick one:", "  ❯ 1. Submit answers", "    2. Cancel"])
        assert _claude().shows_user_answer_dialog(pane) is False


def _review_page_without_its_heading() -> List[str]:
    """Rows of ``review_page_named_session`` with the heading row blanked."""
    pane = _herdr("review_page_named_session")
    assert pane.count("\nReview your answers\n") == 1
    return pane.replace("\nReview your answers\n", "\n\n").split("\n")


class TestHeadingSearchStops:
    """Each row that ends the upward heading search, on its own (#896 review).

    In every capture the dialog's top rule sits directly above the tab row, so a
    stray heading above both is refused by either stop. These frames give each
    stop a case the other cannot answer. Both use the capture with its own
    heading blanked, so the only "Review your answers" row is the stray one,
    and a search that passed the stop would find it.
    """

    def test_tab_row_alone_ends_the_search(self):
        """The stray heading is between the top rule and the tab row."""
        rows = _review_page_without_its_heading()
        tab = next(i for i, row in enumerate(rows) if row.startswith("←"))
        assert rows[tab - 1].startswith("────")
        rows[tab:tab] = ["Review your answers"]
        assert _claude().shows_user_answer_dialog("\n".join(rows)) is False

    def test_rule_alone_ends_the_search(self):
        """No tab row (a pane too narrow for it wraps it into rows that do not
        end in the arrow): the stray heading is above the top rule."""
        rows = _review_page_without_its_heading()
        tab = next(i for i, row in enumerate(rows) if row.startswith("←"))
        assert rows[tab - 1].startswith("────")
        del rows[tab]
        assert not any(row.startswith("←") for row in rows)
        rows[tab - 1 : tab - 1] = ["Review your answers"]
        assert _claude().shows_user_answer_dialog("\n".join(rows)) is False


class TestDispatchRefusesIntoUnreportedDialog:
    """``dispatch_input`` on a native-status backend that reports a ready pane."""

    @pytest.mark.parametrize("name", sorted(DIALOG_PANES))
    def test_inbox_delivery_is_refused_when_herdr_reports_idle(self, name):
        """THE REGRESSION (#896 case 2). Fails on main: the message is typed."""
        provider = _claude()
        backend = _backend(DIALOG_PANES[name], native=TerminalStatus.IDLE)
        with _terminal(provider, backend) as monitor:
            assert monitor.get_status("term-1") == TerminalStatus.IDLE
            _assert_refused(backend, orchestration_type=OrchestrationType.SEND_MESSAGE)
        assert len(_screen_reads(backend)) == 1

    def test_inbox_delivery_is_refused_when_herdr_reports_done(self):
        """The issue's log: ``done`` is PROCESSING for the flush wait, and still delivered."""
        provider = _claude()
        backend = _backend(DIALOG_PANES[ASK_USER_QUESTION], native=TerminalStatus.COMPLETED)
        with _terminal(provider, backend) as monitor:
            provider.mark_input_received()  # an earlier turn: "done" is now post-dispatch
            assert monitor.get_status("term-1") == TerminalStatus.PROCESSING
            _assert_refused(backend, orchestration_type=OrchestrationType.SEND_MESSAGE)

    def test_inbox_delivery_is_refused_when_the_status_is_completed(self):
        """The inbox delivers on COMPLETED by default, so the check has to run there too."""
        backend = _backend(DIALOG_PANES[ASK_USER_QUESTION], native=TerminalStatus.COMPLETED)
        with _terminal(_claude(), backend, status=TerminalStatus.COMPLETED) as monitor:
            assert monitor.get_status("term-1") == TerminalStatus.COMPLETED
            _assert_refused(backend, orchestration_type=OrchestrationType.SEND_MESSAGE)
        assert len(_screen_reads(backend)) == 1

    @pytest.mark.parametrize("orchestration_type", list(OrchestrationType), ids=lambda t: t.value)
    def test_every_orchestration_type_is_refused(self, orchestration_type):
        backend = _backend(DIALOG_PANES["bash_permission_prompt"], native=TerminalStatus.IDLE)
        with _terminal(_claude(), backend):
            _assert_refused(backend, orchestration_type=orchestration_type)

    def test_refusal_does_not_spend_the_memory_block(self):
        backend = _backend(DIALOG_PANES[ASK_USER_QUESTION], native=TerminalStatus.IDLE)
        with _terminal(_claude(), backend):
            _assert_refused(backend, orchestration_type=OrchestrationType.SEND_MESSAGE)
            ts.inject_memory_context.assert_not_called()  # type: ignore[attr-defined]

    @pytest.mark.parametrize("name", sorted(READY_PANES))
    def test_ready_pane_is_delivered_after_exactly_one_screen_read(self, name):
        backend = _backend(READY_PANES[name], native=TerminalStatus.IDLE)
        with _terminal(_claude(), backend):
            ts.dispatch_input("term-1", MESSAGE, orchestration_type=OrchestrationType.SEND_MESSAGE)
        backend.send_keys.assert_called_once()
        assert _screen_reads(backend) == [
            call("cao-session", "developer-abcd", strip_escapes=True, visible_only=True)
        ]

    def test_operator_input_reaches_the_dialog(self):
        """No orchestration type: a human, or answer_user_prompt. Must not be read or held."""
        backend = _backend(DIALOG_PANES[ASK_USER_QUESTION], native=TerminalStatus.IDLE)
        with _terminal(_claude(), backend):
            ts.dispatch_input("term-1", "1")
        backend.send_keys.assert_called_once()
        assert _screen_reads(backend) == []

    @pytest.mark.parametrize("name", sorted(DIALOG_PANES))
    @pytest.mark.parametrize("native", [TerminalStatus.IDLE, TerminalStatus.PROCESSING])
    def test_guarded_web_text_is_refused_like_an_agents(self, name, native):
        """``refuse_if_waiting``: a person's text from the web page has no orchestration type."""
        backend = _backend(DIALOG_PANES[name], native=native)
        with _terminal(_claude(), backend):
            _assert_refused(backend, refuse_if_waiting=True)
        assert len(_screen_reads(backend)) == 1
        assert ts._pane_check_holding == {}  # nobody retries it, so it starts no hold

    @pytest.mark.parametrize("name", sorted(CAPTURED_DIALOGS))
    def test_guarded_web_text_is_refused_at_every_captured_dialog(self, name):
        assert len(CAPTURED_DIALOGS) >= 26
        backend = _backend(CAPTURED_DIALOGS[name], native=TerminalStatus.IDLE)
        with _terminal(_claude(), backend):
            _assert_refused(backend, refuse_if_waiting=True)

    @pytest.mark.parametrize("name", sorted(n for n in CAPTURED_DIALOGS if "preview" in n))
    def test_guarded_web_text_is_refused_at_a_preview_with_its_choices_cut_off(self, name):
        """herdr-app reads only the visible rows: a low screen starts inside the preview."""
        rows = CAPTURED_DIALOGS[name].rstrip("\n").split("\n")
        cursor = max(i for i, row in enumerate(rows) if row.startswith("❯ 1. "))
        rail = max(i for i, row in enumerate(rows) if "Chat about this" in row) - 1
        assert rail - cursor > 8
        for start in range(cursor + 1, rail + 1):
            backend = _backend("\n".join(rows[start:]), native=TerminalStatus.IDLE)
            with _terminal(_claude(), backend):
                _assert_refused(backend, refuse_if_waiting=True)
                assert ts.question_on_screen("term-1") is True

    def test_guarded_web_text_is_refused_at_a_cut_preview_with_the_cursor_on_chat(self):
        pane = "\n".join(_cut_chat_dialog("preview", 12))
        backend = _backend(pane, native=TerminalStatus.IDLE)
        with _terminal(_claude(), backend):
            _assert_refused(backend, refuse_if_waiting=True)
            assert ts.question_on_screen("term-1") is True

    @pytest.mark.parametrize("name", sorted(LOOKALIKE_PANES))
    def test_guarded_web_text_goes_out_when_only_the_words_are_there(self, name):
        """Nobody retries it: a screen that stays as it is would refuse it for ever."""
        backend = _backend(LOOKALIKE_PANES[name], native=TerminalStatus.IDLE)
        with _terminal(_claude(), backend):
            ts.dispatch_input("term-1", MESSAGE, refuse_if_waiting=True)
            backend.send_keys.assert_called_once()
            assert ts.question_on_screen("term-1") is False
            # The status still decides, whatever the screen looks like.
            backend.send_keys.reset_mock()
            backend.get_native_status.return_value = TerminalStatus.WAITING_USER_ANSWER
            _assert_refused(backend, refuse_if_waiting=True)

    def test_the_rule_for_agents_messages_is_as_strict_as_before(self):
        """An inbox message at a lookalike is held, and a person's text leaves that hold on."""
        backend = _backend(
            LOOKALIKE_PANES["footer_words_while_it_works"], native=TerminalStatus.IDLE
        )
        with _terminal(_claude(), backend):
            _assert_refused(backend, orchestration_type=OrchestrationType.SEND_MESSAGE)
            hold = ts._pane_check_holding["term-1"]
            ts.dispatch_input("term-1", MESSAGE, refuse_if_waiting=True)
            backend.send_keys.assert_called_once()
            assert ts._pane_check_holding["term-1"] is hold

    @pytest.mark.parametrize("name", sorted(READY_PANES))
    def test_guarded_web_text_reaches_a_ready_pane(self, name):
        backend = _backend(READY_PANES[name], native=TerminalStatus.IDLE)
        with _terminal(_claude(), backend):
            ts.dispatch_input("term-1", MESSAGE, refuse_if_waiting=True)
        backend.send_keys.assert_called_once()
        assert len(_screen_reads(backend)) == 1

    def test_guarded_web_text_on_tmux_reads_no_pane(self):
        backend = _backend(DIALOG_PANES[ASK_USER_QUESTION], native=None, event_inbox=False)
        with _terminal(_claude(), backend, status=TerminalStatus.IDLE):
            ts.dispatch_input("term-1", MESSAGE, refuse_if_waiting=True)
        backend.send_keys.assert_called_once()
        assert _screen_reads(backend) == []

    def test_tmux_backend_is_never_read(self):
        """Not a native-status backend: no capture at all, and nothing changes."""
        backend = _backend(DIALOG_PANES[ASK_USER_QUESTION], native=None, event_inbox=False)
        with _terminal(_claude(), backend, status=TerminalStatus.IDLE):
            ts.dispatch_input("term-1", MESSAGE, orchestration_type=OrchestrationType.SEND_MESSAGE)
        backend.send_keys.assert_called_once()
        assert _screen_reads(backend) == []

    def test_provider_that_does_not_block_at_dialogs_is_never_read(self):
        provider = MagicMock()
        provider.blocks_orchestrated_input_while_waiting_user_answer = False
        provider.shows_user_answer_dialog.return_value = True
        provider.paste_enter_count = 1
        backend = _backend(DIALOG_PANES[ASK_USER_QUESTION], native=TerminalStatus.IDLE)
        with _terminal(provider, backend, status=TerminalStatus.IDLE):
            ts.dispatch_input("term-1", MESSAGE, orchestration_type=OrchestrationType.SEND_MESSAGE)
        backend.send_keys.assert_called_once()
        backend.get_history.assert_not_called()

    def test_blocking_provider_that_inherits_the_method_is_never_read(self):
        """codex blocks at dialogs but inherits the default, which answers False
        for every pane: reading one for it would buy nothing."""
        assert CodexProvider.shows_user_answer_dialog is BaseProvider.shows_user_answer_dialog
        provider = CodexProvider("term-1", "cao-session", "developer-abcd")
        assert provider.blocks_orchestrated_input_while_waiting_user_answer is True
        backend = _backend(DIALOG_PANES[ASK_USER_QUESTION], native=TerminalStatus.IDLE)
        with _terminal(provider, backend, status=TerminalStatus.IDLE):
            ts.dispatch_input("term-1", MESSAGE, orchestration_type=OrchestrationType.SEND_MESSAGE)
        backend.send_keys.assert_called_once()
        assert _screen_reads(backend) == []

    def test_blocking_provider_whose_method_cannot_tell_is_unaffected(self):
        """A stand-in is asked, and the default's "cannot tell" sends."""
        provider = MagicMock()
        provider.blocks_orchestrated_input_while_waiting_user_answer = True
        provider.shows_user_answer_dialog.side_effect = lambda text: (
            BaseProvider.shows_user_answer_dialog(provider, text)
        )
        provider.paste_enter_count = 1
        backend = _backend(DIALOG_PANES[ASK_USER_QUESTION], native=TerminalStatus.IDLE)
        with _terminal(provider, backend, status=TerminalStatus.IDLE):
            ts.dispatch_input("term-1", MESSAGE, orchestration_type=OrchestrationType.SEND_MESSAGE)
        backend.send_keys.assert_called_once()

    @pytest.mark.parametrize(
        "pane",
        [RuntimeError("herdr pane read: socket closed"), "", "   \n\n", None],
        ids=["raises", "empty", "blank", "not-text"],
    )
    def test_failed_pane_read_fails_open_and_warns(self, pane, caplog):
        """A backstop must not turn a herdr CLI hiccup into an inbox that never drains."""
        backend = _backend(pane, native=TerminalStatus.IDLE)
        provider = MagicMock()
        provider.blocks_orchestrated_input_while_waiting_user_answer = True
        provider.paste_enter_count = 1
        with _terminal(provider, backend, status=TerminalStatus.IDLE), caplog.at_level("WARNING"):
            ts.dispatch_input("term-1", MESSAGE, orchestration_type=OrchestrationType.SEND_MESSAGE)
        backend.send_keys.assert_called_once()
        provider.shows_user_answer_dialog.assert_not_called()
        assert "Could not read the pane of term-1" in caplog.text

    def test_provider_check_raising_fails_open(self, caplog):
        backend = _backend(DIALOG_PANES[ASK_USER_QUESTION], native=TerminalStatus.IDLE)
        provider = MagicMock()
        provider.blocks_orchestrated_input_while_waiting_user_answer = True
        provider.shows_user_answer_dialog.side_effect = ValueError("bad frame")
        provider.paste_enter_count = 1
        with _terminal(provider, backend, status=TerminalStatus.IDLE), caplog.at_level("WARNING"):
            ts.dispatch_input("term-1", MESSAGE, orchestration_type=OrchestrationType.SEND_MESSAGE)
        backend.send_keys.assert_called_once()
        assert "Could not read the pane of term-1" in caplog.text

    def test_status_guard_refuses_without_a_pane_read(self):
        """Case 1 is unchanged: a status that already says so costs no read."""
        backend = _backend(DIALOG_PANES[ASK_USER_QUESTION], native=TerminalStatus.IDLE)
        with _terminal(_claude(), backend, status=TerminalStatus.WAITING_USER_ANSWER):
            _assert_refused(backend, orchestration_type=OrchestrationType.SEND_MESSAGE)
        backend.get_history.assert_not_called()


PANE_CHECK_LOG = "Native-status pane check held input to term-1"


class TestRefusalsCanBeToldApart:
    """Same exception type and reason from both guards; the wording says which.

    The live run could not tell a hold by the pane check from a hold by the
    status guard: both logged the same sentence.
    """

    @pytest.mark.parametrize("name", [ASK_USER_QUESTION, REVIEW_PAGE_NAMED])
    def test_pane_check_refusal_names_the_reported_status_and_the_check(self, name, caplog):
        backend = _backend(DIALOG_PANES[name], native=TerminalStatus.IDLE)
        with _terminal(_claude(), backend), caplog.at_level("INFO"):
            with pytest.raises(TerminalInputBlockedError) as exc:
                ts.dispatch_input(
                    "term-1", MESSAGE, orchestration_type=OrchestrationType.SEND_MESSAGE
                )
        assert exc.value.reason is TerminalInputBlockedReason.WAITING_USER_ANSWER
        message = str(exc.value)
        assert message.startswith("Terminal term-1 is waiting for a user answer: ")
        assert "its reported status was idle, but a dialog is open on screen" in message
        assert "(native-status pane check)" in message
        held = [r for r in caplog.records if PANE_CHECK_LOG in r.getMessage()]
        assert [r.levelname for r in held] == ["INFO"]

    def test_status_guard_refusal_keeps_its_wording_and_does_not_log_the_check(self, caplog):
        backend = _backend(DIALOG_PANES[ASK_USER_QUESTION], native=TerminalStatus.IDLE)
        with (
            _terminal(_claude(), backend, status=TerminalStatus.WAITING_USER_ANSWER),
            caplog.at_level("INFO"),
        ):
            with pytest.raises(TerminalInputBlockedError) as exc:
                ts.dispatch_input(
                    "term-1", MESSAGE, orchestration_type=OrchestrationType.SEND_MESSAGE
                )
        assert exc.value.reason is TerminalInputBlockedReason.WAITING_USER_ANSWER
        assert str(exc.value).startswith(
            "Terminal term-1 is waiting for a user answer. Use answer_user_prompt"
        )
        assert "pane check" not in str(exc.value)
        assert PANE_CHECK_LOG not in caplog.text

    def test_ready_pane_does_not_log_the_check(self, caplog):
        backend = _backend(READY_PANES["herdr_idle"], native=TerminalStatus.IDLE)
        with _terminal(_claude(), backend), caplog.at_level("INFO"):
            ts.dispatch_input("term-1", MESSAGE, orchestration_type=OrchestrationType.SEND_MESSAGE)
        assert PANE_CHECK_LOG not in caplog.text

    def test_pane_content_is_not_logged_or_put_in_the_error(self, caplog):
        pane = DIALOG_PANES[REVIEW_PAGE_NAMED]
        backend = _backend(pane, native=TerminalStatus.IDLE)
        with _terminal(_claude(), backend), caplog.at_level("DEBUG"):
            with pytest.raises(TerminalInputBlockedError) as exc:
                ts.dispatch_input(
                    "term-1", MESSAGE, orchestration_type=OrchestrationType.SEND_MESSAGE
                )
        for on_screen in ("Submit answers", "Which layout is better?", "add-readme-file"):
            assert on_screen in pane
            assert on_screen not in caplog.text
            assert on_screen not in str(exc.value)


def _pane_check_refusal() -> TerminalInputBlockedError:
    """The refusal the real ``dispatch_input`` raises on a dialog herdr reports idle."""
    backend = _backend(DIALOG_PANES[ASK_USER_QUESTION], native=TerminalStatus.IDLE)
    with _terminal(_claude(), backend):
        with pytest.raises(TerminalInputBlockedError) as exc:
            ts.dispatch_input("term-1", MESSAGE, orchestration_type=OrchestrationType.ASSIGN)
    return exc.value


def _status_guard_refusal() -> TerminalInputBlockedError:
    """The refusal the real ``dispatch_input`` raises on a reported WAITING_USER_ANSWER."""
    backend = _backend(DIALOG_PANES[ASK_USER_QUESTION], native=TerminalStatus.IDLE)
    with _terminal(_claude(), backend, status=TerminalStatus.WAITING_USER_ANSWER):
        with pytest.raises(TerminalInputBlockedError) as exc:
            ts.dispatch_input("term-1", MESSAGE, orchestration_type=OrchestrationType.ASSIGN)
    return exc.value


class TestRefusalNamesARemedyThatWorks:
    """A pane-check refusal must not send the caller to ``answer_user_prompt`` (#896 review).

    That tool reads the terminal's reported status and refuses unless it is
    ``waiting_user_answer``. The pane check holds only when the reported status
    is something else, so the tool refuses exactly the terminals this refusal
    is about. The status-guard refusal keeps the hint: there the tool works.
    """

    def test_answer_user_prompt_refuses_at_the_status_herdr_reports(self):
        """The coupled contract, pinned: at ``idle`` the tool sends nothing."""
        from cli_agent_orchestrator.mcp_server import server

        reply = MagicMock()
        reply.json.return_value = {"id": "term-1", "status": TerminalStatus.IDLE.value}
        with (
            patch.object(server.requests, "get", return_value=reply),
            patch.object(server.requests, "post") as post,
            patch.object(server, "_target_binding_denial", return_value=None),
        ):
            result = server._send_user_prompt_answer("term-1", "1")
        assert result["success"] is False
        assert result["status"] == "idle"
        post.assert_not_called()

    def test_pane_check_refusal_says_to_answer_in_the_terminal(self):
        refusal = _pane_check_refusal()
        assert refusal.dialog_unreported_by_status is True
        message = str(refusal)
        assert "Use answer_user_prompt" not in message
        assert "Answer the dialog in the terminal itself before sending assign input." in message
        assert "answer_user_prompt cannot answer it" in message
        assert "reported status is waiting_user_answer" in message

    def test_status_guard_refusal_still_names_answer_user_prompt(self):
        refusal = _status_guard_refusal()
        assert refusal.dialog_unreported_by_status is False
        assert "Use answer_user_prompt to submit a selection or approval" in str(refusal)

    @staticmethod
    async def _deferred_init_texts(refusal: TerminalInputBlockedError) -> tuple[str, str]:
        """The stored delivery verdict and the caller's notice for a refused first task."""
        provider = AsyncMock()
        provider.initialize.return_value = True
        provider.shell_baseline = None
        provider.requires_execution_evidence = False
        backend = MagicMock()
        backend.supports_event_inbox.return_value = False
        with (
            patch.object(ts, "get_terminal_metadata", return_value={"caller_id": None}),
            patch.object(ts, "get_backend", return_value=backend),
            patch.object(ts, "dispatch_input", side_effect=refusal),
            patch.object(ts, "_clear_deferred_init_external_owner", new_callable=AsyncMock),
            patch.object(ts, "update_terminal_shell_command"),
            patch.object(ts, "_persist_initial_delivery") as persist,
            patch.object(ts, "_notify_caller_of_deferred_failure") as notify,
        ):
            before = set(ts._deferred_init_tasks)
            ts._schedule_deferred_init(provider, "term-1", "task", OrchestrationType.ASSIGN, None)
            (task,) = set(ts._deferred_init_tasks) - before
            await task
        assert persist.call_args.args == ("term-1", "failed")
        assert persist.call_args.kwargs["kind"] == "waiting_user_answer"
        assert notify.call_args.kwargs.get("delete_worker") is False
        return persist.call_args.kwargs["message"], notify.call_args.args[1]

    @pytest.mark.asyncio
    async def test_refused_assign_notice_says_to_answer_in_the_terminal(self):
        stored, notice = await self._deferred_init_texts(_pane_check_refusal())
        for text in (stored, notice):
            assert "Use answer_user_prompt" not in text
            assert "(answer_user_prompt, or attach)" not in text
            assert "terminal itself (attach" in text
            assert "answer_user_prompt cannot answer it" in text
        assert "not delivered" in stored and "send the task again" in stored
        assert "not automatically re-delivered" in notice

    @pytest.mark.asyncio
    async def test_refused_assign_notice_for_a_reported_prompt_is_unchanged(self):
        stored, notice = await self._deferred_init_texts(_status_guard_refusal())
        assert stored == (
            "Worker term-1 is waiting on an interactive prompt; the initial message was "
            "not delivered. Answer the prompt (answer_user_prompt, or attach), then send "
            "the task again."
        )
        assert notice == (
            "Worker term-1 is waiting on an interactive prompt; the assigned task has not "
            "been delivered. Use answer_user_prompt to clear the prompt, then re-send the "
            "task yourself (e.g. via send_message) -- it is not automatically re-delivered "
            "once the prompt is answered."
        )


class TestReadOnRealHerdrBackend:
    """What the backstop asks herdr for, through the real backend's ``get_history``."""

    def test_one_bounded_plain_text_pane_read(self):
        # As test/backends/test_herdr_backend.py builds it: the socket "exists".
        with patch(
            "cli_agent_orchestrator.backends.herdr_backend.os.path.exists", return_value=True
        ):
            backend = HerdrBackend(send_delay_ms=0)
        result = MagicMock(returncode=0, stdout=DIALOG_PANES["bash_permission_prompt"], stderr="")
        with (
            patch.object(backend, "_resolve_pane_id_from_window", return_value="p_1"),
            patch.object(backend, "_run_herdr", return_value=result) as run,
            patch.object(ts, "get_backend", return_value=backend),
            patch.object(
                ts,
                "get_terminal_metadata",
                return_value={"tmux_session": "cao-session", "tmux_window": "developer-abcd"},
            ),
        ):
            assert backend.supports_event_inbox() is True
            assert (
                ts._pane_shows_dialog_native_status_missed(
                    "term-1", _claude(), OrchestrationType.SEND_MESSAGE
                )
                is True
            )
        assert run.call_args_list == [
            call(
                ["pane", "read", "p_1", "--source", "recent", "--lines", "50", "--format", "text"],
                check=False,
            )
        ]


def _status_writes(update: MagicMock) -> List[Any]:
    """``update_message_status`` calls as (message id, status).

    Positional arguments only, so a keyword the claim grows (#1497 adds
    ``expected_status``) does not break the tests that count the writes.
    """
    return [c.args for c in update.call_args_list]


def _inbox_message() -> InboxMessage:
    from datetime import datetime, timezone

    return InboxMessage(
        id=1,
        sender_id="sender-1",
        receiver_id="term-1",
        message=MESSAGE,
        status=MessageStatus.PENDING,
        created_at=datetime.now(timezone.utc),
    )


class TestInboxHoldsThenDelivers:
    """Through InboxService: the refused message stays PENDING and is delivered later."""

    def test_message_is_held_while_the_dialog_is_open_and_delivered_once_it_is_gone(self):
        provider = _claude()
        backend = _backend(DIALOG_PANES[ASK_USER_QUESTION], native=TerminalStatus.IDLE)
        with (
            _terminal(provider, backend) as monitor,
            patch(
                "cli_agent_orchestrator.services.inbox_service.get_pending_messages",
                return_value=[_inbox_message()],
            ),
            patch("cli_agent_orchestrator.services.inbox_service.update_message_status") as update,
            patch("cli_agent_orchestrator.services.inbox_service.status_monitor", monitor),
            patch(
                "cli_agent_orchestrator.services.inbox_service.get_backend", return_value=backend
            ),
        ):
            service = InboxService()

            service.deliver_pending("term-1")

            backend.send_keys.assert_not_called()
            assert _status_writes(update) == [
                (1, MessageStatus.DELIVERED),
                (1, MessageStatus.PENDING),
            ]

            # The human answers; the pane is an ordinary idle prompt again.
            update.reset_mock()
            backend.get_history.return_value = READY_PANES["idle_after_permission"]

            service.deliver_pending("term-1")

            backend.send_keys.assert_called_once()
            assert MESSAGE in backend.send_keys.call_args.args[2]
            assert _status_writes(update) == [(1, MessageStatus.DELIVERED)]


class TestBareEnterRecovery:
    """The one submit that never reaches ``dispatch_input`` gets the same pane check.

    It sends an Enter and nothing else, which is exactly what answers a dialog.
    """

    def _recover(
        self,
        pane: Any,
        *,
        event_inbox: bool,
        orchestration_type: Any,
        status: TerminalStatus = TerminalStatus.IDLE,
    ) -> List[str]:
        provider = _claude()
        backend = _backend(
            pane, native=TerminalStatus.IDLE if event_inbox else None, event_inbox=event_inbox
        )
        enters: List[str] = []
        with (
            _terminal(provider, backend, status=status),
            patch.object(ts, "_capture_current_composer_region", return_value=MESSAGE),
            patch.object(ts, "send_special_key", side_effect=lambda _tid, key: enters.append(key)),
        ):
            ts.redeliver_dropped_message_with_boundary(
                "term-1",
                MESSAGE,
                1,
                provider,
                full_resend_requires_composer_evidence=True,
                orchestration_type=orchestration_type,
            )
        return enters

    def test_no_enter_into_a_dialog_herdr_did_not_report(self):
        """Fails on main: the Enter is sent."""
        assert (
            self._recover(
                DIALOG_PANES["bash_permission_prompt"],
                event_inbox=True,
                orchestration_type=OrchestrationType.SEND_MESSAGE,
            )
            == []
        )

    @pytest.mark.parametrize("name", [TWO_QUESTION_FOOTER, REVIEW_PAGE_NAMED])
    def test_no_enter_into_the_pages_the_live_run_found_missed(self, name):
        """On the review page that Enter is "Submit answers"."""
        assert (
            self._recover(
                DIALOG_PANES[name],
                event_inbox=True,
                orchestration_type=OrchestrationType.SEND_MESSAGE,
            )
            == []
        )

    def test_skip_log_says_which_guard_held_the_enter(self, caplog):
        with caplog.at_level("INFO"):
            self._recover(
                DIALOG_PANES[REVIEW_PAGE_NAMED],
                event_inbox=True,
                orchestration_type=OrchestrationType.SEND_MESSAGE,
            )
        assert PANE_CHECK_LOG in caplog.text
        assert "the native-status pane check found a dialog on screen" in caplog.text
        caplog.clear()
        with caplog.at_level("INFO"):
            self._recover(
                DIALOG_PANES[REVIEW_PAGE_NAMED],
                event_inbox=True,
                orchestration_type=OrchestrationType.SEND_MESSAGE,
                status=TerminalStatus.WAITING_USER_ANSWER,
            )
        assert "skipping the bare-Enter re-submit" in caplog.text
        assert "pane check" not in caplog.text

    def test_enter_is_still_resent_on_a_ready_pane(self):
        assert self._recover(
            READY_PANES["idle_after_permission"],
            event_inbox=True,
            orchestration_type=OrchestrationType.SEND_MESSAGE,
        ) == ["Enter"]

    def test_enter_is_still_resent_on_tmux(self):
        assert self._recover(
            DIALOG_PANES["bash_permission_prompt"],
            event_inbox=False,
            orchestration_type=OrchestrationType.SEND_MESSAGE,
        ) == ["Enter"]

    def test_enter_is_still_resent_for_untyped_input(self):
        assert self._recover(
            DIALOG_PANES["bash_permission_prompt"], event_inbox=True, orchestration_type=None
        ) == ["Enter"]


HELD = "Native-status pane check held input to "
RELEASED = "Native-status pane check released "
FAILED_TO_SEND = "Failed to send input to terminal "
CANNOT_TAKE_INPUT = "cannot take input yet; leaving 1 message(s) pending for retry"
UNREADABLE = "Could not read the pane of "
# The three lines one refused inbox delivery writes, with the level each has on
# the first hold of an episode.
HOLD_LINES = {HELD: "INFO", FAILED_TO_SEND: "ERROR", CANNOT_TAKE_INPUT: "WARNING"}


def _levels(caplog: Any, text: str) -> List[str]:
    """The level of every captured record whose message contains ``text``, in order."""
    return [r.levelname for r in caplog.records if text in r.getMessage()]


def _refused(terminal_id: str = "term-1") -> TerminalInputBlockedError:
    """One inbox-type dispatch that must be refused; the exception it raised."""
    with pytest.raises(TerminalInputBlockedError) as exc:
        ts.dispatch_input(terminal_id, MESSAGE, orchestration_type=OrchestrationType.SEND_MESSAGE)
    assert exc.value.reason is TerminalInputBlockedReason.WAITING_USER_ANSWER
    return exc.value


def _make_screen_unreadable(backend: MagicMock, unreadable: Any) -> None:
    """Fail the pane check's read (the visible screen) and no other pane read."""

    def read(*_args: Any, **kwargs: Any) -> Any:
        if not kwargs.get("visible_only"):
            return ""
        if isinstance(unreadable, BaseException):
            raise unreadable
        return unreadable

    backend.get_history.side_effect = read


@contextmanager
def _inbox(backend: MagicMock) -> Iterator[Any]:
    """An InboxService with one pending message for term-1, on ``backend``.

    Yields ``(service, update)``; ``update`` is the patched message-status write.
    """
    with ExitStack() as stack:
        monitor = stack.enter_context(_terminal(_claude(), backend))
        module = "cli_agent_orchestrator.services.inbox_service"
        stack.enter_context(
            patch(f"{module}.get_pending_messages", return_value=[_inbox_message()])
        )
        update = stack.enter_context(patch(f"{module}.update_message_status"))
        stack.enter_context(patch(f"{module}.status_monitor", monitor))
        stack.enter_context(patch(f"{module}.get_backend", return_value=backend))
        yield InboxService(), update


class TestHoldEpisodeLogging:
    """One open dialog is one hold episode, however often delivery is retried.

    The live run retried a held message on every herdr event, up to once every
    3 seconds, and each refusal wrote an INFO, an ERROR and a WARNING. A dialog
    can stay open overnight. The start of an episode keeps those levels, the
    retries inside it log at DEBUG, and the end is one INFO line. Nothing but
    the levels differs between the first refusal and the ones after it.
    """

    def test_first_hold_logs_all_three_lines_at_their_levels(self, caplog):
        backend = _backend(DIALOG_PANES[ASK_USER_QUESTION], native=TerminalStatus.IDLE)
        with _inbox(backend) as (service, update), caplog.at_level("DEBUG"):
            service.deliver_pending("term-1")
        for line, level in HOLD_LINES.items():
            assert _levels(caplog, line) == [level], line
        assert _levels(caplog, RELEASED) == []
        assert update.call_args_list[-1] == call(1, MessageStatus.PENDING)

    def test_repeat_holds_log_at_debug_and_are_still_refused_and_left_pending(self, caplog):
        backend = _backend(DIALOG_PANES[ASK_USER_QUESTION], native=TerminalStatus.IDLE)
        with _inbox(backend) as (service, update), caplog.at_level("DEBUG"):
            service.deliver_pending("term-1")
            first = list(update.call_args_list)
            assert first[-1] == call(1, MessageStatus.PENDING)
            caplog.clear()
            for _ in range(2):
                update.reset_mock()
                service.deliver_pending("term-1")
                # Refused and requeued exactly as the first time.
                assert update.call_args_list == first
        backend.send_keys.assert_not_called()
        backend.send_special_key.assert_not_called()
        assert len(_screen_reads(backend)) == 3
        for line in HOLD_LINES:
            assert _levels(caplog, line) == ["DEBUG", "DEBUG"], line
        assert not [
            r
            for r in caplog.records
            if r.levelname != "DEBUG" and any(line in r.getMessage() for line in HOLD_LINES)
        ]

    def test_repeat_refusal_differs_from_the_first_only_in_its_flag(self):
        backend = _backend(DIALOG_PANES[ASK_USER_QUESTION], native=TerminalStatus.IDLE)
        with _terminal(_claude(), backend):
            first, second, third = _refused(), _refused(), _refused()
        assert [e.repeat_of_logged_hold for e in (first, second, third)] == [False, True, True]
        assert str(first) == str(second) == str(third)
        assert type(first) is type(second) is TerminalInputBlockedError
        backend.send_keys.assert_not_called()

    def test_flag_defaults_to_false_and_is_keyword_only(self):
        assert TerminalInputBlockedError("x").repeat_of_logged_hold is False
        reason = TerminalInputBlockedReason.WAITING_USER_ANSWER
        assert TerminalInputBlockedError("x", reason).repeat_of_logged_hold is False
        with pytest.raises(TypeError):
            TerminalInputBlockedError("x", reason, True)  # type: ignore[misc]

    def test_status_guard_refusal_is_never_a_repeat_and_stays_at_error(self, caplog):
        """Only the pane check has episodes: the status guard logs as it always did."""
        backend = _backend(DIALOG_PANES[ASK_USER_QUESTION], native=TerminalStatus.IDLE)
        with (
            _terminal(_claude(), backend, status=TerminalStatus.WAITING_USER_ANSWER),
            caplog.at_level("DEBUG"),
        ):
            assert [_refused().repeat_of_logged_hold for _ in range(3)] == [False] * 3
        assert _levels(caplog, FAILED_TO_SEND) == ["ERROR"] * 3
        assert set(ts._pane_check_holding) == set()

    def test_other_failures_stay_at_error_inside_an_episode(self, caplog):
        """Only a flagged refusal is demoted, not whatever fails while a hold is on."""
        backend = _backend(DIALOG_PANES[ASK_USER_QUESTION], native=TerminalStatus.IDLE)
        with _terminal(_claude(), backend), caplog.at_level("DEBUG"):
            _refused()
            caplog.clear()
            with patch.object(ts, "get_terminal_metadata", return_value=None):
                with pytest.raises(Exception, match="term-1"):
                    ts.dispatch_input(
                        "term-1", MESSAGE, orchestration_type=OrchestrationType.SEND_MESSAGE
                    )
        assert _levels(caplog, FAILED_TO_SEND) == ["ERROR"]

    def test_release_is_logged_once_and_a_new_dialog_is_a_new_episode(self, caplog):
        backend = _backend(DIALOG_PANES[ASK_USER_QUESTION], native=TerminalStatus.IDLE)
        with _inbox(backend) as (service, update), caplog.at_level("DEBUG"):
            service.deliver_pending("term-1")
            service.deliver_pending("term-1")
            assert _levels(caplog, RELEASED) == []

            # The human answers; the pane is an ordinary idle prompt again.
            caplog.clear()
            update.reset_mock()
            backend.get_history.return_value = READY_PANES["idle_after_permission"]
            service.deliver_pending("term-1")

            backend.send_keys.assert_called_once()
            assert MESSAGE in backend.send_keys.call_args.args[2]
            assert _status_writes(update) == [(1, MessageStatus.DELIVERED)]
            released = [r.getMessage() for r in caplog.records if RELEASED in r.getMessage()]
            assert released == [
                "Native-status pane check released term-1: no dialog on screen any more"
            ]
            assert _levels(caplog, RELEASED) == ["INFO"]
            for line in HOLD_LINES:
                assert _levels(caplog, line) == [], line

            # Still ready: the release is not said again.
            caplog.clear()
            ts.dispatch_input("term-1", MESSAGE, orchestration_type=OrchestrationType.SEND_MESSAGE)
            assert _levels(caplog, RELEASED) == []

        # A second dialog later on is a new episode, logged in full. A fresh
        # provider, as the first one is now mid-turn and the inbox would wait.
        backend.get_history.return_value = DIALOG_PANES[PLAN_APPROVAL]
        with _inbox(backend) as (service, update), caplog.at_level("DEBUG"):
            caplog.clear()
            service.deliver_pending("term-1")
            for line, level in HOLD_LINES.items():
                assert _levels(caplog, line) == [level], line
            caplog.clear()
            service.deliver_pending("term-1")
            for line in HOLD_LINES:
                assert _levels(caplog, line) == ["DEBUG"], line
            assert update.call_args_list[-1] == call(1, MessageStatus.PENDING)

    @pytest.mark.parametrize(
        "unreadable",
        [RuntimeError("herdr pane read: socket closed"), "", None],
        ids=["raises", "empty", "not-text"],
    )
    def test_failed_pane_read_in_an_episode_is_still_held(self, unreadable, caplog):
        backend = _backend(DIALOG_PANES[ASK_USER_QUESTION], native=TerminalStatus.IDLE)
        with _terminal(_claude(), backend), caplog.at_level("DEBUG"):
            assert _refused().repeat_of_logged_hold is False
            caplog.clear()

            # The read fails: the last good one showed a dialog, so nothing is typed,
            # and the episode goes on.
            _make_screen_unreadable(backend, unreadable)
            refusal = _refused()
            assert refusal.repeat_of_logged_hold is True
            assert "cannot read the pane now" in str(refusal)
            backend.send_keys.assert_not_called()
            assert _levels(caplog, UNREADABLE) == []
            assert _levels(caplog, RELEASED) == []
            assert _levels(caplog, HELD) == ["DEBUG"]
            assert set(ts._pane_check_holding) == {"term-1"}

            # The dialog is readable again: the same episode, so a repeat.
            caplog.clear()
            backend.get_history.side_effect = None
            backend.get_history.return_value = DIALOG_PANES[ASK_USER_QUESTION]
            assert _refused().repeat_of_logged_hold is True
            assert _levels(caplog, HELD) == ["DEBUG"]
            assert _levels(caplog, FAILED_TO_SEND) == ["DEBUG"]

    def test_failed_pane_read_does_not_start_an_episode(self, caplog):
        backend = _backend("", native=TerminalStatus.IDLE)
        _make_screen_unreadable(backend, RuntimeError("socket closed"))
        with _terminal(_claude(), backend), caplog.at_level("DEBUG"):
            ts.dispatch_input("term-1", MESSAGE, orchestration_type=OrchestrationType.SEND_MESSAGE)
            assert set(ts._pane_check_holding) == set()
            backend.get_history.side_effect = None
            backend.get_history.return_value = DIALOG_PANES[ASK_USER_QUESTION]
            assert _refused().repeat_of_logged_hold is False
        assert _levels(caplog, HELD) == ["INFO"]

    def test_input_the_check_does_not_apply_to_leaves_the_episode_alone(self, caplog):
        """The operator typing the answer is not a pane read that found no dialog."""
        backend = _backend(DIALOG_PANES[ASK_USER_QUESTION], native=TerminalStatus.IDLE)
        with _terminal(_claude(), backend), caplog.at_level("DEBUG"):
            _refused()
            ts.dispatch_input("term-1", "1")
            assert set(ts._pane_check_holding) == {"term-1"}
            assert _levels(caplog, RELEASED) == []
            assert _refused().repeat_of_logged_hold is True

    def test_two_terminals_hold_independently(self, caplog):
        backend = _backend(DIALOG_PANES[ASK_USER_QUESTION], native=TerminalStatus.IDLE)
        with _terminal(_claude(), backend), caplog.at_level("DEBUG"):
            assert _refused("term-1").repeat_of_logged_hold is False
            assert _refused("term-1").repeat_of_logged_hold is True
            # term-2's first hold is its own episode, whatever term-1 is doing.
            assert _refused("term-2").repeat_of_logged_hold is False
            assert _refused("term-2").repeat_of_logged_hold is True
            assert _levels(caplog, HELD + "term-1") == ["INFO", "DEBUG"]
            assert _levels(caplog, HELD + "term-2") == ["INFO", "DEBUG"]
            assert _levels(caplog, FAILED_TO_SEND + "term-1") == ["ERROR", "DEBUG"]
            assert _levels(caplog, FAILED_TO_SEND + "term-2") == ["ERROR", "DEBUG"]

            # term-1's dialog goes away; term-2 is still held.
            backend.get_history.return_value = READY_PANES["herdr_idle"]
            ts.dispatch_input("term-1", MESSAGE, orchestration_type=OrchestrationType.SEND_MESSAGE)
            assert _levels(caplog, RELEASED + "term-1") == ["INFO"]
            assert _levels(caplog, RELEASED + "term-2") == []
            assert set(ts._pane_check_holding) == {"term-2"}
            backend.get_history.return_value = DIALOG_PANES[ASK_USER_QUESTION]
            assert _refused("term-2").repeat_of_logged_hold is True
            assert _refused("term-1").repeat_of_logged_hold is False

    def test_concurrent_checks_of_one_terminal_log_one_hold(self, caplog):
        """Delivery runs on worker threads: one of them starts the episode."""
        workers = 8
        backend = _backend(DIALOG_PANES[ASK_USER_QUESTION], native=TerminalStatus.IDLE)
        provider = _claude()
        start = threading.Barrier(workers)
        results: List[Any] = []

        def check() -> None:
            start.wait(timeout=10)
            results.append(
                ts._check_pane_for_unreported_dialog(
                    "term-1", provider, OrchestrationType.SEND_MESSAGE, retried=True
                )
            )

        with _terminal(provider, backend), caplog.at_level("DEBUG"):
            threads = [threading.Thread(target=check) for _ in range(workers)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)
        assert len(results) == workers
        assert all(result.held for result in results)
        assert sorted(result.repeat for result in results) == [False] + [True] * (workers - 1)
        assert sorted(_levels(caplog, HELD)) == ["DEBUG"] * (workers - 1) + ["INFO"]

    def test_bare_enter_skip_warning_is_not_demoted_inside_an_episode(self, caplog):
        """It is written at most once per recovery attempt of a message that was
        typed, not once per retry of a pending one, so it keeps its level."""
        provider = _claude()
        backend = _backend(DIALOG_PANES[REVIEW_PAGE_NAMED], native=TerminalStatus.IDLE)
        enters: List[str] = []
        with (
            _terminal(provider, backend, status=TerminalStatus.IDLE),
            patch.object(ts, "_capture_current_composer_region", return_value=MESSAGE),
            patch.object(ts, "send_special_key", side_effect=lambda _tid, key: enters.append(key)),
            caplog.at_level("DEBUG"),
        ):
            _refused()
            for attempt in (1, 2):
                ts.redeliver_dropped_message_with_boundary(
                    "term-1",
                    MESSAGE,
                    attempt,
                    provider,
                    full_resend_requires_composer_evidence=True,
                    orchestration_type=OrchestrationType.SEND_MESSAGE,
                )
        assert enters == []
        assert _levels(caplog, "skipping the bare-Enter re-submit") == ["WARNING", "WARNING"]
        # The check's own line follows the episode: the dispatch above started it.
        assert _levels(caplog, HELD) == ["INFO", "DEBUG", "DEBUG"]

    def test_no_bare_enter_when_a_newer_dialog_was_seen_during_its_read(self, caplog):
        """Its own read returns an older, clear screen; another check reads the dialog."""
        provider = _claude()
        backend = _backend(DIALOG_PANES[REVIEW_PAGE_NAMED], native=TerminalStatus.IDLE)
        enters: List[str] = []

        def slow_read(*_args: Any, **_kwargs: Any) -> str:
            backend.get_history.side_effect = None
            _refused()
            return READY_PANES["herdr_idle"]

        with (
            _terminal(provider, backend, status=TerminalStatus.IDLE),
            patch.object(ts, "_capture_current_composer_region", return_value=MESSAGE),
            patch.object(ts, "send_special_key", side_effect=lambda _tid, key: enters.append(key)),
            caplog.at_level("DEBUG"),
        ):
            _refused()
            backend.get_history.side_effect = slow_read
            result = ts.redeliver_dropped_message_with_boundary(
                "term-1",
                MESSAGE,
                1,
                provider,
                full_resend_requires_composer_evidence=True,
                orchestration_type=OrchestrationType.SEND_MESSAGE,
            )
        assert backend.get_history.side_effect is None, "the pane check did not read the pane"
        assert enters == []
        assert result == (False, None)
        assert _levels(caplog, "skipping the bare-Enter re-submit") == ["WARNING"]
        assert _levels(caplog, RELEASED) == []

    def test_teardown_forgets_the_terminal(self, monkeypatch):
        backend = _backend(DIALOG_PANES[ASK_USER_QUESTION], native=TerminalStatus.IDLE)
        with _terminal(_claude(), backend):
            _refused("term-1")
            _refused("term-2")
            monkeypatch.setattr(ts, "get_herdr_inbox_service", lambda: None)
            monkeypatch.setattr(ts.fifo_manager, "stop_reader", lambda terminal_id: True)
            monkeypatch.setattr(ts.provider_manager, "cleanup_provider", lambda terminal_id: True)
            monkeypatch.setattr(ts.ephemeral_service, "release", lambda *a, **k: None)
            ts.dismantle_terminal_runtime(
                "term-1", {"tmux_session": "cao-session", "tmux_window": "developer-abcd"}
            )
        assert set(ts._pane_check_holding) == {"term-2"}


class TestQuestionOnScreen:
    """``question_on_screen``: the same read for the web page, which only asks."""

    @pytest.mark.parametrize("name", sorted(DIALOG_PANES))
    def test_sees_each_dialog_and_starts_no_hold(self, name):
        backend = _backend(DIALOG_PANES[name], native=TerminalStatus.IDLE)
        with _terminal(_claude(), backend):
            assert ts.question_on_screen("term-1") is True
        assert ts._pane_check_holding == {}

    @pytest.mark.parametrize("name", sorted(READY_PANES))
    def test_sees_none_on_a_ready_pane(self, name):
        with _terminal(_claude(), _backend(READY_PANES[name], native=TerminalStatus.IDLE)):
            assert ts.question_on_screen("term-1") is False

    @pytest.mark.parametrize("pane", ["", " \n ", OSError("herdr is gone")])
    def test_a_screen_it_cannot_read_is_unknown(self, pane):
        with _terminal(_claude(), _backend(pane, native=TerminalStatus.IDLE)):
            assert ts.question_on_screen("term-1") is None

    @pytest.mark.parametrize("case", ["tmux", "provider that cannot tell", "no provider"])
    def test_reads_no_pane_where_it_cannot_help(self, case):
        backend = _backend(
            DIALOG_PANES[ASK_USER_QUESTION],
            native=TerminalStatus.IDLE,
            event_inbox=case != "tmux",
        )
        provider = {
            "tmux": _claude(),
            "provider that cannot tell": CodexProvider("term-1", "cao-session", "developer-abcd"),
            "no provider": None,
        }[case]
        with _terminal(provider, backend, status=TerminalStatus.IDLE):
            assert ts.question_on_screen("term-1") is False
        assert _screen_reads(backend) == []
