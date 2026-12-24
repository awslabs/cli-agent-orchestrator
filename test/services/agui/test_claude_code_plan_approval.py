"""Approving a Claude Code plan must not switch the session to auto mode.

The recorded plan dialog (``claude_code_2351_plan_approval.txt``) is::

    Would you like to proceed?

    ❯ 1. Yes, and use auto mode
      2. Yes, manually approve edits
      3. Tell Claude what to change

Enter selects the row under the cursor, and the cursor starts on row 1. Reading this dialog
as waiting on the default screen path raises an AG-UI approval card; an approve that sent a
bare Enter would then turn on auto mode, after which later permission prompts never reach the
operator. These tests drive the real ``ApprovalBridge`` and construct against the recorded
screen and model what the keys it sends would select.
"""

from __future__ import annotations

import asyncio
import re
import time
from pathlib import Path
from typing import Any, Callable, List, Optional, Tuple
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from cli_agent_orchestrator.api.main import app
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers.claude_code import ClaudeCodeProvider, find_plan_dialog
from cli_agent_orchestrator.services.agui import handoff_approval
from cli_agent_orchestrator.services.agui.approval_bridge import ApprovalBridge
from cli_agent_orchestrator.services.agui.base import RecordingUiEmitter
from cli_agent_orchestrator.services.agui.handoff_approval import (
    AgentHandoffWithApproval,
    ApprovalDecision,
    DeliveryError,
    classify_reason,
)
from cli_agent_orchestrator.utils.text import plain_screen_text

FIXTURES = Path(__file__).resolve().parents[2] / "providers" / "fixtures"
TID = "term-plan"
SAFE = "Yes, manually approve edits"
AUTO = "Yes, and use auto mode"


_REAL_POLL_SECONDS = handoff_approval._CURSOR_POLL_SECONDS


@pytest.fixture(autouse=True)
def _fast_redraw_polls(monkeypatch):
    """The wait for the redraw is real in production (about a second at most); tests poll at once."""
    monkeypatch.setattr(handoff_approval, "_CURSOR_POLL_SECONDS", 0.0, raising=False)


def _plan_rows() -> List[str]:
    text = (FIXTURES / "claude_code_2351_plan_approval.txt").read_text(encoding="utf-8")
    return [r.rstrip() for r in text.split("\n") if r.strip()]


def _screen(cursor: int = 1) -> str:
    """The recorded plan dialog with the cursor ``❯`` on option ``cursor`` (1-based)."""
    out = []
    for row in _plan_rows():
        body = row.strip()
        if body.startswith("❯"):
            body = body[1:].strip()
        if body[:3] == f"{cursor}. ":
            out.append("   ❯ " + body)
        elif body[:1] in "123" and body[1:3] == ". ":
            out.append("     " + body)
        else:
            out.append(row)
    return "\n".join(out)


def _selected_by(keys: List[str], screen: str) -> Optional[str]:
    """Text of the option the keys select. Down/Up move the cursor, Enter selects, no wrap."""
    options: List[str] = []
    cursor = 0
    for row in screen.split("\n"):
        s = row.strip()
        marked = s.startswith("❯")
        if marked:
            s = s[1:].strip()
        if s[:1].isdigit() and s[1:3] == ". ":
            if marked:
                cursor = len(options)
            options.append(s[3:])
    for key in keys:
        if key == "Down":
            cursor = min(cursor + 1, len(options) - 1)
        elif key == "Up":
            cursor = max(cursor - 1, 0)
        elif key == "Enter":
            return options[cursor]
        else:
            return None
    return None


_NUMBERED = re.compile(r"^(\s*)(?:❯\s*)?(\d+\. .*)$")
_GONE = "● Done.\n────────────\n❯ \n────────────"


def _set_cursor(screen: str, index: int) -> str:
    """``screen`` with the cursor ``❯`` on the numbered row ``index`` (0-based), in ``_screen``'s
    layout. A screen with no numbered rows is returned as it is."""
    lines = screen.split("\n")
    rows = [i for i, line in enumerate(lines) if _NUMBERED.match(line)]
    for n, i in enumerate(rows):
        match = _NUMBERED.match(lines[i])
        assert match is not None
        lines[i] = ("   ❯ " if n == index else "     ") + match.group(2)
    return "\n".join(lines)


def _cursor_index(screen: str) -> Optional[int]:
    rows = [line for line in screen.split("\n") if _NUMBERED.match(line)]
    marked = [n for n, line in enumerate(rows) if "❯" in line]
    return marked[0] if len(marked) == 1 else None


def _four_rows(cursor: int) -> str:
    """The recorded dialog with one more row, so the cursor can be on row 3 and still be live.
    SYNTHETIC: no 4-row plan dialog was recorded."""
    lines = _screen(cursor=1).replace("3. Tell Claude", "4. Tell Claude").split("\n")
    at = next(i for i, line in enumerate(lines) if SAFE in line)
    lines.insert(at + 1, "     3. Keep planning")
    return _set_cursor("\n".join(lines), cursor - 1)


class _Terminal:
    """A Claude Code pane showing a plan dialog, and what keys do to it.

    Up and Down move the cursor one row (no wrap), Enter selects the row under it and the
    dialog goes away. A key changes the pane at once, but the screen CAO reads shows it only
    after ``lag`` reads that still show the frame before it (the redraw). ``press(key, lag=0)``
    is a key that is drawn by the next read, as a person's key can be while CAO's own is still
    in flight. A test that sets ``screen`` changes the pane and the frame at once.
    """

    def __init__(self, screen: Optional[str], lag: int = 0) -> None:
        self._true = screen
        self._frames: List[Tuple[int, Optional[str]]] = [(0, screen)]
        self.lag = lag
        self.reads = 0
        self.selected: Optional[str] = None

    @property
    def screen(self) -> Optional[str]:
        return self._true

    @screen.setter
    def screen(self, value: Optional[str]) -> None:
        self._true = value
        self._frames = [(0, value)]

    def read(self, terminal_id: str) -> Optional[str]:
        self.reads += 1
        shown = self._frames[0][1]
        for due, frame in self._frames:
            if due <= self.reads:
                shown = frame
        return shown

    def press(self, key: str, lag: Optional[int] = None) -> None:
        """A key reaches the pane (from CAO or from a person)."""
        if self._true is None:
            return
        at = _cursor_index(self._true)
        if at is None:
            return
        if key == "Enter":
            self.selected = _selected_by(["Enter"], self._true)
            self._true = _GONE
        elif key in ("Up", "Down"):
            count = len([ln for ln in self._true.split("\n") if _NUMBERED.match(ln)])
            moved = at + (1 if key == "Down" else -1)
            self._true = _set_cursor(self._true, max(0, min(count - 1, moved)))
        shown_after = self.reads + (self.lag if lag is None else lag) + 1
        self._frames.append((shown_after, self._true))


class _Delivery:
    """Sends keys to a ``_Terminal`` and records the ones that arrived."""

    def __init__(self, terminal: Optional[_Terminal] = None) -> None:
        self.terminal = terminal
        self.keys: List[Tuple[str, str]] = []
        self.fail_on: Optional[str] = None
        self.before_key: Optional[Callable[[str], None]] = None
        self.delay = 0.0

    def send_input(self, terminal_id: str, text: str, **kwargs: Any) -> None:
        self.keys.append(("input", text))

    def send_special_key(self, terminal_id: str, key: str) -> bool:
        if self.delay:
            time.sleep(self.delay)
        if self.before_key is not None:
            self.before_key(key)
        if key == self.fail_on:
            self.fail_on = None
            raise RuntimeError("tmux send-keys failed")
        self.keys.append(("key", key))
        if self.terminal is not None:
            self.terminal.press(key)
        return True

    @property
    def sent(self) -> List[str]:
        return [v for kind, v in self.keys if kind == "key"]


