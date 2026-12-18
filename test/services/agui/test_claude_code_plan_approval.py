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
from pathlib import Path
from typing import Any, List, Optional, Tuple
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from cli_agent_orchestrator.api.main import app
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers.claude_code import ClaudeCodeProvider, find_plan_dialog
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


class _Delivery:
    def __init__(self) -> None:
        self.keys: List[Tuple[str, str]] = []
        self.fail_on: Optional[str] = None

    def send_input(self, terminal_id: str, text: str, **kwargs: Any) -> None:
        self.keys.append(("input", text))

    def send_special_key(self, terminal_id: str, key: str) -> bool:
        if key == self.fail_on:
            self.fail_on = None
            raise RuntimeError("tmux send-keys failed")
        self.keys.append(("key", key))
        return True

    @property
    def sent(self) -> List[str]:
        return [v for kind, v in self.keys if kind == "key"]


class _Terminal:
    """The screen the construct reads when it answers. ``screen`` can change after the card."""

    def __init__(self, screen: str) -> None:
        self.screen: Optional[str] = screen

    def read(self, terminal_id: str) -> Optional[str]:
        return self.screen


def _card(
    screen: str, *, reader: bool = True, live: Optional[str] = None
) -> Tuple[AgentHandoffWithApproval, _Delivery, Any, _Terminal]:
    """Raise a card for ``screen`` through the real bridge. ``live`` is what the screen shows
    when the operator answers, ``screen`` when it is omitted."""
    delivery = _Delivery()
    terminal = _Terminal(screen)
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


def test_workspace_trust_and_ask_user_question_are_not_plan_approval():
    for name in ("workspace_trust_dialog", "ask_user_question"):
        rows = (FIXTURES / f"claude_code_2351_{name}.txt").read_text(encoding="utf-8")
        assert classify_reason("claude_code", rows) != "claude-code:plan_approval", name


def test_a_permission_dialog_that_quotes_the_plan_question_stays_a_permission_request():
    rows = (FIXTURES / "claude_code_2351_bash_permission_prompt.txt").read_text(encoding="utf-8")
    quoted = rows.replace(" echo made-by-bash > b.txt", " Would you like to proceed?")
    assert "Would you like to proceed?" in quoted
    assert classify_reason("claude_code", quoted) == "claude-code:permission_request"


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
    assert _selected_by(delivery.sent, terminal.screen or "") == SAFE


def test_approve_reads_the_cursor_when_the_operator_answers_not_when_the_card_was_raised():
    """The card was raised with the cursor on row 1. By the time of the answer it is on row 2;
    a walk planned from the card's screen would be Down, Enter, which selects row 3."""
    construct, delivery, interrupt, terminal = _card(_screen(cursor=1))
    terminal.screen = _screen(cursor=2)

    _resume(construct, interrupt, ApprovalDecision.APPROVE)

    assert delivery.sent == ["Enter"]
    assert _selected_by(delivery.sent, terminal.screen) == SAFE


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
    """Reordered rows: the safe option is row 3 and the cursor is on row 2."""
    base = _screen(cursor=1)
    reordered = (
        base.replace(f"1. {AUTO}", "1. TMP")
        .replace(f"2. {SAFE}", f"2. {AUTO}")
        .replace("3. Tell Claude what to change", f"3. {SAFE}")
        .replace("1. TMP", "1. Tell Claude what to change")
    )
    reordered = reordered.replace("❯ 1.", "  1.").replace("   2.", " ❯ 2.", 1)
    assert _selected_by(["Enter"], reordered) == AUTO
    construct, delivery, interrupt, _ = _card(reordered)

    _resume(construct, interrupt, ApprovalDecision.APPROVE)

    assert delivery.sent == ["Down", "Enter"]
    assert _selected_by(delivery.sent, reordered) == SAFE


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


@pytest.mark.parametrize("name", ["bypass_legacy", "bypass_352", "upgrade", "upgrade_lower"])
def test_bypass_and_upgrade_cards_offer_no_approve_and_send_no_enter(name):
    """If one of these ever reads as waiting, the card has its own reason and only deny."""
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


def test_trust_card_offers_no_approve_while_the_cursor_is_on_no_exit():
    assert "❯ No, exit" in _TRUST
    construct, delivery, interrupt, _ = _card(_TRUST)

    assert interrupt.reason == "claude-code:trust_prompt"
    assert interrupt.options == ["deny"]
    with pytest.raises(ValueError, match="not supported"):
        _resume(construct, interrupt, ApprovalDecision.APPROVE)
    assert delivery.keys == []


def test_trust_card_keeps_approve_when_the_cursor_is_on_the_trust_row():
    on_trust = _TRUST.replace("❯ No, exit", "  No, exit").replace(
        "  Yes, I trust this folder", "❯ Yes, I trust this folder"
    )
    assert "❯ Yes, I trust this folder" in on_trust
    construct, delivery, interrupt, _ = _card(on_trust)

    assert interrupt.options == ["approve", "deny"]
    _resume(construct, interrupt, ApprovalDecision.APPROVE)
    assert delivery.sent == ["Enter"]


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
