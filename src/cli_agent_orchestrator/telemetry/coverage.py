"""What arrived of one launch, and what is missing (#2197).

Claude Code numbers its records from 0 in each process, but it names only the session, not the
process. ``/clear`` starts a new session in the same process, and a resumed session goes on in a new
one. One direct export can prove where a sequence continues under a new session ID.
"""

import time
from bisect import bisect_right
from typing import Any, Optional

# After the end of a launch its last batch may still arrive.
DRAIN_SECONDS = 15
# Claude Code sends its first records at start, before any prompt.
SILENT_AFTER_SECONDS = 120
MAX_RANGES = 64
MAX_SESSIONS = 16
# The latest records are kept by number and time, to tell a record that came twice from another one.
MAX_RECENT = 2_000
UNCLEAN = "the receiver was stopped hard, so CAO can't tell what arrived before"
# Session, record number, time in nanoseconds. None: the record doesn't say it.
Mark = Optional[tuple[str, int, int]]


def new_seen(launch: dict[str, Any]) -> dict[str, Any]:
    return {"started": launch.get("started"), "records": 0, "sessions": {}}


def add(seen: dict[str, Any], mark: Mark) -> None:
    """Add one record. Records can come late or twice.

    In one process a higher number is never older, and one number has one time. A record that breaks
    this belongs to another process of the same session, and which others do too can't be known.
    ``seen["recent"]`` is not stored: after a restart a record that came twice counts as unknown.
    """
    seen["records"] += 1
    sessions: dict[str, list[list[int]]] = seen["sessions"]
    if mark is None or (mark[0] not in sessions and len(sessions) >= MAX_SESSIONS):
        seen["unknown"] = True
        return
    session, number, when = mark
    ranges = sessions.setdefault(session, [])  # Each: first and last number, their times.
    recent = seen.setdefault("recent", {})
    index = bisect_right(ranges, number, key=lambda span: span[0])
    left, right = ranges[:index][-1:], ranges[index : index + 1]
    if left and number <= left[0][1]:
        if recent.get((session, number)) != when:
            seen["unknown"] = True
        return
    if (left and when < left[0][3]) or (right and when > right[0][2]):
        seen["unknown"] = True
    recent[session, number] = when
    if len(recent) > MAX_RECENT:
        del recent[next(iter(recent))]
    ranges.insert(index, [number, number, when, when])
    for at in (index, index - 1):
        if 0 <= at < len(ranges) - 1 and ranges[at][1] + 1 == ranges[at + 1][0]:
            _, ranges[at][1], _, ranges[at][3] = ranges.pop(at + 1)
    if len(ranges) > MAX_RANGES:  # Bounded: the oldest gap is forgotten.
        _, ranges[0][1], _, ranges[0][3] = ranges.pop(1)
        seen["unknown"] = True


def add_batch(seen: dict[str, Any], marks: list[Mark], *, linkable: bool) -> None:
    """Remember session changes proved by consecutive records from one direct exporter."""
    for mark in marks:
        add(seen, mark)
    if not linkable or seen.get("unknown"):
        return
    for left, right in zip(marks, marks[1:]):
        if left is None or right is None:
            continue
        if left[0] != right[0] and left[1] + 1 == right[1] and left[2] < right[2]:
            link = [left[0], right[1]]
            if seen.setdefault("links", {}).setdefault(right[0], link) != link:
                seen["unknown"] = True


def gaps(seen: dict[str, Any]) -> tuple[list[list[int]], bool]:
    """The missing record numbers, or that they can't be known."""
    if seen.get("unknown"):
        return [], True
    sessions = seen["sessions"]
    streams = list(sessions.values())
    if len(streams) > 1 and any(ranges[0][0] for ranges in streams):
        ordered = sorted(sessions, key=lambda session: sessions[session][0][0])
        links = seen.get("links", {})
        if sessions[ordered[0]][0][0]:
            return [], True
        for left, right in zip(ordered, ordered[1:]):
            first = sessions[right][0][0]
            if links.get(right) != [left, first] or sessions[left][-1][1] + 1 != first:
                return [], True
        streams = [[span for session in ordered for span in sessions[session]]]
    missing = []
    for ranges in streams:
        expected = 0
        for low, high, *_ in ranges:
            if low > expected:
                missing.append([expected, low - 1])
            expected = high + 1
    return missing, False


def judge(launch: dict[str, Any], seen: dict[str, Any], problem: Optional[str]) -> dict[str, Any]:
    """The coverage of one launch. ``problem``: why no receiver is ready, or None."""
    if launch.get("state"):
        return {"state": launch["state"], "reason": launch.get("reason")}
    now, end = time.time(), launch.get("until")
    over = end is not None and now >= end
    problem = None if over else problem
    if seen.get("started") != launch.get("started"):
        seen = {}
    if seen.get("records"):
        found: dict[str, Any] = {"state": "received", "records": seen["records"]}
        missing, unknown = gaps(seen)
        # A late batch can still fill a new gap.
        if missing and now - seen.get("changed", 0) >= DRAIN_SECONDS:
            found["gaps"] = missing
        if unknown:
            found["gaps_unknown"] = True
        return {**found, "reason": problem} if problem else found
    if problem:
        return {"state": "intake_unavailable", "reason": problem}
    if seen.get("unknown"):
        return {"state": "unknown", "reason": UNCLEAN}
    if over or now - launch["started"] > SILENT_AFTER_SECONDS:
        return {"state": "silent", "reason": "records were expected, but none came"}
    return {"state": "waiting"}


def describe(found: dict[str, Any]) -> str:
    """One line for a person."""
    text = str(found.get("state", "unknown")).replace("_", " ")
    if found.get("records"):
        text += f", {found['records']} record{'s' if found['records'] > 1 else ''}"
    if missing := found.get("gaps"):
        shown = ", ".join(f"{a}-{b}" if a != b else str(a) for a, b in missing[:5])
        text += f", gap in the record numbers: {shown}{' and more' if len(missing) > 5 else ''}"
    if found.get("gaps_unknown"):
        text += ", unknown whether some are missing"
    return f"{text} ({found['reason']})" if found.get("reason") else text