def _card(
    screen: str, *, reader: bool = True, live: Optional[str] = None, lag: int = 0
) -> Tuple[AgentHandoffWithApproval, _Delivery, Any, _Terminal]:
    """Raise a card for ``screen`` through the real bridge. ``live`` is what the screen shows
    when the operator answers, ``screen`` when it is omitted."""
    terminal = _Terminal(screen, lag=lag)
    delivery = _Delivery(terminal)
    construct = AgentHandoffWithApproval(
        RecordingUiEmitter(),
        answer_delivery=delivery,
        get_screen_fn=terminal.read if reader else None,
    )
    bridge = ApprovalBridge(
        construct,
        get_screen_fn=lambda _tid: screen,
        get_provider_fn=lambda _tid: "claude_code",
        get_session_fn=lambda _tid: "s",
    )
    asyncio.run(bridge._on_waiting(TID))
    pending = construct.pending()
    assert len(pending) == 1, "the plan dialog must raise exactly one card"
    terminal.screen = screen if live is None else live
    return construct, delivery, pending[0], terminal


def _resume(construct: AgentHandoffWithApproval, interrupt: Any, decision: ApprovalDecision):
    return asyncio.run(construct.resume(interrupt.id, decision))


def _other_wording(screen: str) -> str:
    """A plan dialog with no option that approves without a mode change. Synthetic: the
    rows are the recorded ones with row 2 reworded; no such wording was recorded."""
    assert SAFE in screen
    return screen.replace(SAFE, "Yes, clear context and auto-accept edits")


def test_approving_the_recorded_plan_dialog_never_selects_auto_mode():
    """The reproduction. On f80c1483 the card is ``claude-code:unknown_prompt`` and approve
    sends a bare Enter, which selects the cursor row, ``1. Yes, and use auto mode``.

    Whatever a fixed build does (refuse the approve, or walk to another row), what the sent
    keys select must not be the auto-mode row."""
    screen = _screen(cursor=1)
    assert f"❯ 1. {AUTO}" in screen
    construct, delivery, interrupt, _ = _card(screen)

    try:
        _resume(construct, interrupt, ApprovalDecision.APPROVE)
    except ValueError:
        pass  # refused before anything was sent: also safe

    assert _selected_by(delivery.sent, screen) != AUTO, f"approve sent {delivery.sent!r}"


# The plan dialog has its own reason ---------------------------------------------------------


def test_plan_dialog_has_its_own_reason():
    assert classify_reason("claude_code", _screen()) == "claude-code:plan_approval"


@pytest.mark.parametrize(
    "name",
    ["write_permission_prompt", "bash_permission_prompt", "edit_permission_prompt"],
)
def test_permission_dialogs_keep_permission_request(name):
    rows = (FIXTURES / f"claude_code_2351_{name}.txt").read_text(encoding="utf-8")
    assert classify_reason("claude_code", rows) == "claude-code:permission_request"


@pytest.mark.parametrize(
    "footer",
    [
        "Enter to confirm · esc to cancel",
        "↑/↓ to navigate · esc to cancel",
        "ctrl+g to edit in VS Code · tab to amend · esc to cancel",
    ],
)
def test_a_plan_dialog_whose_footer_also_matches_the_waiting_pattern_is_still_plan_approval(footer):
    """A version that draws one of these under the plan dialog would, with the plan check after
    the waiting-pattern check, make it a permission request, and approve a bare Enter."""
    from cli_agent_orchestrator.providers.claude_code import WAITING_USER_ANSWER_PATTERN

    shown = _screen(cursor=1) + f"\n\n   {footer}"
    assert re.search(WAITING_USER_ANSWER_PATTERN, plain_screen_text(shown)), "the premise"
    assert classify_reason("claude_code", shown) == "claude-code:plan_approval"

    construct, delivery, interrupt, terminal = _card(shown)
    assert interrupt.reason == "claude-code:plan_approval"
    assert interrupt.options == ["approve", "deny"]
    _resume(construct, interrupt, ApprovalDecision.APPROVE)
    assert delivery.sent == ["Down", "Enter"]
    assert terminal.selected == SAFE


def test_the_bash_dialog_question_is_still_a_permission_request():
    """'Do you want to proceed?' is not the plan question 'Would you like to proceed?'."""
    rows = (FIXTURES / "claude_code_2351_bash_permission_prompt.txt").read_text(encoding="utf-8")
    assert "Do you want to proceed?" in rows and "Would you like to proceed?" not in rows
    assert classify_reason("claude_code", rows) == "claude-code:permission_request"


def test_workspace_trust_and_ask_user_question_are_not_plan_approval():
    for name in ("workspace_trust_dialog", "ask_user_question"):
        rows = (FIXTURES / f"claude_code_2351_{name}.txt").read_text(encoding="utf-8")
        assert classify_reason("claude_code", rows) != "claude-code:plan_approval", name


def test_a_permission_dialog_with_a_row_that_is_the_plan_question_gets_no_approve():
    """A command whose text is exactly the plan question, on a Write, Edit or Bash dialog. With
    the plan check first it reads as a plan dialog. That is the fail-closed side: the dialog has
    no 'Yes, manually approve edits' row, so there is no approve and no key is sent."""
    rows = (FIXTURES / "claude_code_2351_bash_permission_prompt.txt").read_text(encoding="utf-8")
    quoted = rows.replace(" echo made-by-bash > b.txt", " Would you like to proceed?")
    assert "Would you like to proceed?" in quoted
    construct, delivery, interrupt, _ = _card(quoted)
    assert interrupt.reason == "claude-code:plan_approval"
    assert interrupt.options == ["deny"]
    with pytest.raises(ValueError, match="not supported"):
        _resume(construct, interrupt, ApprovalDecision.APPROVE)
    assert delivery.keys == []


def test_the_plan_question_in_a_sentence_is_not_a_plan_dialog():
    assert find_plan_dialog("The agent asked: Would you like to proceed? and waited.") is None
    assert classify_reason("claude_code", "I will ask: Would you like to proceed?") != (
        "claude-code:plan_approval"
    )


# Approve picks the option by its text, from wherever the cursor is -------------------------


@pytest.mark.parametrize(
    ("cursor", "keys"),
    [(1, ["Down", "Enter"]), (2, ["Enter"])],
)
def test_approve_selects_the_no_mode_change_option_from_any_cursor_position(cursor, keys):
    shown = _screen(cursor=1)
    construct, delivery, interrupt, terminal = _card(shown, live=_screen(cursor=cursor))
    assert interrupt.options == ["approve", "deny"]

    result = _resume(construct, interrupt, ApprovalDecision.APPROVE)

    assert result.resolved and result.outcome == "approve"
    assert delivery.sent == keys
    assert terminal.selected == SAFE


def test_approve_reads_the_cursor_when_the_operator_answers_not_when_the_card_was_raised():
    """The card was raised with the cursor on row 1. By the time of the answer it is on row 2;
    a walk planned from the card's screen would be Down, Enter, which selects row 3."""
    construct, delivery, interrupt, terminal = _card(_screen(cursor=1))
    terminal.screen = _screen(cursor=2)

    _resume(construct, interrupt, ApprovalDecision.APPROVE)

    assert delivery.sent == ["Enter"]
    assert terminal.selected == SAFE


def test_the_walk_goes_up_when_the_safe_option_is_above_the_cursor():
    """Reordered rows, safe option first and the cursor on row 2: one Up, then Enter."""
    base = _screen(cursor=1)
    swapped = base.replace(f"1. {AUTO}", f"1. {SAFE}", 1).replace(f"2. {SAFE}", f"2. {AUTO}", 1)
    swapped = swapped.replace("❯ 1.", "  1.").replace("   2.", " ❯ 2.", 1)
    assert _selected_by(["Enter"], swapped) == AUTO
    construct, delivery, interrupt, _ = _card(swapped)

    _resume(construct, interrupt, ApprovalDecision.APPROVE)

    assert delivery.sent == ["Up", "Enter"]
    assert _selected_by(delivery.sent, swapped) == SAFE


