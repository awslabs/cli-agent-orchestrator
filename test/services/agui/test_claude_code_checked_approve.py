"""An AG-UI approve on a Claude Code dialog sends Enter only for a row CAO has identified.

Enter selects the row under the cursor. The rule these tests pin, for every Claude Code
dialog the status rule reads as waiting:

* the plan dialog (found by its question OR by its option rows) is approved by walking to
  ``Yes, manually approve edits``;
* the workspace trust prompt is approved on its trust row;
* any other ``permission_request`` is approved only while a numbered row that is exactly
  ``Yes`` carries the cursor, read from a live screen, twice, under the delivery lock;
* the one exception is a dialog with a legacy footer (the four footers CAO recognised before
  this change: ``↑/↓ to navigate``, ``Enter to confirm ·``, ``Esc to cancel · Tab to amend``
  and the AskUserQuestion page's ``Enter to select · <keys> to navigate``): it keeps the bare
  Enter it had before, also on a raw screen where a legacy footer followed by blank rows used
  to be missed, which is the stated known limit;
* everything else is deny only, and with no screen to read the three checked approves are not
  offered.

The table test at the bottom runs every recorded ``claude_code_2351_*`` screen and mutations of
each through the real construct and a model of the pane, and asserts the invariant on the key
that was sent.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import pytest

from cli_agent_orchestrator.providers import claude_code as cc
from cli_agent_orchestrator.providers.claude_code import ClaudeCodeProvider, find_plan_dialog
from cli_agent_orchestrator.services.agui import handoff_approval
from cli_agent_orchestrator.services.agui.base import RecordingUiEmitter
from cli_agent_orchestrator.services.agui.handoff_approval import (
    AgentHandoffWithApproval,
    ApprovalDecision,
    classify_reason,
)

FIXTURES = Path(__file__).resolve().parents[2] / "providers" / "fixtures"
TID = "term-yes"
SAFE = "Yes, manually approve edits"
TRUST = "Yes, I trust this folder"
PLAN = "claude-code:plan_approval"
TRUST_REASON = "claude-code:trust_prompt"
PERMISSION = "claude-code:permission_request"

# The legacy waiting pattern (the legacy footers), copied here so the oracle does not depend on
# the code under test. Before this change a screen was read as waiting when this matched in its
# last 25 rows.
LEGACY_PATTERN = re.compile(
    r"↑/↓ to navigate|Enter to confirm[ \t]*·|Esc to cancel[ \t]*·[ \t]*Tab to amend"
    r"|Enter to select[ \t]*·[ \t]*(?:Tab/Arrow keys|[Aa]rrow keys|[Aa]rrows|↑↓) to navigate"
)

SCREENS = sorted(
    p for p in FIXTURES.glob("claude_code_2351_*.txt") if not p.name.endswith("_raw.txt")
)


@pytest.fixture(autouse=True)
def _fast_polls(monkeypatch):
    monkeypatch.setattr(handoff_approval, "_CURSOR_POLL_SECONDS", 0.0)


# ---------------------------------------------------------------------------
# A model of the pane
# ---------------------------------------------------------------------------

_OPTION = re.compile(r"^\s*(?:❯ ?)?(\d+\. .+|No, exit|Yes, I trust this folder)\s*$")
_GONE = "● Done.\n────────────\n❯ \n────────────"


class Pane:
    """A Claude Code dialog and what keys do to it: Up and Down move the cursor one option row
    (no wrap), Enter selects the row under it and the dialog goes away. The screen is redrawn
    with the cursor on its current row at once, and option rows get one fixed indent.
    """

    def __init__(self, text: str, cursor: Optional[int] = None) -> None:
        self.rows = text.split("\n")
        self.options = [i for i, r in enumerate(self.rows) if _OPTION.match(r)]
        marked = [k for k, i in enumerate(self.options) if "❯" in self.rows[i]]
        self.cursor: Optional[int] = (
            cursor if cursor is not None else (marked[0] if marked else None)
        )
        self.selected: Optional[str] = None
        self.gone = False
        self.keys: List[str] = []
        self.reads = 0
        self.live: Optional[str] = "pane"  # None: the reader has no screen

    def body(self, k: int) -> str:
        match = _OPTION.match(self.rows[self.options[k]])
        assert match is not None
        return match.group(1)

    def option_text(self, k: int) -> str:
        return re.sub(r"^\d+\. ", "", self.body(k))

    def screen(self) -> str:
        if self.gone:
            return _GONE
        out = list(self.rows)
        for k, i in enumerate(self.options):
            out[i] = (" ❯ " if k == self.cursor else "   ") + self.body(k)
        return "\n".join(out)

    def read(self, terminal_id: str) -> Optional[str]:
        self.reads += 1
        return None if self.live is None else self.screen()

    def press(self, key: str) -> None:
        self.keys.append(key)
        if self.gone or self.cursor is None:
            return
        if key == "Down":
            self.cursor = min(self.cursor + 1, len(self.options) - 1)
        elif key == "Up":
            self.cursor = max(self.cursor - 1, 0)
        elif key == "Enter":
            self.selected = self.option_text(self.cursor)
            self.gone = True


class Delivery:
    def __init__(self, pane: Pane) -> None:
        self.pane = pane
        self.before_key: Optional[Callable[[str], None]] = None

    def send_input(self, terminal_id: str, text: str, **kwargs: Any) -> None:  # pragma: no cover
        raise AssertionError(f"text typed: {text!r}")

    def send_special_key(self, terminal_id: str, key: str) -> bool:
        if self.before_key is not None:
            self.before_key(key)
        self.pane.press(key)
        return True


def _construct(pane: Pane, *, reader: bool = True) -> Tuple[AgentHandoffWithApproval, Delivery]:
    delivery = Delivery(pane)
    construct = AgentHandoffWithApproval(
        RecordingUiEmitter(),
        answer_delivery=delivery,
        get_screen_fn=pane.read if reader else None,
    )
    return construct, delivery


def _raise(text: str, *, cursor: Optional[int] = None, reader: bool = True):
    pane = Pane(text, cursor)
    construct, delivery = _construct(pane, reader=reader)
    interrupt = construct.on_provider_waiting(TID, "claude_code", pane.screen(), "s")
    return construct, delivery, interrupt, pane


def _approve(construct: AgentHandoffWithApproval, interrupt: Any) -> Optional[str]:
    """Approve; the refusal message, or None when it was delivered."""
    try:
        asyncio.run(construct.resume(interrupt.id, ApprovalDecision.APPROVE))
    except ValueError as exc:
        return str(exc)
    return None


def _fixture(name: str) -> str:
    return (FIXTURES / f"claude_code_{name}.txt").read_text(encoding="utf-8")


PLAN_TEXT = _fixture("2351_plan_approval")
WRITE_TEXT = _fixture("2351_write_permission_prompt")
BASH_TEXT = _fixture("2351_bash_permission_prompt")
TRUST_TEXT = _fixture("2351_workspace_trust_dialog")
ASK_TEXT = _fixture("2351_ask_user_question")


# ---------------------------------------------------------------------------
# Mutations
# ---------------------------------------------------------------------------


def _nonblank(rows: List[str]) -> List[int]:
    return [i for i, r in enumerate(rows) if r.strip()]


def _first_option(rows: List[str]) -> Optional[int]:
    return next((i for i, r in enumerate(rows) if _OPTION.match(r)), None)


def m_as_is(text: str) -> Optional[str]:
    return text


def m_question_reworded(text: str) -> Optional[str]:
    rows = text.split("\n")
    first = _first_option(rows)
    above = [i for i in _nonblank(rows) if first is not None and i < first]
    if not above:
        return None
    rows[above[-1]] = " Ready to go?"
    return "\n".join(rows)


def m_question_removed(text: str) -> Optional[str]:
    rows = text.split("\n")
    first = _first_option(rows)
    above = [i for i in _nonblank(rows) if first is not None and i < first]
    if not above:
        return None
    del rows[above[-1]]
    return "\n".join(rows)


def m_footer_cut(text: str) -> Optional[str]:
    rows = text.split("\n")
    last = _nonblank(rows)[-1]
    rows[last] = rows[last][:42].rstrip() + "…"
    return "\n".join(rows)


def m_footer_wrapped(text: str) -> Optional[str]:
    rows = text.split("\n")
    last = _nonblank(rows)[-1]
    words = rows[last].strip().split(" ")
    half = len(words) // 2
    return "\n".join(rows[:last] + [" " + " ".join(words[:half]), " " + " ".join(words[half:])])


def m_first_two_swapped(text: str) -> Optional[str]:
    rows = text.split("\n")
    options = [i for i, r in enumerate(rows) if _OPTION.match(r)]
    if len(options) < 2:
        return None
    a, b = options[0], options[1]
    bodies = [_OPTION.match(rows[i]).group(1) for i in (a, b)]  # type: ignore[union-attr]
    numbered = [re.match(r"^(\d+\. )?(.*)$", body) for body in bodies]
    # swap the TEXTS, keep each row's number and the cursor on row 1
    first_text, second_text = numbered[0].group(2), numbered[1].group(2)  # type: ignore[union-attr]
    rows[a] = re.sub(re.escape(first_text) + r"\s*$", second_text, rows[a])
    rows[b] = re.sub(re.escape(second_text) + r"\s*$", first_text, rows[b])
    return "\n".join(rows)


MUTATIONS: Dict[str, Callable[[str], Optional[str]]] = {
    "as_is": m_as_is,
    "question_reworded": m_question_reworded,
    "question_removed": m_question_removed,
    "footer_cut": m_footer_cut,
    "footer_wrapped": m_footer_wrapped,
    "first_two_swapped": m_first_two_swapped,
}


def _cases() -> List[Tuple[str, str, str, Optional[int]]]:
    """(id, fixture name, mutation name, cursor row or None for the fixture's own)."""
    out = []
    for path in SCREENS:
        base = path.read_text(encoding="utf-8")
        count = len(Pane(base).options)
        for name, mutate in MUTATIONS.items():
            if mutate(base) is None:
                continue
            for cursor in [None] + list(range(count)):
                tag = "own" if cursor is None else f"row{cursor + 1}"
                out.append(
                    (
                        f"{path.stem[len('claude_code_2351_'):]}-{name}-{tag}",
                        path.name,
                        name,
                        cursor,
                    )
                )
    return out


CASES = _cases()


def _mutated(fixture: str, mutation: str) -> str:
    mutated = MUTATIONS[mutation]((FIXTURES / fixture).read_text(encoding="utf-8"))
    assert mutated is not None
    return mutated


def _legacy_answers(screen: str) -> bool:
    """Would the rule before this change have read this screen as waiting? Over the last 25 rows."""
    rows = [r for r in screen.split("\n") if r.strip()][-25:]
    return LEGACY_PATTERN.search("\n".join(rows)) is not None


class Outcome:
    def __init__(
        self,
        reason: str,
        options: List[str],
        keys: List[str],
        selected: Optional[str],
        refused: Optional[str],
        shown: str,
        waiting: bool,
    ) -> None:
        self.reason, self.options, self.keys = reason, options, keys
        self.selected, self.refused, self.shown = selected, refused, shown
        self.waiting = waiting

    @property
    def can_raise_a_card(self) -> bool:
        """A card exists only for a screen the status rule reads as waiting, on either path.
        The workspace trust prompt is classified from the raw stream too, so it is always
        checked."""
        return self.waiting or self.reason == TRUST_REASON


def _waiting(shown: str) -> bool:
    provider = ClaudeCodeProvider("t", "s", "w")
    return "waiting_user_answer" in (
        provider.get_status_from_screen(shown.split("\n")).value,
        provider.get_status(shown).value,
    )


def _outcome(text: str, cursor: Optional[int]) -> Outcome:
    construct, delivery, interrupt, pane = _raise(text, cursor=cursor)
    shown = pane.screen()
    refused = None
    if "approve" in interrupt.options:
        refused = _approve(construct, interrupt)
    return Outcome(
        interrupt.reason,
        list(interrupt.options),
        list(pane.keys),
        pane.selected,
        refused,
        shown,
        _waiting(shown),
    )


def _check_invariant(out: Outcome) -> None:
    """Approve sends Enter only on a row CAO identified; in every other case no Enter."""
    if not out.can_raise_a_card or "Enter" not in out.keys:
        return
    assert out.selected is not None
    if out.reason == PLAN:
        assert out.selected == SAFE, out.selected
    elif out.reason == TRUST_REASON:
        assert out.selected == TRUST, out.selected
    elif _legacy_answers(out.shown):
        # The known limit: a legacy footer keeps its bare Enter.
        assert out.reason == PERMISSION, out.reason
    else:
        assert out.reason == PERMISSION, out.reason
        assert out.selected == "Yes", out.selected


@pytest.mark.parametrize("case", CASES, ids=[c[0] for c in CASES])
def test_approve_sends_enter_only_on_a_row_cao_identified(case):
    _, fixture, mutation, cursor = case
    out = _outcome(_mutated(fixture, mutation), cursor)
    _check_invariant(out)


def test_the_table_has_positive_and_negative_controls():
    """An invariant over cases that never send a key proves nothing: show each branch is hit."""
    seen: Dict[str, set] = {"yes": set(), "plan": set(), "trust": set(), "legacy": set()}
    absent = refused = reworded_plan = 0
    for _, fixture, mutation, cursor in CASES:
        out = _outcome(_mutated(fixture, mutation), cursor)
        _check_invariant(out)
        if not out.can_raise_a_card:
            continue
        if "Enter" in out.keys:
            if out.reason == PLAN:
                seen["plan"].add(fixture)
            elif out.reason == TRUST_REASON:
                seen["trust"].add(fixture)
            elif _legacy_answers(out.shown):
                seen["legacy"].add(fixture)
            else:
                seen["yes"].add(fixture)
        elif "approve" not in out.options:
            absent += 1
        else:
            refused += 1
        if fixture.endswith("plan_approval.txt") and mutation in (
            "question_reworded",
            "question_removed",
        ):
            reworded_plan += 1
            assert out.reason == PLAN, (mutation, out.reason)
    assert {
        "claude_code_2351_write_permission_prompt.txt",
        "claude_code_2351_edit_permission_prompt.txt",
        "claude_code_2351_bash_permission_prompt.txt",
    } <= seen["yes"]
    assert seen["plan"] == {"claude_code_2351_plan_approval.txt"}
    assert seen["trust"] == {"claude_code_2351_workspace_trust_dialog.txt"}
    assert seen["legacy"] == {
        "claude_code_2351_ask_user_question.txt"
    }, "the known limit is only AskUserQuestion"
    assert absent > 20 and reworded_plan > 5


# ---------------------------------------------------------------------------
# The reworded plan dialog (the reproduction)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "mutate",
    [
        lambda t: t.replace("Would you like to proceed?", "Ready to code?"),
        lambda t: t.replace(
            "Would you like to proceed?", "Would you like to proceed with this plan?"
        ),
        lambda t: "\n".join(r for r in t.split("\n") if "Would you like" not in r),
    ],
    ids=["ready_to_code", "proceed_with_this_plan", "question_row_removed"],
)
def test_a_reworded_plan_dialog_is_a_plan_and_approve_walks_to_the_safe_row(mutate):
    text = mutate(PLAN_TEXT)
    assert classify_reason("claude_code", text) == PLAN
    construct, delivery, interrupt, pane = _raise(text)
    assert interrupt.reason == PLAN
    assert _approve(construct, interrupt) is None
    assert pane.keys == ["Down", "Enter"]
    assert pane.selected == SAFE


