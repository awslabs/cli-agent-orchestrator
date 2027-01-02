"""With ``memory.state.replace`` on, readers see only the newest entry of a state note.

The file stays an ordinary note with dated entries, so its history and an older CAO can read it.
"""

import re
from datetime import datetime

from cli_agent_orchestrator.services.memory_kind import read_kind

_ENTRY_HEADING = re.compile(r"^## (\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)$", re.MULTILINE)
# A file is read back with "\n" for every line end, so "\r" ends a line here too.
_DATE_HEADING_LINE = re.compile(
    r"(?:^|(?<=\r))## (?=\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ(?:\r|$))", re.MULTILINE
)
HEADING_LENGTH = len("## 2026-01-01T00:00:00Z")


def state_entries(text: str) -> list[tuple[int, datetime]]:
    """Start and date of every entry if only the newest one is shown, otherwise nothing."""
    from cli_agent_orchestrator.services.settings_service import is_memory_state_replace_enabled

    if read_kind(text) != "state" or not is_memory_state_replace_enabled():
        return []
    entries = []
    for match in _ENTRY_HEADING.finditer(text):
        try:
            entries.append((match.start(), datetime.fromisoformat(match[1])))
        except ValueError:
            continue
    return entries


def current_wiki(text: str) -> str:
    """The note as readers see it: a state note without its older entries."""
    entries = state_entries(text)
    return text[: entries[0][0]] + text[entries[-1][0] :] if entries else text


def keep_whole(content: str) -> str:
    """Put a second space into a line that is exactly an entry heading, so it can't split the text."""
    return _DATE_HEADING_LINE.sub("##  ", content)