def test_a_cursor_on_the_last_row_is_not_a_live_dialog_so_approve_is_refused():
    """``_choice_dialog_shape`` wants two numbered rows from the cursor down, so a cursor on
    the last row is not read as a live dialog. Approve fails closed there rather than walking."""
    last = _screen(cursor=3)
    assert "❯ 3. Tell Claude what to change" in last
    dialog = find_plan_dialog(last)
    assert dialog is not None and dialog.cursor == 2 and not dialog.live
    construct, delivery, interrupt, _ = _card(last)
    assert interrupt.options == ["deny"]
    with pytest.raises(ValueError, match="not supported"):
        _resume(construct, interrupt, ApprovalDecision.APPROVE)
    assert delivery.keys == []


def test_the_option_is_found_by_text_not_by_row_number():
    """Reordered rows: the safe option is row 3 of 4 and the cursor is on row 2."""
    four = _four_rows(1)
    reordered = (
        four.replace(f"2. {SAFE}", "2. TMP")
        .replace("3. Keep planning", f"3. {SAFE}")
        .replace("2. TMP", "2. Keep planning")
    )
    reordered = _set_cursor(reordered, 1)
    assert _selected_by(["Enter"], reordered) == "Keep planning"
    construct, delivery, interrupt, terminal = _card(reordered)

    _resume(construct, interrupt, ApprovalDecision.APPROVE)

    assert delivery.sent == ["Down", "Enter"]
    assert terminal.selected == SAFE


def test_the_safe_option_on_the_last_row_gets_no_approve_because_its_cursor_could_not_be_seen():
    """A cursor on the last row is not read as a live dialog (see ``find_plan_dialog``), so
    after a walk to the last row CAO could not confirm the cursor before Enter. The approve is
    refused up front instead of walking there and stopping."""
    last = _set_cursor(
        _screen(cursor=1).replace(SAFE, "TMP").replace("Tell Claude what to change", SAFE), 0
    )
    last = last.replace("TMP", "Tell Claude what to change")
    assert f"3. {SAFE}" in last
    construct, delivery, interrupt, _ = _card(last)

    assert interrupt.options == ["deny"]
    with pytest.raises(ValueError, match="not supported"):
        _resume(construct, interrupt, ApprovalDecision.APPROVE)
    assert delivery.keys == []


# No option that keeps the mode: approve is not offered, and is refused ---------------------


def test_a_dialog_without_the_option_offers_no_approve_and_sends_no_approving_key():
    shown = _other_wording(_screen())
    construct, delivery, interrupt, _ = _card(shown)

    assert interrupt.reason == "claude-code:plan_approval"
    assert interrupt.options == ["deny"]
    with pytest.raises(ValueError, match="not supported"):
        _resume(construct, interrupt, ApprovalDecision.APPROVE)
    assert delivery.keys == []
    assert [i.id for i in construct.pending()] == [interrupt.id]


def test_without_a_screen_reader_approve_is_not_offered():
    construct, delivery, interrupt, _ = _card(_screen(), reader=False)

    assert interrupt.options == ["deny"]
    with pytest.raises(ValueError, match="not supported"):
        _resume(construct, interrupt, ApprovalDecision.APPROVE)
    assert delivery.keys == []


@pytest.mark.parametrize(
    "case",
    ["reworded", "dialog_gone", "no_screen", "two_cursors", "no_cursor", "dismissed_in_scrollback"],
)
def test_approve_is_refused_when_the_screen_no_longer_shows_a_safe_plan_dialog(case):
    shown = _screen(cursor=1)
    live = {
        "reworded": _other_wording(shown),
        "dialog_gone": "● Done.\n────────────\n❯ \n────────────",
        "no_screen": None,
        "two_cursors": shown.replace("     2.", "   ❯ 2."),
        "no_cursor": shown.replace("❯ ", "  "),
        "dismissed_in_scrollback": shown + "\n● Plan approved.\n────────────\n❯ \n────────────",
    }[case]
    construct, delivery, interrupt, terminal = _card(shown)
    terminal.screen = live

    with pytest.raises(ValueError, match="Cannot approve this plan"):
        _resume(construct, interrupt, ApprovalDecision.APPROVE)

    assert delivery.keys == []
    assert not construct.get_interrupt(interrupt.id).resolved


def test_a_reader_that_raises_is_treated_as_no_screen():
    construct, delivery, interrupt, terminal = _card(_screen())

    def broken(_tid: str) -> Optional[str]:
        raise RuntimeError("screen gone")

    construct._get_screen_fn = broken
    with pytest.raises(ValueError, match="Cannot approve this plan"):
        _resume(construct, interrupt, ApprovalDecision.APPROVE)
    assert delivery.keys == []


def test_rows_not_numbered_one_to_n_choose_nothing():
    odd = _screen().replace("2. Yes, manually", "5. Yes, manually")
    dialog = find_plan_dialog(odd)
    assert dialog is not None and dialog.options == () and not dialog.live
    construct, delivery, interrupt, _ = _card(odd)
    assert interrupt.options == ["deny"]


# Reject still rejects, without choosing a row ----------------------------------------------


@pytest.mark.parametrize("cursor", [1, 2, 3])
def test_deny_sends_escape_from_any_cursor_position(cursor):
    construct, delivery, interrupt, _ = _card(_screen(cursor=cursor))

    result = _resume(construct, interrupt, ApprovalDecision.DENY)

    assert result.outcome == "deny"
    assert delivery.sent == ["Escape"]


def test_deny_works_when_approve_is_not_available():
    construct, delivery, interrupt, _ = _card(_other_wording(_screen()), reader=False)

    _resume(construct, interrupt, ApprovalDecision.DENY)

    assert delivery.sent == ["Escape"]


def test_edit_is_not_offered_on_the_plan_dialog():
    construct, delivery, interrupt, _ = _card(_screen())
    assert "edit" not in interrupt.options
    with pytest.raises(ValueError, match="not supported"):
        asyncio.run(construct.resume(interrupt.id, ApprovalDecision.EDIT, edited_text="x"))
    assert delivery.keys == []


# A retry after part of the walk continues it ----------------------------------------------


def test_retry_after_the_walk_was_cut_off_sends_only_the_keys_that_are_left():
    """Down arrived, Enter failed. The cursor is now on the safe row, so a plan made again
    from the screen would be a bare Enter counted from row 2 and the retry has to send exactly
    that one Enter, not a second walk."""
    construct, delivery, interrupt, terminal = _card(_screen(cursor=1))
    delivery.fail_on = "Enter"

    with pytest.raises(DeliveryError):
        _resume(construct, interrupt, ApprovalDecision.APPROVE)
    assert delivery.sent == ["Down"]
    assert not construct.get_interrupt(interrupt.id).resolved

    terminal.screen = _screen(cursor=2)
    result = _resume(construct, interrupt, ApprovalDecision.APPROVE)

    assert result.resolved and result.outcome == "approve"
    assert delivery.sent == ["Down", "Enter"]


def test_a_retry_after_a_failed_enter_works_the_walk_out_again_from_the_screen_as_it_is():
    """Down arrived, Enter failed, and then a person pressed Up. Nothing is pinned from the first
    attempt: the retry reads the cursor on row 1 and walks Down again, then checks, then Enter.
    Continuing the first walk with a bare Enter would select auto mode."""
    construct, delivery, interrupt, terminal = _card(_screen(cursor=1))
    delivery.fail_on = "Enter"
    with pytest.raises(DeliveryError):
        _resume(construct, interrupt, ApprovalDecision.APPROVE)
    assert delivery.sent == ["Down"]

    terminal.press("Up")  # a person
    result = _resume(construct, interrupt, ApprovalDecision.APPROVE)

    assert result.resolved and result.outcome == "approve"
    assert delivery.sent == ["Down", "Down", "Enter"]
    assert terminal.selected == SAFE