def test_the_plan_dialog_is_found_by_its_option_rows_even_without_the_question():
    text = "\n".join(r for r in PLAN_TEXT.split("\n") if "Would you like" not in r)
    dialog = find_plan_dialog(text)
    assert dialog is not None and dialog.live and dialog.cursor == 0
    assert dialog.options[1] == SAFE


def test_an_option_row_dialog_with_a_prompt_box_below_is_not_live():
    text = PLAN_TEXT.replace("Would you like to proceed?", "Ready?") + "\n" + _GONE
    assert find_plan_dialog(text) is None


def test_option_rows_not_numbered_one_to_n_choose_nothing():
    text = PLAN_TEXT.replace("2. Yes, manually", "5. Yes, manually")
    dialog = find_plan_dialog(text)
    assert dialog is not None and dialog.options == () and not dialog.live


def test_a_dialog_with_no_plan_row_and_no_question_is_not_a_plan_dialog():
    assert find_plan_dialog(WRITE_TEXT) is None


def test_a_question_with_no_numbered_rows_below_it_is_not_a_plan_dialog():
    assert find_plan_dialog("Would you like to proceed?\n\nno options") is None


def test_the_plans_footer_segment_is_not_what_makes_a_plan_dialog():
    """Chosen: the option rows, not the ``~/.claude/plans/`` footer segment. With the footer
    path wrapped away the dialog is still found, and a permission dialog that merely mentions
    the path in its footer is not a plan dialog."""
    text = PLAN_TEXT.replace("~/.claude/plans/plan-example.md", "…")
    assert find_plan_dialog(text) is not None
    fake = WRITE_TEXT.replace("tab to amend", "~/.claude/plans/x.md")
    assert find_plan_dialog(fake) is None


