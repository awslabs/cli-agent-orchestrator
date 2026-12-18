"""Recognize top-level CommonMark code-fence boundaries."""

from __future__ import annotations

import re

Fence = tuple[str, int]

_OPENING = re.compile(r"^(`{3,}+|~{3,}+)([^\r\n]*)$")


def fence_transition(line: str, fence: Fence | None) -> tuple[Fence | None, bool]:
    """Return the active fence and whether this line opened or closed it."""
    if fence is None and not line.lstrip(" \t").startswith(("```", "~~~")):
        return None, False
    position = len(line) - len(line.lstrip(" \t"))
    if position > 3 or "\t" in line[:position]:
        return fence, False
    candidate = line[position:]
    if fence is None:
        match = _OPENING.fullmatch(candidate)
        if match is None or (match[1][0] == "`" and "`" in match[2]):
            return None, False
        return (match[1][0], len(match[1])), True
    marker_length = len(candidate) - len(candidate.lstrip(fence[0]))
    if marker_length >= fence[1] and not candidate[marker_length:].strip(" \t"):
        return None, True
    return fence, False


def fenced_lines(lines: list[str]) -> set[int]:
    """Indices of top-level fence markers and their contents."""
    if not any("```" in line or "~~~" in line for line in lines):
        return set()
    protected: set[int] = set()
    fence: Fence | None = None
    for index, line in enumerate(lines):
        was_fenced = fence is not None
        fence, changed = fence_transition(line, fence)
        if was_fenced or changed:
            protected.add(index)
    return protected


def strip_fenced_code(text: str) -> str:
    """Remove complete and unclosed top-level code blocks."""
    if "```" not in text and "~~~" not in text:
        return text
    source_lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    protected = fenced_lines(source_lines)
    return "\n".join("" if index in protected else line for index, line in enumerate(source_lines))