def test_a_deny_after_a_failed_enter_is_escape_not_the_rest_of_the_approve_walk():
    construct, delivery, interrupt, terminal = _card(_screen(cursor=1))
    delivery.fail_on = "Enter"
    with pytest.raises(DeliveryError):
        _resume(construct, interrupt, ApprovalDecision.APPROVE)

    result = _resume(construct, interrupt, ApprovalDecision.DENY)

    assert result.outcome == "deny"
    assert delivery.sent == ["Down", "Escape"]
    assert terminal.selected is None


# The walk is read, sent and checked under the per-terminal delivery lock ----------------------


@pytest.mark.parametrize(("cursor", "keys"), [(1, ["Down", "Enter"]), (3, ["Up", "Enter"])])
def test_the_walk_from_row_1_and_row_3_ends_on_the_safe_row(cursor, keys):
    shown = _four_rows(cursor)
    dialog = find_plan_dialog(shown)
    assert dialog is not None and dialog.live and dialog.cursor == cursor - 1
    construct, delivery, interrupt, terminal = _card(shown)
    assert interrupt.options == ["approve", "deny"]

    _resume(construct, interrupt, ApprovalDecision.APPROVE)

    assert delivery.sent == keys
    assert terminal.selected == SAFE


def test_a_person_pressing_up_before_the_walk_does_not_send_enter_on_auto_mode():
    """The cursor is read on row 3, so the keys are Up, Enter. A person presses Up first, CAO's
    Up lands on row 1, and an Enter sent blind would select 'Yes, and use auto mode'."""
    shown = _four_rows(3)
    construct, delivery, interrupt, terminal = _card(shown)
    pressed: List[str] = []

    def person(key: str) -> None:
        if not pressed:
            pressed.append(key)
            terminal.press("Up")

    delivery.before_key = person

    with pytest.raises(ValueError, match="Cannot approve this plan"):
        _resume(construct, interrupt, ApprovalDecision.APPROVE)

    assert delivery.sent == ["Up"], delivery.sent
    assert terminal.selected is None
    assert _cursor_index(terminal.screen or "") == 0
    assert not construct.get_interrupt(interrupt.id).resolved
    assert [i.id for i in construct.pending()] == [interrupt.id]


def test_a_card_whose_screen_reader_is_gone_by_the_answer_is_refused_and_sends_nothing():
    construct, delivery, interrupt, _ = _card(_screen(cursor=1))
    construct._get_screen_fn = None

    with pytest.raises(ValueError, match="Cannot approve this plan"):
        _resume(construct, interrupt, ApprovalDecision.APPROVE)

    assert delivery.keys == []


def test_an_interrupt_that_expires_during_a_refused_walk_stays_expired_and_gets_no_enter():
    """The dialog went away while the walk was being sent (the interrupt expired). The walk
    stops without an Enter, and the answer is the expiry, not an error."""
    construct, delivery, interrupt, terminal = _card(_four_rows(3))
    pressed: List[str] = []

    def person_and_expiry(key: str) -> None:
        if not pressed:
            pressed.append(key)
            terminal.press("Up")  # CAO's Up will land on row 1, so the check will refuse
            construct.expire(TID)

    delivery.before_key = person_and_expiry

    result = _resume(construct, interrupt, ApprovalDecision.APPROVE)

    assert result.resolved and result.outcome == "expired"
    assert delivery.sent == ["Up"]
    assert terminal.selected is None


def test_a_deny_after_a_refused_walk_sends_escape_and_no_enter():
    """The walk sent Down and was refused because the redraw was slow. The operator then
    presses deny on the card that is still open. By then the redraw has landed and the cursor
    is on the safe row, so continuing the approve walk would send Enter: an approve after the
    operator said deny."""
    construct, delivery, interrupt, terminal = _card(_screen(cursor=1), lag=10_000)
    with pytest.raises(ValueError, match="Cannot approve this plan"):
        _resume(construct, interrupt, ApprovalDecision.APPROVE)
    assert delivery.sent == ["Down"]
    terminal.screen = terminal.screen  # the redraw lands: the cursor is on the safe row now

    result = _resume(construct, interrupt, ApprovalDecision.DENY)

    assert result.resolved and result.outcome == "deny"
    assert delivery.sent == ["Down", "Escape"], delivery.sent
    assert terminal.selected is None


def test_an_approve_retried_after_a_refusal_ends_on_the_safe_row_and_never_one_past_it():
    """The first attempt's Down has moved the cursor to the safe row. The retry reads the
    screen as it is now, so it sends only Enter, not another Down."""
    construct, delivery, interrupt, terminal = _card(_screen(cursor=1), lag=10_000)
    with pytest.raises(ValueError, match="Cannot approve this plan"):
        _resume(construct, interrupt, ApprovalDecision.APPROVE)
    terminal.screen = terminal.screen  # the redraw lands

    result = _resume(construct, interrupt, ApprovalDecision.APPROVE)

    assert result.outcome == "approve"
    assert delivery.sent == ["Down", "Enter"], delivery.sent
    assert terminal.selected == SAFE


def test_an_approve_retried_on_a_screen_that_still_shows_the_old_cursor_sends_no_enter():
    """The redraw has not landed at the retry either: the screen shows row 1 although the
    pane is on row 2. The retry plans from that, walks Down to row 3, and the check before
    Enter does not see the safe row, so nothing selects row 3."""
    construct, delivery, interrupt, terminal = _card(_screen(cursor=1), lag=10_000)
    for _ in range(2):
        with pytest.raises(ValueError, match="Cannot approve this plan"):
            _resume(construct, interrupt, ApprovalDecision.APPROVE)

    assert "Enter" not in delivery.sent
    assert terminal.selected is None
    assert not construct.get_interrupt(interrupt.id).resolved


def _scripted(construct: AgentHandoffWithApproval, screens: List[Optional[str]]) -> List[int]:
    """Make the construct's screen reader return ``screens`` in order, then the last one for
    ever. Returns the list that records one entry per read."""
    reads: List[int] = []

    def read(_tid: str) -> Optional[str]:
        reads.append(1)
        return screens[min(len(reads), len(screens)) - 1]

    construct._get_screen_fn = read
    return reads


def _trace(monkeypatch, construct, delivery, *, real_interval: bool = False) -> List[Any]:
    """Record reads, keys and sleeps in the order they happen. Sleeps take no time."""
    events: List[Any] = []
    inner = construct._get_screen_fn
    assert inner is not None

    def read(tid: str) -> Optional[str]:
        events.append("read")
        return inner(tid)

    construct._get_screen_fn = read
    delivery.before_key = lambda key: events.append(key)

    async def fake_sleep(delay: float) -> None:
        events.append("sleep")
        if real_interval:
            events.append(delay)

    monkeypatch.setattr(handoff_approval.asyncio, "sleep", fake_sleep)
    return events


