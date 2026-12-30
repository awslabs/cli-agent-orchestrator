"""What arrived of one launch, and what is missing (#2197).

Claude Code numbers its records from 0 in each process, but it names only the session, not the
process. ``/clear`` starts a new session in the same process, and a resumed session goes on in a new
one. So records are kept apart by session and by process start, as far as the order of numbers and
times shows it. Where that leaves a doubt, the answer is "unknown", never "nothing is missing".
"""

import time
from typing import Any, Optional

# After the end of a launch its last batch may still arrive.
DRAIN_SECONDS = 15
# Claude Code sends its first records at start, before any prompt.
SILENT_AFTER_SECONDS = 120
MAX_RANGES = 64
MAX_PARTS = 16
# Session, record number, time in nanoseconds. None: the record doesn't say it.
Mark = Optional[tuple[str, int, int]]


def new_seen(launch: dict[str, Any]) -> dict[str, Any]:
    return {"started": launch.get("started"), "records": 0, "parts": []}


def _part_of(
    seen: dict[str, Any], session: str, number: int, when: int
) -> Optional[dict[str, Any]]:
    """The records of the same session in which this number and this time fit together.

    In one process a higher number is never older. If it is, the session goes on in a new process.
    """
    parts: list[dict[str, Any]] = seen["parts"]
    for part in parts[::-1]:
        newer = number >= part["high"] and when >= part["time"]
        older = number <= part["high"] and when <= part["time"]
        if part["session"] == session and (newer or older):
            return part
    if len(parts) >= MAX_PARTS:
        return None
    parts.append({"session": session, "high": number, "time": when, "ranges": []})
    return parts[-1]


def add(seen: dict[str, Any], mark: Mark) -> None:
    """Add one record. Records can come late or twice."""
    seen["records"] += 1
    part = _part_of(seen, *mark) if mark else None
    if mark is None or part is None:
        seen["unknown"] = True
        return
    _, number, when = mark
    if number > part["high"]:
        part.update(high=number, time=when)
    ranges: list[list[int]] = part["ranges"]
    index = len(ranges)
    while index and ranges[index - 1][0] > number:
        index -= 1
    if index and number <= ranges[index - 1][1]:
        return
    ranges.insert(index, [number, number])
    for left in (index, index - 1):
        if 0 <= left < len(ranges) - 1 and ranges[left][1] + 1 == ranges[left + 1][0]:
            ranges[left][1] = ranges.pop(left + 1)[1]
    if len(ranges) > MAX_RANGES:  # Bounded: forget the oldest gap, but not that there was one.
        ranges[0][1] = ranges.pop(1)[1]
        seen["unknown"] = True


def gaps(seen: dict[str, Any]) -> tuple[list[list[int]], bool]:
    """The missing record numbers, and whether more may be missing.

    A part that has number 0 is the start of a process. One without it, next to others, may belong
    to any of them, so what it could fill or lack is unknown.
    """
    parts, missing, unknown = seen["parts"], [], bool(seen.get("unknown"))
    loose = [part for part in parts if part["ranges"][0][0] > 0]
    for part in parts:
        expected = 0
        if part in loose and len(parts) > 1:
            unknown, expected = True, part["ranges"][0][0]
        others = [span for other in loose if other is not part for span in other["ranges"]]
        for low, high in part["ranges"]:
            if low > expected:
                if any(a < low and b >= expected for a, b in others):
                    unknown = True
                else:
                    missing.append([expected, low - 1])
            expected = high + 1
    return missing, unknown


def judge(launch: dict[str, Any], seen: dict[str, Any], running: bool) -> dict[str, Any]:
    """The coverage of one launch. Silence and an outage never look like "nothing happened"."""
    if launch.get("state"):
        return {"state": launch["state"], "reason": launch.get("reason")}
    now, end = time.time(), launch.get("until")
    over = end is not None and now >= end
    down = not running and not over
    if seen.get("records") and seen.get("started") == launch.get("started"):
        found: dict[str, Any] = {"state": "received", "records": seen["records"]}
        missing, unknown = gaps(seen)
        # A late batch can still fill a new gap.
        if missing and now - seen.get("changed", 0) >= DRAIN_SECONDS:
            found["gaps"] = missing
        if unknown:
            found["gaps_unknown"] = True
        return {**found, "reason": "the receiver is not running now"} if down else found
    if down:
        return {"state": "intake_unavailable", "reason": "the receiver is not running"}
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
        text += ", more may be missing" if missing else ", unknown whether some are missing"
    return f"{text} ({found['reason']})" if found.get("reason") else text
