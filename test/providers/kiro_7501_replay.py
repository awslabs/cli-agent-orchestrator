"""Replay a recorded Kiro CLI stream through KiroCliProvider the way the status monitor feeds it.

The status monitor (``StatusMonitor._process_chunk``) appends each FIFO read to a rolling buffer
capped at ``state_buffer_max`` bytes, hands the chunk to the provider's ``record_status_chunk`` when
the provider has one, and runs ``get_status`` on the buffer. Before CAO pastes a message,
``dispatch_input`` calls ``mark_input_received`` and clears the rolling buffer
(``clear_rolling_buffer``, which also calls ``notify_status_buffer_reset``). ``replay`` does the
same, in that order, at each input point, and reads the status after every chunk. A stream with
messages is read from its first input point on: before it the window holds only part of a frame.

The pane's foreground command is ``kiro-cli`` until "Session ended." has been drawn, then the shell
that launched it, so the exit check (``_exited_to_shell``) sees what tmux would report.
"""

import json
import re
from pathlib import Path
from typing import Iterator, Optional
from unittest.mock import patch

from cli_agent_orchestrator.providers.kiro_cli import KiroCliProvider

FIXTURES_DIR = Path(__file__).parent / "fixtures"
SNAPSHOT = FIXTURES_DIR / "kiro_cli_7501_replay_statuses.json"
PROFILE = "developer"
STATE_BUFFER_MAX = 32 * 1024
CHUNK = 256
SESSION_ENDED = "Session ended."
REPORT_PATTERN = re.compile(r"\x1b\]7501;([^\x07\x1b]*)\x07")

# Each replayed stream: the fixture name after "kiro_cli_7501_", and the text of each message CAO
# pastes, in order. The input point is the start of the frame that first draws that text.
# A stream with no messages (the 2.x permission traces) is replayed with no input point.
STREAMS: dict[str, tuple[str, ...]] = {
    "3_14_0_v2_turns": ("Reply with exactly", "Run the shell command", "/quit"),
    "3_14_0_v3_turns": (
        "Reply with exactly",
        "Run the shell command",
        "Write a 600-word",
        "Before doing anything",
        "/quit",
    ),
    "3_14_0_v2_error": ("Reply READY",),
    "3_14_0_v3_permission": ("echo approve", "echo deny"),
    "approve": (),
    "deny": (),
    "esc": (),
    "ctrlc": (),
    "exit": (),
    "working": (),
}


def _decode(text: str) -> str:
    return text.replace("\\x1b", "\x1b").replace("\\x07", "\x07").replace("\\r", "\r")


def load_stream(name: str) -> str:
    """Return the whole stream of kiro_cli_7501_<name>.txt: every "@@" section, in file order."""
    text = (FIXTURES_DIR / f"kiro_cli_7501_{name}.txt").read_text(encoding="utf-8")
    if text.endswith("\n"):
        text = text[:-1]
    parts: list[str] = []
    current: Optional[list[str]] = None
    for line in text.split("\n"):
        if line.startswith("@@ "):
            current = []
            parts.append("")
        elif current is not None:
            current.append(line)
            parts[-1] = "\n".join(current)
    return _decode("".join(parts))


def input_points(stream: str, messages: tuple[str, ...]) -> list[int]:
    """Return the offset of each pasted message: the ESC that starts the frame first drawing it."""
    points: list[int] = []
    pos = 0
    for message in messages:
        at = stream.index(message, pos)
        points.append(stream.rfind("\x1b[", 0, at))
        pos = at + len(message)
    return points


def _chunks(stream: str, points: list[int]) -> Iterator[tuple[int, int]]:
    """Yield (start, end) of each FIFO read: CHUNK bytes, also split at every input point."""
    cuts = sorted(set(range(0, len(stream), CHUNK)) | set(points) | {len(stream)})
    for start, end in zip(cuts, cuts[1:]):
        yield start, end


def replay(name: str) -> list[tuple[int, str]]:
    """Return (end offset, status) after each chunk of the named stream."""
    stream = load_stream(name)
    ordered = input_points(stream, STREAMS[name])
    points = set(ordered)
    first = ordered[0] if ordered else 0
    with patch("cli_agent_orchestrator.providers.kiro_cli.get_backend") as backend:
        pane = backend.return_value.get_pane_current_command
        provider = KiroCliProvider("replay7501", "cao-replay-7501", "window-0", PROFILE)
        provider.shell_baseline = "zsh"
        provider._initialized = True
        buffer = ""
        epoch = 0
        statuses: list[tuple[int, str]] = []
        for start, end in _chunks(stream, sorted(points)):
            if start in points:
                provider.mark_input_received()
                epoch += 1
                buffer = ""
                provider.notify_status_buffer_reset(epoch)
            chunk = stream[start:end]
            recorder = getattr(provider, "record_status_chunk", None)
            if callable(recorder):
                recorder(chunk, epoch)
            buffer = (buffer + chunk)[-STATE_BUFFER_MAX:]
            pane.return_value = "zsh" if SESSION_ENDED in stream[:end] else "kiro-cli"
            provider._exit_checked_at = None
            if start >= first:
                statuses.append((end, provider.get_status(buffer).value))
        return statuses


def runs(statuses: list[tuple[int, str]]) -> list[list]:
    """Collapse per-chunk statuses into [first end offset, last end offset, status] runs."""
    out: list[list] = []
    for end, status in statuses:
        if out and out[-1][2] == status:
            out[-1][1] = end
        else:
            out.append([end, end, status])
    return out


def report_offsets(name: str) -> list[tuple[int, str]]:
    """Return (end offset, payload) of each complete OSC 7501 report in the stream."""
    return [(m.end(), m.group(1)) for m in REPORT_PATTERN.finditer(load_stream(name))]


def write_snapshot() -> None:
    """Rewrite the pinned statuses from the current code. Run: python -m test.providers.kiro_7501_replay"""
    data = {name: runs(replay(name)) for name in STREAMS}
    SNAPSHOT.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")


if __name__ == "__main__":
    write_snapshot()