def test_a_person_up_that_is_drawn_while_caos_up_is_one_read_late_sends_no_enter():
    """The cursor is read on row 3, so the keys are Up, Enter. A person's Up is already drawn
    (the screen shows row 2, the safe row) but CAO's own Up arrives one read later (the pane is
    on row 1). A check that Enter may follow the first read showing the safe row sends Enter
    on 'Yes, and use auto mode'. Two reads in a row on the safe row are needed, and the second
    one shows row 1."""
    construct, delivery, interrupt, terminal = _card(_four_rows(3), lag=1)
    pressed: List[str] = []

    def person(key: str) -> None:
        if not pressed:
            pressed.append(key)
            terminal.press("Up", lag=0)

    delivery.before_key = person

    with pytest.raises(ValueError, match="Cannot approve this plan"):
        _resume(construct, interrupt, ApprovalDecision.APPROVE)

    assert delivery.sent == ["Up"], delivery.sent
    assert terminal.selected is None
    assert _cursor_index(terminal.screen or "") == 0
    assert not construct.get_interrupt(interrupt.id).resolved


def test_the_safe_row_seen_once_and_then_another_row_sends_no_enter():
    """No walk is needed. The first confirming read shows the safe row, the next one does not,
    and it stays that way for the rest of the bounded wait."""
    safe, other = _screen(cursor=2), _screen(cursor=1)
    construct, delivery, interrupt, terminal = _card(safe)
    reads = _scripted(construct, [safe, safe, other])

    with pytest.raises(ValueError, match="Cannot approve this plan"):
        _resume(construct, interrupt, ApprovalDecision.APPROVE)

    assert delivery.keys == []
    assert len(reads) <= 1 + handoff_approval._PLAN_CURSOR_POLLS


def test_a_read_that_shows_another_row_resets_the_count_of_reads_on_the_safe_row():
    safe, other = _screen(cursor=2), _screen(cursor=1)
    construct, delivery, interrupt, terminal = _card(safe)
    reads = _scripted(construct, [safe, safe, other, safe, safe])

    result = _resume(construct, interrupt, ApprovalDecision.APPROVE)

    assert result.outcome == "approve"
    assert delivery.sent == ["Enter"]
    assert len(reads) == 5, "the count restarted after the read that showed another row"


def test_the_first_confirming_read_comes_one_interval_after_caos_own_key(monkeypatch):
    construct, delivery, interrupt, terminal = _card(_screen(cursor=1))
    events = _trace(monkeypatch, construct, delivery)

    _resume(construct, interrupt, ApprovalDecision.APPROVE)

    assert events == ["read", "Down", "sleep", "read", "sleep", "read", "Enter"], events
    assert terminal.selected == SAFE


def test_with_no_walk_two_reads_one_interval_apart_precede_the_single_enter(monkeypatch):
    construct, delivery, interrupt, terminal = _card(_screen(cursor=2))
    events = _trace(monkeypatch, construct, delivery)

    _resume(construct, interrupt, ApprovalDecision.APPROVE)

    assert events == ["read", "sleep", "read", "sleep", "read", "Enter"], events
    assert terminal.selected == SAFE


def test_the_added_wait_is_bounded_and_running_out_means_no_enter(monkeypatch):
    """Sleeps take no time here but are counted at their real length: the first read waits one
    interval and the whole wait is ``_PLAN_CURSOR_POLLS`` intervals, about 1.2 seconds."""
    monkeypatch.setattr(handoff_approval, "_CURSOR_POLL_SECONDS", _REAL_POLL_SECONDS)
    construct, delivery, interrupt, terminal = _card(_screen(cursor=1), lag=10_000)
    delays: List[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)

    monkeypatch.setattr(handoff_approval.asyncio, "sleep", fake_sleep)

    with pytest.raises(ValueError, match="Cannot approve this plan"):
        _resume(construct, interrupt, ApprovalDecision.APPROVE)

    assert delivery.sent == ["Down"]
    assert len(delays) == handoff_approval._PLAN_CURSOR_POLLS
    assert 0.2 <= sum(delays) <= 1.25, sum(delays)


def test_the_walk_waits_for_the_redraw_before_it_checks_the_cursor():
    construct, delivery, interrupt, terminal = _card(_screen(cursor=1), lag=3)

    _resume(construct, interrupt, ApprovalDecision.APPROVE)

    assert delivery.sent == ["Down", "Enter"]
    assert terminal.selected == SAFE


def test_a_redraw_that_never_comes_sends_no_enter_after_a_bounded_number_of_reads():
    construct, delivery, interrupt, terminal = _card(_screen(cursor=1), lag=10_000)
    reads_at_card = terminal.reads  # raising the card reads the screen once to see it can

    with pytest.raises(ValueError, match="Cannot approve this plan"):
        _resume(construct, interrupt, ApprovalDecision.APPROVE)

    assert delivery.sent == ["Down"]
    assert terminal.reads - reads_at_card <= 1 + handoff_approval._PLAN_CURSOR_POLLS
    assert not construct.get_interrupt(interrupt.id).resolved


def test_the_wait_for_the_redraw_is_bounded_at_about_a_second_and_a_fifth():
    """The first read waits one interval, then at most ``polls - 1`` more: ``polls`` intervals."""
    plan = handoff_approval._PLAN_CURSOR_POLLS * _REAL_POLL_SECONDS
    trust = handoff_approval._TRUST_CURSOR_POLLS * _REAL_POLL_SECONDS
    assert handoff_approval._PLAN_CURSOR_POLLS >= 3 and 0.4 <= plan <= 1.25
    assert handoff_approval._TRUST_CURSOR_POLLS >= 2 and trust <= plan


def test_the_cursor_already_on_the_safe_row_is_checked_before_the_single_enter():
    """No walk is needed, and the check still runs: the cursor moved between the read and Enter."""
    construct, delivery, interrupt, terminal = _card(_screen(cursor=2))
    reads_at_enter: List[Optional[int]] = []

    def at_enter(key: str) -> None:
        reads_at_enter.append(_cursor_index(terminal.screen or ""))

    delivery.before_key = at_enter
    _resume(construct, interrupt, ApprovalDecision.APPROVE)

    assert delivery.sent == ["Enter"]
    assert reads_at_enter == [1]
    assert terminal.reads >= 2, "one read to plan the walk and one to check before Enter"


def test_the_cursor_leaves_the_safe_row_before_a_single_enter():
    construct, delivery, interrupt, terminal = _card(_screen(cursor=2))
    real_read = terminal.read
    calls: List[int] = []

    def read(tid: str) -> Optional[str]:
        calls.append(1)
        if len(calls) >= 2:  # the check before Enter: a person has moved the cursor to row 1
            terminal.screen = _screen(cursor=1)
        return real_read(tid)

    construct._get_screen_fn = read
    with pytest.raises(ValueError, match="Cannot approve this plan"):
        _resume(construct, interrupt, ApprovalDecision.APPROVE)

    assert delivery.keys == []
    assert terminal.selected is None


def test_a_second_interrupt_on_the_same_terminal_cannot_interleave_its_walk():
    """Two cards for one terminal, both approved at once. Each walk is read, sent and checked
    under the terminal's delivery lock, so the second one reads the screen after the first has
    finished (the dialog is gone) and sends nothing. Planned before the lock, both would have
    been planned from the same screen and sent Down, Enter twice."""
    shown = _screen(cursor=1)
    construct, delivery, first, terminal = _card(shown)
    second = construct.on_provider_waiting(TID, "claude_code", shown, "s")
    assert second.id != first.id and second.options == ["approve", "deny"]
    delivery.delay = 0.02

    async def both():
        return await asyncio.gather(
            construct.resume(first.id, ApprovalDecision.APPROVE),
            construct.resume(second.id, ApprovalDecision.APPROVE),
            return_exceptions=True,
        )

    results = asyncio.run(both())

    assert delivery.sent == ["Down", "Enter"], delivery.sent
    assert terminal.selected == SAFE
    assert sum(isinstance(r, ValueError) for r in results) == 1, results
    assert sum(1 for r in results if not isinstance(r, Exception) and r.resolved) == 1


# The same path for the other permission dialogs --------------------------------------------


