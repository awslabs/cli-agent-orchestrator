"""What a waiting terminal is asking, and the answers that are safe to offer as buttons.

Only prompt shapes that were recorded are recognised, and only for the provider they were recorded
on. Unknown text or another provider gives no suggestions, never a guess. v1 knows the ``mock_cli``
approval line; Claude Code numbered menus are recognised from rendered screen text only (the raw
stream can have missing letters). Terminal text is shown with bidi, zero-width and C1 control
characters removed (``text.strip_invisible``).
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional, Tuple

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
    if provider == "claude_code":
        return _claude_code_menu(tail)
    return suggest(tail, provider)


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _claude_code_menu(tail: List[str]) -> List[Dict[str, str]]:
    """The numbered options directly above Claude Code's ``enter to select`` footer.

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
    each, by their full label: they get no button. Returns ``[]`` when the option numbers are
    not 1, 2, 3, ... from the top, when more than ``MAX_SUGGESTED`` options remain once those
    rows are removed (a cut list would hide options), and when the cursor is on a free-text row
    (``_FREE_TEXT_ROWS``), whose text box may have the focus.
    """
    rows = list(tail)
    while rows and not rows[-1].strip():
        rows.pop()
    if not rows or not _CC_FOOTER_RE.fullmatch(rows[-1]):
        return []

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
            return []
        cursor_at, num_col = cursors[0]
        raw = _walk(rows, idx, num_col)
        picked = [text for _, text, i in raw or [] if i == cursor_at]
        if not picked or picked[0] in _FREE_TEXT_ROWS:
            return []
    else:
        columns = sorted({m.start(1) for i in block if (m := _OPTION_RE.match(rows[i]))})
        found = [r for r in (_walk(rows, idx, col) for col in columns) if r is not None]
        if len(found) != 1:
            return []
        raw = found[0]

    if raw is None:
        return []
    if raw and raw[-1][1] == _CHAT_ROW:
        raw.pop()
    if raw and raw[-1][1] in _TYPE_ROWS:
        raw.pop()
    if len(raw) > MAX_SUGGESTED:
        return []
    return [{"label": f"{num}. {text}", "send": num} for num, text, _ in raw]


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