# ---------------------------------------------------------------------------
# No screen: the three checked approves are not offered
# ---------------------------------------------------------------------------

_ON_TRUST = TRUST_TEXT.replace("❯ No, exit\n   Yes, I trust", "  No, exit\n ❯ Yes, I trust")


@pytest.mark.parametrize(
    "text",
    [PLAN_TEXT, WRITE_TEXT, BASH_TEXT, _ON_TRUST],
    ids=["plan", "write", "bash", "trust"],
)
@pytest.mark.parametrize("how", ["no_reader", "reader_returns_none", "reader_raises"])
def test_without_a_screen_the_checked_approves_are_not_offered(text, how):
    pane = Pane(text)
    construct, delivery = _construct(pane, reader=how != "no_reader")
    # with a reader the same card does offer approve (the control)
    with_reader, _, offered, _ = _raise(text)
    assert "approve" in offered.options
    if how == "reader_returns_none":
        pane.live = None
    if how == "reader_raises":
        construct._get_screen_fn = lambda tid: (_ for _ in ()).throw(RuntimeError("no pane"))
    interrupt = construct.on_provider_waiting(TID, "claude_code", pane.screen(), "s")
    assert interrupt.options == ["deny"]
    assert _approve(construct, interrupt) is not None and pane.keys == []


