"""The question of a Claude Code dialog, and the AskUserQuestion forms only the terminal can answer.

@tedswinyar on #2048: the Hermes card quoted the last line of a Claude Code menu, which is its
footer ("↑/↓ to navigate · enter to select · esc to cancel"), so two questions with the same
options looked the same. With option ``screen_prompts`` the prompt reply carries the text above
the options as ``question``.

The forms were recorded live on Claude Code 2.1.358 through the Hermes gateway with CAO
``mode=screen`` (``test/providers/fixtures/claude_code_2358_*.txt``). On the multi-select question
"1" + Enter (what the typed answer sends) ticked Cheese and submitted the form at once: Claude got
"Cheese" and the user could not pick several. On the first of two questions it recorded "Colour: 1"
literally, filled "Size: Small" on its own and moved to the review screen. So those forms get no
buttons, ``answer_in_terminal`` in the reply, and ``POST /answer`` refuses to type into them
(``answer_in_terminal``). Without the option (Kiro Crew) none of this exists.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import cao_shelf_support as sup
import pytest
from cao_shelf import prompts
from cao_shelf.errors import ANSWER_IN_TERMINAL_MESSAGE, ShelfError
from cao_shelf.options import HostOptions
from cao_shelf_support import HERMES_OPTIONS, ActionsRig, validate, validate_hermes

WAITING = "b94da5c6"  # the tester in payments-fix, waiting_user_answer on the busy day
FOOTER = "  \u2191/\u2193 to navigate \u00b7 enter to select \u00b7 esc to cancel"

MENU = (sup.FIXTURES / "screens" / "claude_code_menu.txt").read_text("utf-8")
RECORDED_2351 = (
    sup.ROOT.parents[2]
    / "test"
    / "providers"
    / "fixtures"
    / "claude_code_2351_ask_user_question.txt"
).read_text("utf-8")
MULTISELECT = (
    sup.ROOT.parents[2] / "test" / "providers" / "fixtures" / "claude_code_2358_ask_multiselect.txt"
).read_text("utf-8")
MULTISELECT_AFTER_1 = (
    sup.ROOT.parents[2]
    / "test"
    / "providers"
    / "fixtures"
    / "claude_code_2358_ask_multiselect_after_1.txt"
).read_text("utf-8")
TWO_QUESTIONS = (
    sup.ROOT.parents[2]
    / "test"
    / "providers"
    / "fixtures"
    / "claude_code_2358_ask_two_questions.txt"
).read_text("utf-8")
TWO_QUESTIONS_AFTER_1 = (
    sup.ROOT.parents[2]
    / "test"
    / "providers"
    / "fixtures"
    / "claude_code_2358_ask_two_questions_after_1.txt"
).read_text("utf-8")
TWO_QUESTIONS_2330 = (
    sup.ROOT.parents[2]
    / "test"
    / "providers"
    / "fixtures"
    / "claude_code_896_herdr_two_question_page1.txt"
).read_text("utf-8")


# Copilot 5097499056: the bottoms of 2.1.330 dialogs that have no footer as their last row
# the review page: no footer
REVIEW_2330 = (
    sup.ROOT.parents[2]
    / "test"
    / "providers"
    / "fixtures"
    / "claude_code_896_herdr_review_page.txt"
).read_text("utf-8")
REVIEW_NAMED = (
    sup.ROOT.parents[2]
    / "test"
    / "providers"
    / "fixtures"
    / "claude_code_896_herdr_review_page_named_session.txt"
).read_text("utf-8")
# answers so long the tab row is above the rows read, under a session-name rule
REVIEW_WRAPPED_NAMED = (
    sup.ROOT.parents[2]
    / "test"
    / "providers"
    / "fixtures"
    / "claude_code_896_herdr_review_page_wrapped_named_session.txt"
).read_text("utf-8")
# a two-question page with a preview, its footer above the session-name rule
PREVIEW_NAMED_1 = (
    sup.ROOT.parents[2]
    / "test"
    / "providers"
    / "fixtures"
    / "claude_code_896_herdr_named_session_two_question_preview_page1.txt"
).read_text("utf-8")
PREVIEW_NAMED_2 = (
    sup.ROOT.parents[2]
    / "test"
    / "providers"
    / "fixtures"
    / "claude_code_896_herdr_named_session_two_question_preview_page2.txt"
).read_text("utf-8")


def _read(screen: str, provider: str = "claude_code") -> Dict[str, Any]:
    return prompts.read_screen(prompts.clean_screen(screen), provider)


def _rows(*rows: str) -> Dict[str, Any]:
    return _read("\n".join(rows) + "\n")


# ------------------------------------------------------------------------- the question (T1)
def test_recorded_2351_menu_quotes_its_question_not_its_footer() -> None:
    got = _read(RECORDED_2351)
    assert got == {
        "suggested": [{"label": "1. Red", "send": "1"}, {"label": "2. Blue", "send": "2"}],
        "question": "Which colour do you prefer?",  # the "Ask · Colour" header is left out
        "answer_in_terminal": None,
    }


def test_menu_fixture_question_is_read_across_the_blank_line() -> None:
    assert _read(MENU)["question"] == "Pick a colour"


def test_two_questions_with_the_same_options_differ_by_their_question() -> None:
    other = RECORDED_2351.replace("Which colour do you prefer?", "Which colour should the logo be?")
    first, second = _read(RECORDED_2351), _read(other)
    assert first["suggested"] == second["suggested"]
    assert first["question"] != second["question"]
    assert second["question"] == "Which colour should the logo be?"


def test_a_wrapped_question_is_joined_and_the_header_left_out() -> None:
    got = _rows(
        "  Ask \u00b7 Deploy",
        "  Deploy the build to",
        "  production now?",
        "  \u276f 1. Yes",
        "    2. No",
        "",
        FOOTER,
    )
    assert got["question"] == "Deploy the build to production now?"
    assert [s["send"] for s in got["suggested"]] == ["1", "2"]


def test_the_question_is_the_nearest_lines_and_capped() -> None:
    rows = [f"  line {i} " + "q" * 150 for i in range(6)]
    got = _rows(*rows, "  \u276f 1. Yes", "    2. No", "", FOOTER)
    question = got["question"]
    assert question is not None and len(question) <= prompts.LINE_CHARS
    assert question.startswith("line 2 ")  # the 4 lines nearest the options, top first
    assert "line 1 " not in question


def test_a_menu_without_text_above_has_no_question() -> None:
    got = _rows("\u2500" * 40, "  \u276f 1. Yes", "    2. No", "", FOOTER)
    assert got["question"] is None and len(got["suggested"]) == 2


def test_the_cursor_on_type_something_else_keeps_the_question_but_no_buttons() -> None:
    screen = RECORDED_2351.replace("  \u276f 1. Red", "    1. Red").replace(
        "    3. Type something else", "  \u276f 3. Type something else"
    )
    got = _read(screen)
    assert got["suggested"] == [] and got["question"] == "Which colour do you prefer?"


def test_more_than_four_options_keep_the_question_but_no_buttons() -> None:
    options = [f"    {i}. Option {i}" for i in range(2, 7)]
    got = _rows("  Pick one", "  \u276f 1. Option 1", *options, "", FOOTER)
    assert got["suggested"] == [] and got["question"] == "Pick one"


def test_no_question_when_no_menu_is_recognised() -> None:
    assert _rows("  Pick one", "  \u276f 1. A", "  \u276f 2. B", "", FOOTER)["question"] is None
    assert _rows("  Pick one", "    1. A", "    2. B")["question"] is None  # no footer
    assert _read(MENU, "copilot_cli") == {
        "suggested": [],
        "question": None,
        "answer_in_terminal": None,
    }


def test_no_recorded_menu_question_is_its_footer() -> None:
    for screen in (MENU, RECORDED_2351, MULTISELECT, TWO_QUESTIONS, TWO_QUESTIONS_2330):
        question = _read(screen)["question"]
        assert question and "to navigate" not in question and "esc to cancel" not in question


# --------------------------------------------------------- forms only the terminal answers (T3)
@pytest.mark.parametrize(
    "screen, form, question",
    [
        (MULTISELECT, "multi_select", "Pick toppings"),
        (TWO_QUESTIONS, "multi_question", "Pick a colour"),
        # the review screen ("1. Submit answers / 2. Cancel" under the same footer)
        (TWO_QUESTIONS_AFTER_1, "multi_question", None),
        # 2.1.330's two-question page: "Tab/Arrow keys to navigate" and a "✔ Submit" tab
        (TWO_QUESTIONS_2330, "multi_question", "Pick a color:"),
        (REVIEW_2330, "multi_question", None),
        (REVIEW_NAMED, "multi_question", None),
        (REVIEW_WRAPPED_NAMED, "multi_question", None),
        (PREVIEW_NAMED_1, "multi_question", "Which layout is better?"),
        (PREVIEW_NAMED_2, "multi_question", "Which theme is better?"),
    ],
    ids=[
        "2358-multiselect",
        "2358-two-questions",
        "2358-review",
        "2330-two-questions",
        "2330-review-no-footer",
        "2330-review-named-session",
        "2330-review-wrapped-named-session",
        "2330-preview-named-session-1",
        "2330-preview-named-session-2",
    ],
)
def test_recorded_forms_get_no_buttons_and_must_be_answered_in_the_terminal(
    screen: str, form: str, question: str
) -> None:
    got = _read(screen)
    assert got == {"suggested": [], "question": question, "answer_in_terminal": form}
    assert prompts.suggest_from_screen(prompts.clean_screen(screen), "claude_code") == []


def test_a_footer_wrapped_after_its_last_dot_is_read_as_one() -> None:
    """Copilot 5097499056: a narrow pane wraps the multi-select footer after its last "·"."""
    got = _rows(
        "  Pick toppings",
        "  \u276f 1. [ ] Cheese",
        "    2. [ ] Ham",
        "  Enter to select \u00b7 \u2191/\u2193 to navigate \u00b7 Space to toggle \u00b7",
        "  Esc to cancel",
    )
    assert got["answer_in_terminal"] == "multi_select"
    wrapped_named = _rows(
        "  Pick a colour",
        "  \u276f 1. Red",
        "    2. Blue",
        "  Enter to select \u00b7 \u2191/\u2193 to navigate \u00b7 Tab to switch questions \u00b7",
        "  Esc to cancel",
        "\u2500" * 40 + " my-session \u2500",
    )
    assert wrapped_named["answer_in_terminal"] == "multi_question"


def test_a_plain_menu_is_not_a_review_page() -> None:
    """Only "Submit answers" over "Cancel" at the bottom is the footerless review page."""
    assert (
        _rows("  Ship it?", "  \u276f 1. Submit answers", "    2. Later")["answer_in_terminal"]
        is None
    )
    assert _rows("  Ship it?", "  \u276f 1. Yes", "    2. Cancel")["answer_in_terminal"] is None


def test_the_screen_after_a_multiselect_answer_is_no_prompt() -> None:
    assert _read(MULTISELECT_AFTER_1) == {
        "suggested": [],
        "question": None,
        "answer_in_terminal": None,
    }


def test_checkbox_rows_under_the_single_question_footer_are_a_multi_select() -> None:
    got = _rows("  Pick toppings", "  \u276f 1. [ ] Cheese", "    2. [\u2714] Ham", "", FOOTER)
    assert got == {
        "suggested": [],
        "question": "Pick toppings",
        "answer_in_terminal": "multi_select",
    }


def test_a_tab_header_under_the_single_question_footer_is_a_multi_question() -> None:
    got = _rows(
        "  Ask  Colour   Size   Submit",
        "",
        "  Pick a colour",
        "  \u276f 1. Red",
        "    2. Blue",
        "",
        FOOTER,
    )
    assert got == {
        "suggested": [],
        "question": "Pick a colour",
        "answer_in_terminal": "multi_question",
    }


RULE = "\u2500" * 60
SINGLE = ("  Ask \u00b7 Next step", "", "  What next?", "  \u276f 1. Yes", "    2. No", "", FOOTER)
YES_NO = [{"label": "1. Yes", "send": "1"}, {"label": "2. No", "send": "2"}]


@pytest.mark.parametrize("rule", [True, False], ids=["under a rule", "no rule in the tail"])
def test_a_checkbox_line_of_the_agents_above_a_single_choice_menu_is_not_a_form(
    rule: bool,
) -> None:
    """pr-review F3 on 24d821ff: the agent's own text above the dialog ("1. [ ] write tests")
    is not one of its option rows: the menu keeps its buttons."""
    agent = ("  Plan:", "  1. [ ] write tests", "  2. [x] ship it", "")
    got = _rows(*agent, *([RULE] if rule else []), *SINGLE)
    assert got == {"suggested": YES_NO, "question": "What next?", "answer_in_terminal": None}


def test_a_tab_header_line_of_the_agents_above_the_dialogs_rule_is_not_a_form() -> None:
    got = _rows("  Ask  Colour   Size   Submit", "", RULE, *SINGLE)
    assert got == {"suggested": YES_NO, "question": "What next?", "answer_in_terminal": None}


def test_a_tab_header_under_the_dialogs_rule_is_a_multi_question() -> None:
    got = _rows("  1. [ ] write tests", RULE, "  Ask  Next   Then   Submit", *SINGLE[1:])
    assert got["answer_in_terminal"] == "multi_question" and got["suggested"] == []


def test_checkbox_rows_without_a_cursor_row_are_read_in_the_block_above_the_footer() -> None:
    assert _rows("  Pick", "    1. [ ] Cheese", "    2. [ ] Ham", "", FOOTER)[
        "answer_in_terminal"
    ] == ("multi_select")
    got = _rows("  1. [ ] write tests", "", "  Pick", "    1. Cheese", "    2. Ham", "", FOOTER)
    assert got["answer_in_terminal"] is None


def test_a_form_footer_higher_up_is_not_the_dialog() -> None:
    """As for menus, only the last line counts: agent text above another dialog is not it."""
    footer = "  \u2191/\u2193 to navigate \u00b7 space to toggle \u00b7 esc to cancel"
    got = _rows("  Pick toppings", "  \u276f 1. [ ] Cheese", "", footer, "", "  Done.")
    assert got["answer_in_terminal"] is None


def test_other_footers_are_not_forms() -> None:
    for footer in ("  Esc to cancel \u00b7 Tab to amend", "  space to toggle", "  esc to cancel"):
        assert _rows("  \u276f 1. [ ] Cheese", "", footer)["answer_in_terminal"] is None


# -------------------------------------------------------------------- the backend (Hermes host)
def _rig(tmp_path: Path, screen: str, options: HostOptions = HERMES_OPTIONS) -> ActionsRig:
    r = ActionsRig(tmp_path, "busy", options=options)
    r.cao.terminals[WAITING]["provider"] = "claude_code"
    r.cao.screen_outputs[WAITING] = screen
    r.cao.outputs[WAITING] = screen
    return r.warm()


def _inputs(rig: ActionsRig) -> int:
    return rig.cao.count("POST", f"/terminals/{WAITING}/input")


def _answer(rig: ActionsRig, text: str = "1") -> Dict[str, Any]:
    token = rig.actions.prompt(WAITING)["prompt_token"]
    return {"answer": text, "expect_status": "waiting_user_answer", "prompt_token": token}


def test_prompt_reply_carries_the_question_of_the_recorded_2351_menu(tmp_path: Path) -> None:
    got = _rig(tmp_path, RECORDED_2351).actions.prompt(WAITING)
    validate_hermes("actions.schema.json", got, "PromptResponse")
    assert got["question"] == "Which colour do you prefer?"
    assert "answer_in_terminal" not in got
    assert [s["send"] for s in got["suggested"]] == ["1", "2"]


@pytest.mark.parametrize(
    "screen, form",
    [
        (MULTISELECT, "multi_select"),
        (TWO_QUESTIONS, "multi_question"),
        (TWO_QUESTIONS_AFTER_1, "multi_question"),
    ],
    ids=["2358-multiselect", "2358-two-questions", "2358-review"],
)
def test_prompt_reply_of_a_form_says_answer_in_the_terminal(
    tmp_path: Path, screen: str, form: str
) -> None:
    got = _rig(tmp_path, screen).actions.prompt(WAITING)
    validate_hermes("actions.schema.json", got, "PromptResponse")
    assert got["answer_in_terminal"] == form
    assert got["suggested"] == []
    assert got["prompt_token"]  # still read: the page tells one question from the next


@pytest.mark.parametrize(
    "screen, form",
    [
        (MULTISELECT, "multi_select"),
        (TWO_QUESTIONS, "multi_question"),
        (TWO_QUESTIONS_AFTER_1, "multi_question"),
        (TWO_QUESTIONS_2330, "multi_question"),
        (REVIEW_2330, "multi_question"),
        (REVIEW_WRAPPED_NAMED, "multi_question"),
        (PREVIEW_NAMED_1, "multi_question"),
    ],
    ids=[
        "2358-multiselect",
        "2358-two-questions",
        "2358-review",
        "2330-two-questions",
        "2330-review-no-footer",
        "2330-review-wrapped-named-session",
        "2330-preview-named-session",
    ],
)
def test_answer_refuses_to_type_into_a_form(tmp_path: Path, screen: str, form: str) -> None:
    rig = _rig(tmp_path, screen)
    body = _answer(rig)
    with pytest.raises(ShelfError) as exc:
        rig.actions.answer(WAITING, body)
    e = exc.value
    assert (e.code, e.http_status, e.retryable) == ("answer_in_terminal", 409, False)
    assert e.detail == {"form": form} and e.message == ANSWER_IN_TERMINAL_MESSAGE
    validate_hermes("errors.schema.json", e.envelope())
    assert _inputs(rig) == 0  # nothing typed
    # not counted as answered: once the terminal shows a plain menu, an answer goes through
    rig.cao.screen_outputs[WAITING] = RECORDED_2351
    rig.now += 11  # past the 10 s prompt cache
    assert rig.actions.answer(WAITING, _answer(rig))["delivered"] is True
    assert _inputs(rig) == 1


def test_a_stale_token_on_a_form_is_prompt_changed(tmp_path: Path) -> None:
    rig = _rig(tmp_path, RECORDED_2351)
    body = _answer(rig)
    rig.cao.screen_outputs[WAITING] = MULTISELECT
    with pytest.raises(ShelfError) as exc:
        rig.actions.answer(WAITING, body)
    assert exc.value.code == "prompt_changed" and _inputs(rig) == 0


def test_answer_to_the_recorded_2351_menu_is_still_typed(tmp_path: Path) -> None:
    rig = _rig(tmp_path, RECORDED_2351)
    assert rig.actions.answer(WAITING, _answer(rig, "2"))["delivered"] is True
    assert _inputs(rig) == 1


def test_screen_fallback_reads_no_form(tmp_path: Path) -> None:
    """An older CAO without ``mode=screen`` (422): the full output can miss letters, so nothing
    is read from it, as for menus; the typed answer is what such a CAO always had."""
    rig = _rig(tmp_path, MULTISELECT)
    rig.cao.screen_mode = False
    got = rig.actions.prompt(WAITING)
    assert "answer_in_terminal" not in got and "question" not in got
    assert rig.actions.answer(WAITING, _answer(rig))["delivered"] is True


@pytest.mark.parametrize("screen", [MULTISELECT, TWO_QUESTIONS, RECORDED_2351])
def test_kiro_crew_reply_and_answer_are_unchanged(tmp_path: Path, screen: str) -> None:
    """Every option off (Kiro Crew): no new field, the shared schema, and the answer is typed."""
    rig = _rig(tmp_path, screen, HostOptions())
    got = rig.actions.prompt(WAITING)
    validate("actions.schema.json", got, "PromptResponse")
    assert set(got) == {"terminal_id", "status", "provider", "tail", "suggested", "prompt_token"}
    assert got["suggested"] == []
    assert rig.cao.reads_in_mode(WAITING, "screen") == 0
    assert rig.actions.answer(WAITING, _answer(rig))["delivered"] is True
    assert _inputs(rig) == 1


def test_a_reply_without_the_fields_stays_valid_for_the_hermes_schema(tmp_path: Path) -> None:
    got: Dict[str, Any] = _rig(tmp_path, "  Running tests...\n").actions.prompt(WAITING)
    validate_hermes("actions.schema.json", got, "PromptResponse")
    assert "question" not in got and "answer_in_terminal" not in got
    tails: List[str] = got["tail"]
    assert tails == ["  Running tests..."]
