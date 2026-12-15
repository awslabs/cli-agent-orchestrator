"""Canonical native-topic kind metadata, separate from the legacy header."""

import re

KINDS = frozenset({"fact", "ruling", "state"})
_KIND_LINE = re.compile(r"^<!-- cao-kind: (fact|ruling|state) -->$")


def validate_kind(kind: str | None) -> str | None:
    if kind is not None and kind not in KINDS:
        raise ValueError("kind must be one of: fact, ruling, state")
    return kind


def read_kind(topic: str) -> str | None:
    lines = topic.split("\n## ", 1)[0].splitlines()
    for index, line in enumerate(lines):
        if line.startswith("<!-- id: ") and index + 1 < len(lines):
            match = _KIND_LINE.fullmatch(lines[index + 1])
            return match.group(1) if match else None
    return None


def set_kind(topic: str, kind: str | None) -> str:
    lines = topic.splitlines(keepends=True)
    for index, line in enumerate(lines):
        if line.startswith("<!-- id: "):
            if index + 1 < len(lines) and _KIND_LINE.fullmatch(lines[index + 1].strip()):
                del lines[index + 1]
            if kind is not None:
                lines.insert(index + 1, f"<!-- cao-kind: {kind} -->\n")
            return "".join(lines)
    if kind is not None:
        raise ValueError("cannot record kind: the topic has no id line")
    return topic
