"""What a waiting terminal is asking, and the answers that are safe to offer as buttons.

Only prompt shapes that were recorded are recognised, and only for the provider they were recorded
on. Unknown text or another provider gives no suggestions, never a guess. v1 knows the ``mock_cli``
approval line; Claude Code numbered menus, their question, and the AskUserQuestion forms a typed
answer cannot answer (multi-select, several questions) are recognised from rendered screen text
only (the raw stream can have missing letters). Terminal text is shown with bidi, zero-width and
C1 control characters removed (``text.strip_invisible``).
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

from .text import strip_invisible

TAIL_LINES = 20
LINE_CHARS = 400

_ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)?|[@-Z\\-_])")
_MOCK_APPROVAL = re.compile(r"APPROVAL_REQUIRED: \S.*")
APPROVAL_PROVIDERS = frozenset({"mock_cli"})  # where the APPROVAL_REQUIRED line was observed

_CC_FOOTER_RE = re.compile(
    r"\s*\u2191/\u2193 to navigate \u00b7 [eE]nter to select \u00b7 [eE]sc to cancel\s*"
)
_OPTION_RE = re.compile(r"^\s*(?:\u276f\s+)?(\d+)\.\s+(.+)$")
_CURSOR_RE = re.compile(r"^\s*\u276f\s+(\d+)\.\s")
# The rows Claude Code adds under an AskUserQuestion's own options, recorded in
# test/providers/fixtures/: "Type something else" (2.1.351, claude_code_2351_ask_user_question.txt)
# and "Type something." then "Chat about this" (2.1.330, claude_code_896_herdr_*.txt). They open a
# text box or a chat instead of answering, so they get no button; the typed answer covers them.
# Sending such a row's number does not open the text box: live on 2.1.358, "3" + Enter on the
# 2.1.351 menu was recorded as the answer "3". With the cursor on one of them its text box may
# have the focus, where a number is typed as text
# (claude_code_896_herdr_named_session_focus_type_something.txt keeps the menu and its footer),
# so that screen gets no buttons at all and the hosts show their typed answer.
_CHAT_ROW = "Chat about this"
_TYPE_ROWS = frozenset({"Type something else", "Type something."})
_FREE_TEXT_ROWS = _TYPE_ROWS | {_CHAT_ROW}
# suggested.maxItems in schemas/actions.schema.json
MAX_SUGGESTED = 4


def _sanitize_lines(text: str) -> List[str]:
    """Shared: strip invisible, remove control chars, drop trailing blanks, cap lines and chars."""
    text = strip_invisible(text.replace("\r\n", "\n").replace("\r", "\n"))
    lines = [
        "".join(c if ord(c) >= 32 and ord(c) != 127 else " " if c == "\t" else "" for c in ln)
        for ln in text.split("\n")
    ]
    while lines and not lines[-1].strip():
        lines.pop()
    return [ln[:LINE_CHARS] for ln in lines[-TAIL_LINES:]]


def clean_tail(output: str) -> List[str]:
    """The last 20 non-trailing-blank lines, 400 chars each; ANSI, control, bidi and C1 removed."""
    return _sanitize_lines(_ANSI_RE.sub("", output))


def clean_screen(output: str) -> List[str]:
    """The last 20 non-trailing-blank lines, 400 chars each; control, bidi and C1 removed.

    No ANSI stripping: the text was already rendered by the terminal emulator."""
    return _sanitize_lines(output)


def suggest(tail: List[str], provider: str) -> List[Dict[str, str]]:
    """Quick answers for a recognised yes/no prompt of this provider on the last line."""
    if provider not in APPROVAL_PROVIDERS:
        return []
    last = next((ln for ln in reversed(tail) if ln.strip()), "")
    if _MOCK_APPROVAL.fullmatch(last.strip()):
        return [{"label": "Approve", "send": "y"}, {"label": "Deny", "send": "n"}]
    return []


def suggest_from_screen(tail: List[str], provider: str) -> List[Dict[str, str]]:
    """Answers from a rendered screen: Claude Code menus for ``claude_code``, else ``suggest``."""
    suggested: List[Dict[str, str]] = read_screen(tail, provider)["suggested"]
    return suggested


def read_screen(tail: List[str], provider: str) -> Dict[str, Any]:
    """What a rendered screen asks: ``suggested`` (as ``suggest_from_screen``), and for Claude
    Code its ``question`` and ``answer_in_terminal`` (each ``None`` when there is none).

    ``question`` is the text above the options of a recognised Claude Code dialog (its
    ``Ask · <topic>`` or tab header left out), so a host quotes it instead of the last line, which
    is the dialog's footer. ``answer_in_terminal`` is ``"multi_select"`` or ``"multi_question"``
    for an AskUserQuestion form that a typed answer answers wrongly (``_claude_code_form``); such a
    form never gets buttons either."""
    if provider != "claude_code":
        return {"suggested": suggest(tail, provider), "question": None, "answer_in_terminal": None}
    rows = _dialog_bottom(list(tail))
    form = _claude_code_form(rows)
    if form is not None:
        top = _form_top(rows)
        question = None if top is None or _is_review(rows, top) else _question_above(rows, top)
        return {"suggested": [], "question": question, "answer_in_terminal": form}
    suggested, top = _claude_code_menu_at(rows)
    question = None if top is None else _question_above(rows, top)
    return {"suggested": suggested, "question": question, "answer_in_terminal": None}


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


# The footers of Claude Code's own dialogs end with "esc to cancel" and name "to navigate"; the
# parts between them say what the dialog is. Recorded (test/providers/fixtures/):
# 2.1.358 claude_code_2358_ask_multiselect.txt "↑/↓ to navigate · space to toggle · esc to
# cancel"; claude_code_2358_ask_two_questions.txt and its review screen
# claude_code_2358_ask_two_questions_after_1.txt "↑/↓ to navigate · ←/→ to switch · enter to
# select · esc to cancel"; 2.1.330 claude_code_896_herdr_two_question_page1.txt "Enter to select
# · Tab/Arrow keys to navigate · Esc to cancel" and the named-session two-question pages "... · Tab
# to switch questions · Esc to cancel".
_MULTI_SELECT_PARTS = frozenset({"space to toggle"})
_MULTI_QUESTION_PARTS = frozenset(
    {"\u2190/\u2192 to switch", "tab to switch questions", "tab/arrow keys to navigate"}
)
# A checkbox option row of a multi-select question: "❯ 1. [ ] Cheese", "2. [✔] Ham".
_CHECKBOX_RE = re.compile(r"^\s*(?:\u276f\s+)?\d+\.\s+\[[ \u2714\u2713xX]\]\s")
# The tab header of a multi-question form: "Ask  Colour   Size   Submit" (2.1.358, ticks after
# answered tabs) and "←  ☐ Color  ☐ Size  ✔ Submit  →" (2.1.330). A single question's header is
# "Ask · Colour", with no Submit tab.
_TAB_HEADER_RE = re.compile(r"^\s*(?:Ask\s{2,}|\u2190\s+)\S.*\sSubmit(?:\s+\u2192)?\s*$")
_ASK_HEADER_RE = re.compile(r"^\s*Ask(?:\s+\u00b7\s+.*)?\s*$")
_RULE_RE = re.compile(r"^\s*\u2500{3,}\s*$")
_REVIEW_FIRST = "Submit answers"
_QUESTION_LINES = 4


# The rule a named session draws as the last row under a dialog, "──────── my-session ─"
# (claude_code_896_herdr_named_session_*.txt); CAO's _SESSION_NAME_RULE_PATTERN.
_SESSION_RULE_RE = re.compile(r"^[ \t]*\u2500{8,}[ \t]+\S(?:.*\S)?[ \t]+\u2500+[ \t]*$")
# The tab row over every page of a 2.1.330 multi-question form, "←  ☒ Color  ☒ Size  ✔ Submit  →"
_ARROW_TAB_RE = re.compile(r"^\s*\u2190.*\u2192\s*$")
# The review page's choices are in the last rows: "1. Submit answers", "2. Cancel"
_REVIEW_BOTTOM_ROWS = 3


def _dialog_bottom(rows: List[str]) -> List[str]:
    """``rows`` as a dialog ends them (Copilot 5097499056): without trailing blank rows, without
    a named session's trailing rule and the blank rows above it, and with a footer a narrow pane
    wrapped after its last ``·`` (its last row has none, the row above does) joined into one."""

    def strip() -> None:
        while rows and not rows[-1].strip():
            rows.pop()

    strip()
    if rows and _SESSION_RULE_RE.match(rows[-1]):
        rows.pop()
        strip()
    if (
        len(rows) >= 2
        and "\u00b7" not in rows[-1]
        and "\u00b7" in rows[-2]
        and _footer_parts(f"{rows[-2].rstrip()} {rows[-1].strip()}") is not None
    ):
        rows[-2:] = [f"{rows[-2].rstrip()} {rows[-1].strip()}"]
    return rows


def _footerless_review(rows: List[str]) -> bool:
    """A multi-question form's review page, which has no footer (2.1.330,
    claude_code_896_herdr_review_page*.txt): its cursor option "Submit answers" in the last rows,
    under the form's ``←…→`` tab row, or right over "2. Cancel" as the last row. The page prints
    every answer in full, so a long one pushes the tab row out of the rows read
    (claude_code_896_herdr_review_page_wrapped_named_session.txt); a menu of just those two
    options is then taken as the form too, the safe side: a form missed is one typed into."""
    top = _form_top(rows)
    if top is None or len(rows) - top > _REVIEW_BOTTOM_ROWS or not _is_review(rows, top):
        return False
    if any(_ARROW_TAB_RE.match(r) or _TAB_HEADER_RE.match(r) for r in rows[:top]):
        return True
    last = _OPTION_RE.match(rows[-1])
    return len(rows) - top == 2 and last is not None and last.group(2).strip() == "Cancel"


def _footer_parts(line: str) -> Optional[List[str]]:
    """The lower-cased parts of a Claude Code dialog footer, or ``None`` for any other line."""
    parts = [p.strip().lower() for p in line.split("\u00b7")]
    if len(parts) < 2 or parts[-1] != "esc to cancel":
        return None
    if not any(p.endswith("to navigate") for p in parts):
        return None
    return parts


def _claude_code_form(rows: List[str]) -> Optional[str]:
    """``"multi_question"`` or ``"multi_select"`` when the last line is a Claude Code dialog
    footer and the dialog is an AskUserQuestion form that a number and Enter answer wrongly.

    Recorded live on 2.1.358 through the Hermes gateway: on a multi-select question, "1" + Enter
    ticked option 1 and submitted the form at once (Claude got only "Cheese"); on the first of two
    questions, it recorded "Colour: 1" literally, filled the second on its own and moved to the
    review screen. A multi-question form is told by a ``_MULTI_QUESTION_PARTS`` footer part or a
    tab header with a Submit tab (its review screen too); a multi-select question by ``space to
    toggle`` in the footer or a checkbox option row. ``None`` for any other screen.

    Only the dialog's own rows count (pr-review F3 on 24d821ff): an agent's text above it, such as
    "1. [ ] write tests" above a single-choice menu, does not make a form. A checkbox row counts
    only in the option block (``_dialog_rows``), a tab header only between the dialog's top rule
    and its options."""
    if not rows:
        return None
    parts = _footer_parts(rows[-1])
    if parts is None:
        return "multi_question" if _footerless_review(rows) else None
    header, options = _dialog_rows(rows)
    if _MULTI_QUESTION_PARTS.intersection(parts) or any(_TAB_HEADER_RE.match(r) for r in header):
        return "multi_question"
    if _MULTI_SELECT_PARTS.intersection(parts) or any(_CHECKBOX_RE.match(r) for r in options):
        return "multi_select"
    return None


def _dialog_rows(rows: List[str]) -> Tuple[List[str], List[str]]:
    """The rows of the Claude Code dialog whose footer is ``rows[-1]``: ``(header, options)``.

    ``options`` is the option block, from its top option (``_form_top``, the block of the last
    ``❯`` cursor row) down to the footer; with no cursor row, the block of non-blank rows right
    above the footer. ``header`` is the rows between the dialog's top rule (the nearest ``─`` rule
    above the options) and the options. With no rule in the tail (a dialog taller than the 20 rows
    read), every row above the options: the safe side, since a form missed is a form a number
    answers wrongly."""
    top = _form_top(rows)
    if top is None:
        end = len(rows) - 2
        while end >= 0 and not rows[end].strip():
            end -= 1
        top = end
        while top > 0 and rows[top - 1].strip():
            top -= 1
        top = max(top, 0)
    rule = next((i for i in range(top - 1, -1, -1) if _RULE_RE.match(rows[i])), -1)
    return rows[rule + 1 : top], rows[top:-1]


def _form_top(rows: List[str]) -> Optional[int]:
    """The row of the top option of the block that holds the last ``❯`` cursor row."""
    at = next((i for i in range(len(rows) - 1, -1, -1) if _CURSOR_RE.match(rows[i])), None)
    if at is None:
        return None
    m = _CURSOR_RE.match(rows[at])
    assert m is not None
    col = m.start(1)
    top = at
    idx = at - 1
    while idx >= 0 and rows[idx].strip():
        opt = _OPTION_RE.match(rows[idx])
        if opt is not None and opt.start(1) == col:
            top = idx
        elif _indent(rows[idx]) <= col:
            break
        idx -= 1
    return top


def _is_review(rows: List[str], top: int) -> bool:
    """A multi-question form's review screen: its first option is "Submit answers"."""
    m = _OPTION_RE.match(rows[top])
    return m is not None and m.group(2).strip() == _REVIEW_FIRST


