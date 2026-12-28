"""Canonical native-topic kind metadata, separate from the legacy header."""

import re

KINDS = frozenset({"fact", "ruling", "state"})
_KIND_LINE = re.compile(r"^<!-- cao-kind: (fact|ruling|state) -->$")


def validate_kind(kind: str | None) -> str | None:
    if kind is not None and kind not in KINDS:
        raise ValueError("kind must be one of: fact, ruling, state")
    return kind


def _preamble_id_index(topic: str) -> tuple[list[str], int | None]:
    """Return the preamble lines and the index of the first id line in them.

    The preamble is everything before the first ``\n## `` heading. ``read_kind`` and
    ``set_kind`` both use this, so an id-like line in the body is never treated as the
    topic's id line. The preamble's lines are a prefix of ``topic.splitlines()``.
    """
    lines = topic.split("\n## ", 1)[0].splitlines()
    for index, line in enumerate(lines):
        if line.startswith("<!-- id: "):
            return lines, index
    return lines, None


def read_kind(topic: str) -> str | None:
    lines, index = _preamble_id_index(topic)
    if index is None or index + 1 >= len(lines):
        return None
    match = _KIND_LINE.fullmatch(lines[index + 1].strip())
    return match.group(1) if match else None


def set_kind(topic: str, kind: str | None) -> str:
    _, index = _preamble_id_index(topic)
    if index is None:
        if kind is not None:
            raise ValueError("cannot record kind: the topic has no id line")
        return topic
    lines = topic.splitlines(keepends=True)
    if index + 1 < len(lines) and _KIND_LINE.fullmatch(lines[index + 1].strip()):
        del lines[index + 1]
    if kind is not None:
        if not lines[index].endswith(("\n", "\r")):
            lines[index] += "\n"
        lines.insert(index + 1, f"<!-- cao-kind: {kind} -->\n")
    return "".join(lines)
