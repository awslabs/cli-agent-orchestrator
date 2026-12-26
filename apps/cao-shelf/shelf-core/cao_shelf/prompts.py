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

_Tuple2 = Tuple[str, str]
_OptInt = Optional[int]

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
_FREE_TEXT_RE = re.compile(r"(?i)^(?:type\s|chat\s(?:about|with)\s)")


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


def _claude_code_menu(tail: List[str]) -> List[Dict[str, str]]:
    """The numbered options directly above Claude Code's ``enter to select`` footer.

    Walks upward from the footer, collecting option lines (``N. label``) and skipping
    description lines indented deeper than the option number column.  Stops at the first
    line that is blank, an option whose indent doesn't match, or any other text not deep
    enough to be a description.  Returns ``[]`` when option numbers are not consecutive
    starting at 1.
    """
    footer_idx = None
    for i in range(len(tail) - 1, -1, -1):
        if _CC_FOOTER_RE.fullmatch(tail[i]):
            footer_idx = i
            break
    if footer_idx is None:
        return []

    idx = footer_idx - 1
    while idx >= 0 and not tail[idx].strip():
        idx -= 1

    raw: List[_Tuple2] = []
    num_col: _OptInt = None
    while idx >= 0:
        line = tail[idx]
        if not line.strip():
            break
        m = _OPTION_RE.match(line)
        if m:
            if num_col is None:
                num_col = m.start(1)
            raw.append((m.group(1), m.group(2).strip()))
        else:
            first_char_col = len(line) - len(line.lstrip())
            if num_col is not None and first_char_col > num_col:
                idx -= 1
                continue
            break
        idx -= 1

    raw.reverse()

    for i, (num, _) in enumerate(raw):
        if num != str(i + 1):
            return []

    while raw and _FREE_TEXT_RE.match(raw[-1][1]):
        raw.pop()

    return [{"label": f"{num}. {text}", "send": num} for num, text in raw]