def _question_above(rows: List[str], top: int) -> Optional[str]:
    """The question of a Claude Code dialog: the lines above its top option (``rows[top]``), after
    any blank lines, up to a blank line, a rule or the dialog's header, joined by spaces. At most
    ``_QUESTION_LINES`` lines (the nearest) and ``LINE_CHARS`` characters; ``None`` when empty."""
    idx = top - 1
    while idx >= 0 and not rows[idx].strip():
        idx -= 1
    lines: List[str] = []
    while idx >= 0 and rows[idx].strip() and len(lines) < _QUESTION_LINES:
        line = rows[idx]
        if _RULE_RE.match(line) or _ASK_HEADER_RE.match(line) or _TAB_HEADER_RE.match(line):
            break
        lines.append(line.strip())
        idx -= 1
    text = " ".join(" ".join(reversed(lines)).split())
    return text[:LINE_CHARS] or None


def _claude_code_menu_at(tail: List[str]) -> Tuple[List[Dict[str, str]], Optional[int]]:
    """The numbered options directly above Claude Code's ``enter to select`` footer, and the row
    of the top option once the options were read (``_question_above`` starts there; ``None``
    when none were read).

    The footer must be the last non-blank line of the screen: a footer higher up is text above
    the real dialog (an agent can print a fake menu and footer above a permission dialog, whose
    own footer is different), and its rows are not what a number would select.

    From the footer, blank lines are skipped; the lines above them, up to the next blank line,
    are the block. The option column (the column of the option numbers) comes from the real
    option rows, never from a description: it is the column of the ``❯`` cursor row when the
    block has one (every recorded menu does), and that row must then be one of the options read.
    A block with no cursor row is read once per column that has a numbered line; when more than
    one column gives a list (a numbered description under the last option reads as an option 1
    too), what a number selects is not known, so none is offered. ``_walk`` reads one column.

    The trailing free-text rows (``_CHAT_ROW``, then one of ``_TYPE_ROWS``) are removed once
    each, by their full label: they get no button. Gives no options when the option numbers are
    not 1, 2, 3, ... from the top, when more than ``MAX_SUGGESTED`` options remain once those
    rows are removed (a cut list would hide options), and when the cursor is on a free-text row
    (``_FREE_TEXT_ROWS``), whose text box may have the focus.
    """
    rows = list(tail)
    while rows and not rows[-1].strip():
        rows.pop()
    if not rows or not _CC_FOOTER_RE.fullmatch(rows[-1]):
        return [], None

    idx = len(rows) - 2
    while idx >= 0 and not rows[idx].strip():
        idx -= 1
    top = idx
    while top >= 0 and rows[top].strip():
        top -= 1
    block = range(top + 1, idx + 1)

    cursors = [(i, m.start(1)) for i in block if (m := _CURSOR_RE.match(rows[i])) is not None]
    raw: Optional[List[Tuple[str, str, int]]]
    if cursors:
        if len(cursors) != 1:
            return [], None
        cursor_at, num_col = cursors[0]
        raw = _walk(rows, idx, num_col)
        picked = [text for _, text, i in raw or [] if i == cursor_at]
        if not raw or not picked:
            return [], None
        if picked[0] in _FREE_TEXT_ROWS:
            return [], raw[0][2]
    else:
        columns = sorted({m.start(1) for i in block if (m := _OPTION_RE.match(rows[i]))})
        found = [r for r in (_walk(rows, idx, col) for col in columns) if r is not None]
        if len(found) != 1:
            return [], None
        raw = found[0]

    first = raw[0][2]
    if raw[-1][1] == _CHAT_ROW:
        raw.pop()
    if raw and raw[-1][1] in _TYPE_ROWS:
        raw.pop()
    if len(raw) > MAX_SUGGESTED:
        return [], first
    return [{"label": f"{num}. {text}", "send": num} for num, text, _ in raw], first