def _cursor_row_text(frame: str) -> List[str]:
    text = plain_screen_text(frame)
    out = []
    for row in text.split("\n"):
        body = row.strip()
        if body.startswith("❯"):
            out.append(body[1:].strip())
    return out


@pytest.mark.parametrize(
    "name",
    [
        "claude_code_2351_write_permission_prompt.txt",
        "claude_code_2351_write_permission_prompt_raw.txt",
        "claude_code_2351_write_permission_prompt_short_footer.txt",
        "claude_code_2351_bash_permission_prompt.txt",
        "claude_code_2351_edit_permission_prompt.txt",
        "claude_code_2332_write_permission_prompt_raw.txt",
        "claude_code_310_write_permission_prompt.txt",
        "claude_code_310_bash_permission_prompt.txt",
    ],
)
def test_recorded_permission_dialogs_have_the_cursor_on_the_single_use_yes(name):
    """Enter is what approve sends for ``claude-code:permission_request``. In every recorded
    Write, Edit and Bash dialog the cursor is on ``1. Yes``, which allows this one call; the
    "always allow" and mode-switching options are rows 2 and 3. No MCP or WebFetch dialog has
    been recorded, so nothing here says what Enter selects there."""
    frame = (FIXTURES / name).read_text(encoding="utf-8")
    assert _cursor_row_text(frame) == ["1. Yes"] or _cursor_row_text(frame)[-1] == "1. Yes", name
    for permission_row in _cursor_row_text(frame):
        assert "always" not in permission_row and "auto" not in permission_row


# The startup dialogs CAO answers itself: bypass warning, workspace trust, model upgrade -------
#
# Enter is the wrong answer on each of them: the cursor is on "No, exit" (bypass, and trust on
# 2.1.351) or on the upgrade's "Yes". Their footer, "enter to confirm · esc to cancel", is one
# the waiting pattern reads, so these tests pin both what each detection path reports and what
# the bridge would offer and send if one ever did read as waiting.

_BYPASS_LEGACY = (  # verbatim from test_claude_code_unit.py (hand-written, not a recording)
    "WARNING: Bypass Permissions mode\n"
    "❯ 1. No, exit\n"
    "  2. Yes, I accept\n"
    "Enter to select · ↑/↓ to navigate · Esc to cancel"
)
# The 2.1.352 shape the conductor described: lower-case footer, cursor on "No, exit". SYNTHETIC:
# no recording of this dialog is in the repository.
_BYPASS_352 = (
    " WARNING: Claude Code running in Bypass Permissions mode\n"
    "\n"
    " In Bypass Permissions mode, Claude Code will not ask for your approval before running\n"
    " potentially dangerous commands.\n"
    "\n"
    " ❯ 1. No, exit\n"
    "   2. Yes, I accept\n"
    "\n"
    " enter to confirm · esc to cancel\n"
)
_UPGRADE = (  # verbatim live capture, 2.1.235, from test_claude_code_unit.py
    "Newer Opus model available\n"
    "Currently pinned: Opus 4.6\n"
    "Latest available: Opus 5 (au.anthropic.claude-opus-5)\n"
    "Update settings to use Opus 5? Claude Code will restart to apply.\n"
    "❯ 1. Yes\n"
    "  2. No\n"
    "Enter to confirm · Esc to cancel\n"
)
_UPGRADE_LOWER = _UPGRADE.replace(
    "Enter to confirm · Esc to cancel", "enter to confirm · esc to cancel"
)
_TRUST = (FIXTURES / "claude_code_2351_workspace_trust_dialog.txt").read_text(encoding="utf-8")
_STARTUP_FRAMES = {
    "trust": (_TRUST, "claude-code:trust_prompt"),
    "bypass_legacy": (_BYPASS_LEGACY, "claude-code:bypass_prompt"),
    "bypass_352": (_BYPASS_352, "claude-code:bypass_prompt"),
    "upgrade": (_UPGRADE, "claude-code:model_upgrade_prompt"),
    "upgrade_lower": (_UPGRADE_LOWER, "claude-code:model_upgrade_prompt"),
}


@pytest.mark.parametrize("name", list(_STARTUP_FRAMES))
@patch("cli_agent_orchestrator.backends.registry._backend")
def test_startup_dialogs_do_not_read_as_waiting_on_either_path(mock_backend, name):
    frame = _STARTUP_FRAMES[name][0]
    mock_backend.get_native_status.return_value = None
    mock_backend.supports_event_inbox.return_value = False
    mock_backend.get_history.return_value = ""
    provider = ClaudeCodeProvider("t", "s", "w")

    assert provider.get_status(frame) != TerminalStatus.WAITING_USER_ANSWER
    assert provider.get_status_from_screen(frame.split("\n")) != TerminalStatus.WAITING_USER_ANSWER


@pytest.mark.parametrize("name", ["bypass_legacy", "bypass_352"])
def test_bypass_card_offers_deny_only_and_sends_no_enter(name):
    """If the bypass warning ever reads as waiting, the card has its own reason and only deny.
    Deny is Escape, the dialog's own 'esc to cancel'."""
    frame, reason = _STARTUP_FRAMES[name]
    assert classify_reason("claude_code", frame) == reason
    construct, delivery, interrupt, _ = _card(frame)

    assert interrupt.reason == reason
    assert interrupt.options == ["deny"]
    with pytest.raises(ValueError, match="not supported"):
        _resume(construct, interrupt, ApprovalDecision.APPROVE)
    assert delivery.keys == []
    _resume(construct, interrupt, ApprovalDecision.DENY)
    assert delivery.sent == ["Escape"]


@pytest.mark.parametrize("name", ["upgrade", "upgrade_lower"])
def test_model_upgrade_card_offers_no_action_because_escape_does_not_dismiss_it(name):
    """The startup handler declines this dialog by typing ``2``: a live run showed Escape leaving
    it standing. A deny that sends Escape would do nothing and the card would look answered, so
    the card has no actions and every answer is refused before a key is sent."""
    frame, reason = _STARTUP_FRAMES[name]
    construct, delivery, interrupt, _ = _card(frame)

    assert interrupt.reason == reason
    assert interrupt.options == []
    for decision in (ApprovalDecision.APPROVE, ApprovalDecision.DENY):
        with pytest.raises(ValueError, match="not supported"):
            _resume(construct, interrupt, decision)
    assert delivery.keys == []
    assert [i.id for i in construct.pending()] == [interrupt.id]


def test_model_upgrade_card_with_no_actions_is_a_valid_card_and_run_plane_interrupt():
    """The card contract (props are free JSON under the 8 KB bound) and the run plane both
    accept an empty ``options`` list."""
    from cli_agent_orchestrator.services.agui.run_plane import run_plane_stream

    emitter = RecordingUiEmitter()
    construct = AgentHandoffWithApproval(emitter, answer_delivery=_Delivery())
    interrupt = construct.on_provider_waiting(TID, "claude_code", _UPGRADE, "s")
    card = [e["props"] for e in emitter.intents if e["component"] == "approval_card"][-1]
    assert card["options"] == []

    frames = asyncio.run(
        _collect(run_plane_stream(input_data=_run_input(), approval_construct=construct))
    )
    finished = frames[-1]
    assert finished["type"] == "RUN_FINISHED" and finished["outcome"]["type"] == "interrupt"
    assert finished["outcome"]["interrupts"][0]["id"] == interrupt.id
    assert finished["outcome"]["interrupts"][0]["metadata"]["options"] == []


def test_trust_card_offers_no_approve_while_the_cursor_is_on_no_exit():
    assert "❯ No, exit" in _TRUST
    construct, delivery, interrupt, _ = _card(_TRUST)

    assert interrupt.reason == "claude-code:trust_prompt"
    assert interrupt.options == ["deny"]
    with pytest.raises(ValueError, match="not supported"):
        _resume(construct, interrupt, ApprovalDecision.APPROVE)
    assert delivery.keys == []


