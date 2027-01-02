"""Find secret patterns in text, and show text that is safe to print."""

import re

from cli_agent_orchestrator.services.secret_gate import find_secret_matches, scan_for_secrets

HIDDEN = "[hidden: matches a secret pattern]"
# Python calls these printable, but they show nothing: the combining grapheme joiner and the
# variation selectors.
_UNSEEN = re.compile(r"[\u034f\ufe00-\ufe0f\U000e0100-\U000e01ef]")


def find_patterns(text: str) -> list[tuple[str, int]]:
    """The first pattern on each line where a match starts, and the number of the line."""
    lines: dict[int, str] = {}
    for name, line, _ in find_secret_matches(text):
        lines.setdefault(line, name)
    return [(name, line) for line, name in sorted(lines.items())]


def quoted(text: str) -> str:
    """``text`` on one line, so that two different texts never look the same. Nothing is hidden."""
    return "".join(
        (
            char
            if char.isprintable() and char != "\\" and not _UNSEEN.match(char)
            else char.encode("unicode_escape", "surrogatepass").decode()
        )
        for char in text
    )


def printable(text: str) -> str:
    """``text`` on one line, control and invisible characters escaped, a secret replaced."""
    if scan_for_secrets(text) is not None:
        return HIDDEN
    return "".join(
        char if char.isprintable() else char.encode("unicode_escape", "surrogatepass").decode()
        for char in text
    )