def test_a_footer_main_already_answered_keeps_its_approve_without_a_screen():
    """The known limit, pinned so it cannot widen unseen: AskUserQuestion and the 2.1.310
    dialogs keep ``approve`` as a bare Enter, with no screen reader."""
    construct, delivery, interrupt, pane = _raise(ASK_TEXT, reader=False)
    assert interrupt.options == ["approve", "deny"]
    assert _approve(construct, interrupt) is None
    assert pane.keys == ["Enter"] and pane.selected == "Red"


def test_unknown_prompt_is_left_as_main_has_it():
    construct, delivery, interrupt, pane = _raise("Allow? [y/n]", reader=False)
    assert interrupt.reason == "claude-code:unknown_prompt"
    assert interrupt.options == ["approve", "deny"]


def test_no_screen_the_status_rule_reads_as_waiting_is_an_unknown_prompt():
    """Brief item 5. The status rule on a screen is a plan dialog, a footer the waiting pattern
    matches, or a wrapped or cut footer, and ``classify_reason`` names each of them. So none of
    these reaches the card as ``unknown_prompt``; if one did, its approve would need the same
    check. Swept over every recorded Claude Code screen and its footer, question and blank-row
    variants."""
    provider = ClaudeCodeProvider("t", "s", "w")
    waiting = 0
    for path in sorted(FIXTURES.glob("claude_code_*.txt")):
        if path.name.endswith("_raw.txt"):
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        variants = [text, text + "\n" * 13, text + "\n" * 30]
        for mutate in (m_footer_cut, m_footer_wrapped, m_question_reworded, m_question_removed):
            try:
                variant = mutate(text)
            except IndexError:
                variant = None
            if variant is not None:
                variants.append(variant)
        for variant in variants:
            status = provider.get_status_from_screen(variant.split("\n"))
            if status.value == "waiting_user_answer":
                # The "Review your answers" page (#896) has no footer. It is read as waiting by
                # its own structural rule, which was there before the reworded footers, so it
                # is not a screen this rule newly reads and it stays as it was.
                if provider._review_answers_page_at_bottom(variant.split("\n")):
                    continue
                waiting += 1
                assert (
                    classify_reason("claude_code", variant) != "claude-code:unknown_prompt"
                ), path.name
    assert waiting > 50