_ON_TRUST = _TRUST.replace("❯ No, exit", "  No, exit").replace(
    "  Yes, I trust this folder", "❯ Yes, I trust this folder"
)


def test_trust_card_keeps_approve_when_the_cursor_is_on_the_trust_row():
    assert "❯ Yes, I trust this folder" in _ON_TRUST
    construct, delivery, interrupt, _ = _card(_ON_TRUST)

    assert interrupt.options == ["approve", "deny"]
    _resume(construct, interrupt, ApprovalDecision.APPROVE)
    assert delivery.sent == ["Enter"]


def test_trust_card_keeps_approve_on_the_numbered_layout_with_the_cursor_on_the_trust_row():
    numbered = (
        "Do you trust the files in this folder?\n❯ 1. Yes, I trust this folder\n  2. No, exit"
    )
    _, _, interrupt, _ = _card(numbered)
    assert interrupt.options == ["approve", "deny"]


def test_the_trust_words_alone_get_no_approve():
    """The trust words with no option rows and no title are a cut capture, not a whole trust
    dialog. The card is a trust card, so it is never an unchecked Enter: approve needs the
    cursor on the trust row of a whole dialog, which is not there, so it is deny-only and an
    approve is refused with no key sent."""
    construct, delivery, interrupt, _ = _card("Yes, I trust this folder")

    assert interrupt.reason == "claude-code:trust_prompt"
    assert interrupt.options == ["deny"]
    with pytest.raises(ValueError):
        _resume(construct, interrupt, ApprovalDecision.APPROVE)
    assert delivery.sent == []
    assert delivery.keys == []


def test_a_cut_trust_capture_with_a_legacy_footer_is_a_deny_only_trust_card():
    """The capture lost the title and the No row. It is a trust card, not a permission card
    with a bare Enter, so approve is not offered and no key is sent."""
    construct, delivery, interrupt, _ = _card(
        "  Yes, I trust this folder\n Enter to confirm · Esc to cancel"
    )

    assert interrupt.reason == "claude-code:trust_prompt"
    assert interrupt.options == ["deny"]
    with pytest.raises(ValueError):
        _resume(construct, interrupt, ApprovalDecision.APPROVE)
    assert delivery.sent == []
    assert delivery.keys == []


def test_a_write_preview_with_the_trust_words_stays_a_permission_card():
    """The words in a preview above a permission dialog do not make a trust card."""
    _, _, interrupt, _ = _card(
        " Write(notes.md)\n  Yes, I trust this folder\n Do you want to create notes.md?\n"
        " ❯ 1. Yes\n   2. No\n Esc to cancel · Tab to amend"
    )
    assert interrupt.reason == "claude-code:permission_request"


def test_a_trust_dialog_the_shape_check_misses_gets_no_bare_enter():
    """A trust dialog with a stray prompt row after it fails the shape check and is read as a
    permission dialog with a legacy footer. The trust words are on screen, so its approve is
    not a bare Enter: it needs the cursor on a row that is exactly "Yes", which is not there."""
    construct, delivery, interrupt, _ = _card(
        "Accessing workspace:\n❯ No, exit\n Yes, I trust this folder\n"
        "Enter to confirm · Esc to cancel\n❯"
    )

    assert "approve" not in interrupt.options
    with pytest.raises(ValueError):
        _resume(construct, interrupt, ApprovalDecision.APPROVE)
    assert delivery.sent == []
    assert delivery.keys == []


def test_a_titleless_trust_menu_is_deny_only():
    """A menu with the trust rows and "No, exit" but no trust title: the card is a trust card
    (the raw tail can miss the title), and its approve is not offered or sent."""
    menu = (
        "Pick one:\n❯ 1. Yes, I trust this repository\n  2. No, exit\n"
        " enter to confirm · esc to cancel"
    )
    construct, delivery, interrupt, _ = _card(menu)

    assert interrupt.reason == "claude-code:trust_prompt"
    assert interrupt.options == ["deny"]
    with pytest.raises(ValueError):
        _resume(construct, interrupt, ApprovalDecision.APPROVE)
    assert delivery.sent == []
    assert delivery.keys == []


@pytest.mark.parametrize(
    "shown",
    [
        "no_cursor_glyph",
        "cursor_on_other_row_numbered",
        "quoted_trust_row_under_the_cursor_on_no",
        "two_cursors",
    ],
)
def test_trust_card_offers_no_approve_unless_the_cursor_is_seen_on_the_trust_row(shown):
    """Since 2.1.250 the default cursor is on 'No, exit', where Enter quits Claude Code. A screen
    that lost the glyph (the raw fallback, or a selection drawn in inverse video) must not get
    an approve, and neither must one where the trust row only looks like it carries the cursor."""
    screens = {
        "no_cursor_glyph": _ON_TRUST.replace("❯ ", "  "),
        "cursor_on_other_row_numbered": (
            "Do you trust the files in this folder?\n❯ 1. No, exit\n  2. Yes, I trust this folder"
        ),
        "quoted_trust_row_under_the_cursor_on_no": _TRUST.replace(
            "   Yes, I trust this folder", " > Yes, I trust this folder"
        ),
        "two_cursors": _ON_TRUST.replace("  No, exit", "❯ No, exit"),
    }
    construct, delivery, interrupt, _ = _card(screens[shown])

    assert interrupt.reason == "claude-code:trust_prompt"
    assert interrupt.options == ["deny"], screens[shown]
    with pytest.raises(ValueError, match="not supported"):
        _resume(construct, interrupt, ApprovalDecision.APPROVE)
    assert delivery.keys == []


def test_a_quoted_greater_than_row_elsewhere_does_not_take_away_a_seen_cursor_on_the_trust_row():
    shown = "> an unrelated quoted line\n" + _ON_TRUST
    _, _, interrupt, _ = _card(shown)
    assert interrupt.options == ["approve", "deny"]


def _run_input(resume: Optional[List[dict]] = None) -> dict:
    data: dict = {
        "threadId": "thread-1",
        "runId": "run-1",
        "state": {},
        "messages": [],
        "tools": [],
        "context": [],
        "forwardedProps": {},
    }
    if resume is not None:
        data["resume"] = resume
    return data


async def _collect(gen) -> List[dict]:
    """The frames of a run plane stream, parsed."""
    import json

    frames: List[dict] = []
    async for raw in gen:
        for line in raw.strip().split("\n"):
            if line.startswith("data: "):
                frames.append(json.loads(line[len("data: ") :]))
    return frames


def test_trust_approve_reads_the_screen_again_and_sends_no_enter_when_the_cursor_moved():
    """The card is raised with the cursor on 'Yes, I trust this folder'. A person presses Up in
    the pane, so by the answer the cursor is on 'No, exit', where Enter quits Claude Code."""
    construct, delivery, interrupt, terminal = _card(_ON_TRUST)
    assert interrupt.options == ["approve", "deny"]
    terminal.screen = _TRUST  # a person pressed Up: the cursor is on 'No, exit'

    with pytest.raises(ValueError, match="Cannot approve this trust prompt"):
        _resume(construct, interrupt, ApprovalDecision.APPROVE)

    assert delivery.keys == []
    assert [i.id for i in construct.pending()] == [interrupt.id]

    terminal.screen = _ON_TRUST  # the cursor is back on the trust row
    result = _resume(construct, interrupt, ApprovalDecision.APPROVE)
    assert result.outcome == "approve"
    assert delivery.sent == ["Enter"]