def _walk(rows: List[str], idx: int, num_col: int) -> Optional[List[Tuple[str, str, int]]]:
    """The options read up from ``rows[idx]`` with their numbers in column ``num_col``.

    The lines below the lowest option must be indented deeper than ``num_col``. Going up, a
    numbered line whose number is in ``num_col`` is an option; a line indented deeper (numbered
    or not) is a description; a blank line or any other line ends the walk. ``None`` when there
    is no option or the numbers are not 1, 2, 3, ... from the top. Each option is
    ``(number, label, row index)``."""
    while idx >= 0 and rows[idx].strip():
        m = _OPTION_RE.match(rows[idx])
        if m is not None and m.start(1) == num_col:
            break
        if _indent(rows[idx]) <= num_col:
            return None
        idx -= 1
    raw: List[Tuple[str, str, int]] = []
    while idx >= 0 and rows[idx].strip():
        line = rows[idx]
        m = _OPTION_RE.match(line)
        if m is not None and m.start(1) == num_col:
            raw.append((m.group(1), m.group(2).strip(), idx))
        elif (m.start(1) if m is not None else _indent(line)) <= num_col:
            break
        idx -= 1
    raw.reverse()
    if not raw or [num for num, _, _ in raw] != [str(i + 1) for i in range(len(raw))]:
        return None
    return raw