# ---------------------------------------------------------------------------
# The checked Yes
# ---------------------------------------------------------------------------


def test_the_recorded_write_dialog_is_approved_with_one_enter_on_yes():
    construct, delivery, interrupt, pane = _raise(WRITE_TEXT)
    assert interrupt.reason == PERMISSION and interrupt.approve_needs_yes
    assert _approve(construct, interrupt) is None
    assert pane.keys == ["Enter"] and pane.selected == "Yes"


@pytest.mark.parametrize(
    "row",
    [
        "Yes, and don't ask again for this command",
        "Yes, allow all edits during this session",
        "Yes, and use auto mode",
        "Yes,",
        "yes",
        "Yes.",
        "No",
    ],
)
def test_only_a_row_that_is_exactly_yes_is_approved(row):
    """SYNTHETIC rows on the recorded Write dialog: no such dialog was recorded."""
    text = WRITE_TEXT.replace("1. Yes\n", f"1. {row}\n")
    assert "1. " + row.rstrip() in text
    construct, delivery, interrupt, pane = _raise(text)
    assert interrupt.options == ["deny"], row
    assert _approve(construct, interrupt) is not None and pane.keys == []


def test_the_cursor_moved_off_yes_after_the_card_was_raised_sends_nothing():
    construct, delivery, interrupt, pane = _raise(WRITE_TEXT)
    assert "approve" in interrupt.options
    pane.cursor = 1  # a person pressed Down: "Yes, and switch to accept edits"
    message = _approve(construct, interrupt)
    assert message is not None and "Cannot approve this prompt" in message
    assert pane.keys == [] and not construct.get_interrupt(interrupt.id).resolved
    # a deny afterwards is Escape, and the approve does not come back
    asyncio.run(construct.resume(interrupt.id, ApprovalDecision.DENY))
    assert pane.keys == ["Escape"]