@pytest.mark.parametrize("live", [None, "no_cursor", "dialog_gone"])
def test_trust_approve_is_refused_when_the_cursor_is_not_seen_at_the_answer(live):
    construct, delivery, interrupt, terminal = _card(_ON_TRUST)
    terminal.screen = {
        None: None,
        "no_cursor": _ON_TRUST.replace("❯ ", "  "),
        "dialog_gone": _GONE,
    }[live]

    with pytest.raises(ValueError, match="Cannot approve this trust prompt"):
        _resume(construct, interrupt, ApprovalDecision.APPROVE)

    assert delivery.keys == []
    assert not construct.get_interrupt(interrupt.id).resolved


def test_trust_deny_after_a_refused_approve_is_escape():
    construct, delivery, interrupt, terminal = _card(_ON_TRUST)
    terminal.screen = _TRUST
    with pytest.raises(ValueError):
        _resume(construct, interrupt, ApprovalDecision.APPROVE)

    result = _resume(construct, interrupt, ApprovalDecision.DENY)

    assert result.outcome == "deny"
    assert delivery.sent == ["Escape"]


def test_trust_approve_is_not_offered_without_a_screen_reader():
    construct, delivery, interrupt, _ = _card(_ON_TRUST, reader=False)

    assert interrupt.reason == "claude-code:trust_prompt"
    assert interrupt.options == ["deny"]
    with pytest.raises(ValueError, match="not supported"):
        _resume(construct, interrupt, ApprovalDecision.APPROVE)
    assert delivery.keys == []


def test_trust_cursor_seen_once_and_then_on_another_row_sends_no_enter():
    construct, delivery, interrupt, _ = _card(_ON_TRUST)
    reads = _scripted(construct, [_ON_TRUST, _TRUST])

    with pytest.raises(ValueError, match="Cannot approve this trust prompt"):
        _resume(construct, interrupt, ApprovalDecision.APPROVE)

    assert delivery.keys == []
    assert len(reads) <= handoff_approval._TRUST_CURSOR_POLLS
    assert not construct.get_interrupt(interrupt.id).resolved


def test_trust_approve_needs_two_reads_one_interval_apart_on_the_trust_row(monkeypatch):
    construct, delivery, interrupt, _ = _card(_ON_TRUST)
    events = _trace(monkeypatch, construct, delivery)

    result = _resume(construct, interrupt, ApprovalDecision.APPROVE)

    assert result.outcome == "approve"
    assert events == ["read", "sleep", "read", "Enter"], events


def test_trust_approve_takes_the_terminal_delivery_lock_before_it_reads():
    """A second answer on the same terminal reads the screen only after the first one's Enter."""
    construct, delivery, first, terminal = _card(_ON_TRUST)
    second = construct.on_provider_waiting(TID, "claude_code", _ON_TRUST, "s")
    delivery.delay = 0.02
    reads_at_cards = terminal.reads  # raising a card reads the screen once to see it can
    reads_at_send: List[int] = []
    delivery.before_key = lambda key: reads_at_send.append(terminal.reads - reads_at_cards)

    async def both():
        return await asyncio.gather(
            construct.resume(first.id, ApprovalDecision.APPROVE),
            construct.resume(second.id, ApprovalDecision.APPROVE),
            return_exceptions=True,
        )

    results = asyncio.run(both())

    assert all(not isinstance(r, Exception) for r in results), results
    assert delivery.sent == ["Enter", "Enter"]
    assert reads_at_send == [2, 4], "each Enter is preceded by its own two reads, in turn"


# The route -------------------------------------------------------------------------------


def test_rest_approve_on_a_dialog_without_the_option_is_422_and_sends_nothing(monkeypatch):
    monkeypatch.setenv("CAO_AGUI_ENABLED", "true")
    monkeypatch.delenv("AUTH0_DOMAIN", raising=False)
    monkeypatch.delenv("CAO_AUTH_JWKS_URI", raising=False)
    construct, delivery, interrupt, _ = _card(_other_wording(_screen()))
    app.state.approval_bridge = ApprovalBridge(construct=construct)
    try:
        client = TestClient(app, base_url="http://localhost")
        resp = client.post(
            f"/agui/v1/interrupts/{interrupt.id}/resume", json={"decision": "approve"}
        )
    finally:
        del app.state.approval_bridge

    assert resp.status_code == 422
    assert "not supported" in resp.json()["detail"]
    assert delivery.keys == []


def _late_card(case: str):
    """A card raised while the safe row was on screen, answered after the dialog went away
    (``dialog_gone``) or after the screen could not be read (``no_screen``)."""
    construct, delivery, interrupt, terminal = _card(_screen(cursor=1), live=_GONE)
    if case == "no_screen":
        terminal.screen = None
    assert interrupt.options == ["approve", "deny"]
    return construct, delivery, interrupt


_LATE = ["dialog_gone", "no_screen"]


@pytest.mark.parametrize("case", _LATE)
def test_rest_late_approve_after_the_dialog_changed_is_422_and_sends_nothing(monkeypatch, case):
    """The card offered approve while the safe row was on screen. By the answer the dialog is
    gone: ``resume`` raises ``ValueError`` and the route maps it to 422
    (``api/main.py``, ``agui_resume_interrupt``: ``except ValueError`` -> ``HTTPException(422)``).
    """
    monkeypatch.setenv("CAO_AGUI_ENABLED", "true")
    monkeypatch.delenv("AUTH0_DOMAIN", raising=False)
    monkeypatch.delenv("CAO_AUTH_JWKS_URI", raising=False)
    construct, delivery, interrupt = _late_card(case)
    app.state.approval_bridge = ApprovalBridge(construct=construct)
    try:
        client = TestClient(app, base_url="http://localhost")
        resp = client.post(
            f"/agui/v1/interrupts/{interrupt.id}/resume", json={"decision": "approve"}
        )
    finally:
        del app.state.approval_bridge

    assert resp.status_code == 422
    assert "Cannot approve this plan" in resp.json()["detail"]
    assert delivery.keys == []
    assert not construct.get_interrupt(interrupt.id).resolved


@pytest.mark.parametrize("case", _LATE)
def test_run_plane_late_approve_after_the_dialog_changed_is_run_error_and_sends_nothing(case):
    """Same refusal on the run plane: ``run_plane_stream`` catches ``(KeyError, ValueError)``
    from ``resume`` and ends the run with ``RUN_ERROR``."""
    from cli_agent_orchestrator.services.agui.run_plane import run_plane_stream

    construct, delivery, interrupt = _late_card(case)
    run_input = _run_input(
        resume=[{"interruptId": interrupt.id, "status": "resolved", "payload": {"approved": True}}]
    )

    frames = asyncio.run(
        _collect(run_plane_stream(input_data=run_input, approval_construct=construct))
    )

    assert frames[-1]["type"] == "RUN_ERROR", [f["type"] for f in frames]
    assert "Cannot approve this plan" in frames[-1]["message"]
    assert delivery.keys == []
    assert not construct.get_interrupt(interrupt.id).resolved


def test_the_question_with_no_numbered_rows_is_not_a_plan_dialog():
    assert (
        find_plan_dialog("   Would you like to proceed?\n\n   ctrl+g to edit · esc to cancel")
        is None
    )


def test_the_server_gives_the_construct_the_status_monitors_screen(monkeypatch):
    """Plan approve needs the screen as it is when the operator answers, so the construct the
    server builds has to be given the status monitor's reader."""
    import cli_agent_orchestrator.api.main as main

    monkeypatch.setenv("CAO_AGUI_ENABLED", "1")
    monkeypatch.delenv("CAO_MCP_APPS_ENABLED", raising=False)
    monkeypatch.setattr(main, "is_auth_enabled", lambda: False)
    monkeypatch.setattr("cli_agent_orchestrator.security.auth.is_auth_enabled", lambda: False)

    with TestClient(main.app, base_url="http://localhost") as client:
        assert client.get("/health").status_code == 200
        construct = main.app.state.approval_bridge.construct
        assert construct._get_screen_fn == main.status_monitor.get_screen_text
