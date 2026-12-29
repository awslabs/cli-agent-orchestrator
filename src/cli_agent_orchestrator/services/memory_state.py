"""Inline state versions. Only the active dated entries are rendered in the wiki."""

import base64
import json
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

_MARKER = "\n<!-- cao-state-history: "
_HEADING = "\n## "
_ANY_MARKER = re.compile(r"^[ \t]*<!--[ \t]*cao-state-history:", re.MULTILINE)
_DATED_HEADING = re.compile(r"\n## \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\r?(?=\n|$)")


@dataclass
class StateTopic:
    header: str
    archive: str
    earlier: int
    first: str
    live: list[str]

    def current_header(self) -> str:
        return "\n".join(
            line
            for line in self.header.splitlines()
            if not line.startswith("<!-- memory-version: ")
        )

    def archived(self) -> list[str]:
        sections = json.loads(base64.b64decode(self.archive, validate=True)) if self.archive else []
        if (
            not isinstance(sections, list)
            or len(sections) != self.earlier
            or any(
                not isinstance(section, str) or not section.startswith(_HEADING)
                for section in sections
            )
        ):
            raise ValueError("state topic archive contains invalid entries")
        return sections

    def sections(self) -> list[tuple[str, str]]:
        return [section_text(section) for section in self.archived() + self.live]

    def write(self, header: str, newest: str | None, replace: bool) -> str:
        if newest is None:
            archive, earlier, live = self.archive, self.earlier, self.live
        elif replace:
            archived = self.archived() + self.live
            archive = base64.b64encode(json.dumps(archived, ensure_ascii=False).encode()).decode()
            earlier, live = len(archived), [newest]
        else:
            archive, earlier, live = self.archive, self.earlier, [*self.live, newest]
        lengths = ",".join(str(len(section)) for section in live[:-1])
        return (
            f"{header.rstrip()}{_MARKER}{self.first} {earlier} {lengths} {archive} -->"
            + "".join(live)
        )


def section_text(section: str) -> tuple[str, str]:
    stamp, _, body = section[len(_HEADING) :].partition("\n")
    return stamp.removesuffix("\r"), body.removesuffix("\n")


def read_state_topic(text: str) -> StateTopic | None:
    if _MARKER not in text:
        return None
    preamble, heading, rest = text.partition(_HEADING)
    header, marker, value = preamble.rpartition(_MARKER)
    value = value.removesuffix("\r")
    if not marker or not heading or "\n" in value or not value.endswith(" -->"):
        return None
    try:
        first, count, lengths, archive = value[:-4].split(" ", 3)
        earlier = int(count)
        if earlier < 0 or datetime.fromisoformat(first).utcoffset() is None:
            return None
    except ValueError:
        return None
    remaining = heading + rest
    live = []
    for length in lengths.split(",") if lengths else ():
        # A live body may contain dated headings; use the saved boundary when it fits.
        if not length.isascii() or not length.isdecimal() or len(length) > len(str(len(remaining))):
            break
        size = int(length)
        if size <= len(_HEADING) or not _DATED_HEADING.match(remaining, size):
            break
        live.append(remaining[:size])
        remaining = remaining[size:]
    else:
        live.append(remaining)
        return StateTopic(header, archive, earlier, first, live)

    # A hand edit can invalidate lengths. Keep the archive and recover the rest
    # of the visible entries from their Markdown headings.
    starts = [0, *(match.start() for match in _DATED_HEADING.finditer(remaining, 1))]
    live.extend(remaining[start:end] for start, end in zip(starts, starts[1:] + [len(remaining)]))
    return StateTopic(header, archive, earlier, first, live)


def current_wiki(text: str) -> str:
    state = read_state_topic(text)
    return state.current_header() + state.live[-1] if state else text


def has_state_archive(text: str) -> bool:
    """Detect the archive marker above the first dated entry, even if it is damaged."""
    return _ANY_MARKER.search(_DATED_HEADING.split(text, 1)[0]) is not None


def holds_state_history(text: str) -> bool:
    """True when the topic archives earlier texts, or has an archive that can't be read."""
    if not has_state_archive(text):
        return False
    state = read_state_topic(text)
    try:
        return state is None or bool(state.archived())
    except (ValueError, RecursionError):
        return True


def read_topic(path: Path) -> str:
    with path.open(encoding="utf-8", newline="") as stream:
        text = stream.read()
    if not has_state_archive(text):
        return text.replace("\r\n", "\n").replace("\r", "\n")
    return text