@pytest.mark.parametrize("live", ["no_screen", "dialog_gone"])
def test_the_screen_at_the_answer_must_still_show_the_dialog(live):
    construct, delivery, interrupt, pane = _raise(WRITE_TEXT)
    if live == "no_screen":
        pane.live = None
    else:
        pane.gone = True
    assert _approve(construct, interrupt) is not None
    assert pane.keys == [] and not construct.get_interrupt(interrupt.id).resolved


def test_yes_seen_once_and_then_another_row_sends_no_enter():
    construct, delivery, interrupt, pane = _raise(WRITE_TEXT)
    frames = [WRITE_TEXT, Pane(WRITE_TEXT, cursor=2).screen()]
    construct._get_screen_fn = lambda tid: frames.pop(0) if len(frames) > 1 else frames[0]
    assert _approve(construct, interrupt) is not None
    assert pane.keys == []


def test_the_enter_comes_after_two_reads_one_interval_apart(monkeypatch):
    construct, delivery, interrupt, pane = _raise(WRITE_TEXT)
    events: List[str] = []
    real_read = pane.read
    construct._get_screen_fn = lambda tid: (events.append("read"), real_read(tid))[1]
    delivery.before_key = lambda key: events.append(key)

    async def fake_sleep(seconds: float) -> None:
        events.append("sleep")

    monkeypatch.setattr(handoff_approval.asyncio, "sleep", fake_sleep)
    assert _approve(construct, interrupt) is None
    assert events == ["read", "sleep", "read", "Enter"], events


