"""Inline state versions. Only the active dated entries are rendered in the wiki."""

import base64
import json
from dataclasses import dataclass
from pathlib import Path

_MARKER = "\n<!-- cao-state-history: "
_HEADING = "\n## "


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
        return json.loads(base64.b64decode(self.archive, validate=True)) if self.archive else []

    def sections(self) -> list[tuple[str, str]]:
        return [section_text(section) for section in self.archived() + self.live]

    def write(self, header: str, newest: str, replace: bool) -> str:
        if replace:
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
    return stamp, body.removesuffix("\n")


def read_state_topic(text: str) -> StateTopic | None:
    if _MARKER not in text:
        return None
    preamble, heading, rest = text.partition(_HEADING)
    header, marker, value = preamble.rpartition(_MARKER)
    if not marker or not heading or "\n" in value or not value.endswith(" -->"):
        return None
    first, earlier, lengths, archive = value[:-4].split(" ", 3)
    remaining = heading + rest
    live = []
    for length in lengths.split(",") if lengths else ():
        size = int(length)
        live.append(remaining[:size])
        remaining = remaining[size:]
    live.append(remaining)
    if any(not section.startswith(_HEADING) for section in live):
        raise ValueError("state topic entry boundaries do not match its history header")
    return StateTopic(header, archive, int(earlier), first, live)


def current_wiki(text: str) -> str:
    state = read_state_topic(text)
    return state.current_header() + state.live[-1] if state else text


def read_topic(path: Path) -> str:
    with path.open(encoding="utf-8", newline="") as stream:
        text = stream.read()
    if _MARKER not in text.partition(_HEADING)[0]:
        return text.replace("\r\n", "\n").replace("\r", "\n")
    return text