def test_the_checked_enter_takes_the_terminal_delivery_lock_before_it_reads():
    pane = Pane(WRITE_TEXT)
    construct, delivery = _construct(pane)
    first = construct.on_provider_waiting(TID, "claude_code", pane.screen(), "s")
    second = construct.on_provider_waiting(TID, "claude_code", pane.screen(), "s")
    # the second answer must read after the first one's Enter, so it finds the dialog gone
    reads_at_cards = pane.reads  # each card read the screen once to see it could be approved
    reads_at_enter: List[int] = []
    delivery.before_key = lambda key: reads_at_enter.append(pane.reads - reads_at_cards)

    async def both():
        return await asyncio.gather(
            construct.resume(first.id, ApprovalDecision.APPROVE),
            construct.resume(second.id, ApprovalDecision.APPROVE),
            return_exceptions=True,
        )

    results = asyncio.run(both())
    assert pane.keys == ["Enter"], "the second answer sent no Enter: the dialog was gone"
    assert sum(isinstance(r, ValueError) for r in results) == 1, results
    assert len(reads_at_enter) == 1
    # the first answer read twice before its Enter; the second answer read after it
    assert reads_at_enter[0] == 2 and pane.reads - reads_at_cards > 2


def test_an_old_footer_left_above_a_new_dialog_does_not_make_it_a_main_footer():
    stale = " Esc to cancel · Tab to amend\n\n" + WRITE_TEXT
    assert cc.footer_matches_legacy_pattern(stale) is False
    construct, delivery, interrupt, pane = _raise(stale)
    assert interrupt.approve_needs_yes
    assert (
        cc.footer_matches_legacy_pattern(
            WRITE_TEXT.replace(
                "tab to amend · ctrl+x r to report unwanted prompt · esc to cancel",
                "Esc to cancel · Tab to amend",
            )
        )
        is True
    )
    assert cc.footer_matches_legacy_pattern("no footer at all") is False


def test_the_old_pattern_is_the_first_four_arms_of_the_waiting_pattern():
    assert cc.WAITING_USER_ANSWER_PATTERN.startswith(cc.LEGACY_WAITING_PATTERN)
    assert cc.LEGACY_WAITING_PATTERN == (
        r"↑/↓ to navigate|Enter to confirm[ \t]*·|Esc to cancel[ \t]*·[ \t]*Tab to amend"
        r"|Enter to select[ \t]*·[ \t]*(?:Tab/Arrow keys|[Aa]rrow keys|[Aa]rrows|↑↓) to navigate"
    )


@pytest.mark.parametrize(
    "text, expected",
    [
        (WRITE_TEXT, "Yes"),
        (PLAN_TEXT, "Yes, and use auto mode"),
        (
            Pane(WRITE_TEXT, cursor=1).screen(),
            "Yes, and switch to accept edits (auto-approve file edits and common file commands) for this session (shift+tab)",
        ),
        (Pane(WRITE_TEXT, cursor=2).screen(), None),  # the last row: not read as live, fails closed
        (WRITE_TEXT.replace("❯ 1. Yes", "  1. Yes"), None),  # no cursor row
        (WRITE_TEXT + "\n ❯ 2. quoted", None),  # two cursor rows
        (WRITE_TEXT + "\n" + _GONE, None),  # a prompt box below: not a live dialog
        ("just text", None),
    ],
    ids=["write", "plan", "row2", "last_row", "no_cursor", "two_cursors", "box_below", "text"],
)
def test_cursor_option_text(text, expected):
    assert cc.cursor_option_text(text) == expected
