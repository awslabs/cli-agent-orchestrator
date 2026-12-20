#!/usr/bin/env python3
"""Gate the weekly evolution flow: run on due dates only, and never over a checkpoint in place.

CAO runs this file before each scheduled run, with no argument, and reads its stdout as JSON. A run
is due every :data:`CADENCE_DAYS` days from :data:`ANCHOR`, by the server's local date. The
workflow refuses a checkpoint of another run, and a checkpoint with an open hold belongs to a drive
that runs or crashed. So while any checkpoint is at the state path, or the path cannot be looked
up, the run is skipped. The state path is the first argument, else ``EVOLUTION_STATE_PATH``, else
:data:`STATE_PATH`.

The reason for a skip goes to stderr, which CAO drops when this file exits 0: it logs only
``Flow evolution-weekly: skipped (execute=false)``. Run this file by hand to see the reason; on
any day, it names what blocks the next due date.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import date
from pathlib import Path

# Customize these values before registering the flow.
ANCHOR = date(2026, 1, 4)  # a Sunday; due dates repeat every CADENCE_DAYS days
CADENCE_DAYS = 7
STATE_PATH = Path.home() / "evo" / "weekly" / "run" / "state.json"


def is_due(today: date) -> bool:
    """Tell whether a scheduled run is due on ``today``.

    :param today: the local date.
    :returns: ``True`` on :data:`ANCHOR` and every :data:`CADENCE_DAYS` days after it.
    """
    days = (today - ANCHOR).days
    return days >= 0 and days % CADENCE_DAYS == 0


def blocker(state_path: Path) -> str | None:
    """Tell why the state path blocks a fresh run.

    :param state_path: the checkpoint path of the scheduled runs.
    :returns: the reason, or ``None`` if the lookup finds nothing there.
    """
    try:
        os.lstat(state_path)  # not os.path.lexists, which reads a failed lookup as no file
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"cannot look up {state_path}: {exc!r}"
    try:
        holds = json.loads(Path(state_path).read_bytes())["state"]["ledger"]["reserved"]
    except (OSError, ValueError, LookupError, TypeError) as exc:
        return f"unreadable checkpoint {state_path}: {exc!r}"
    if holds:
        return f"an open hold in {state_path}: a drive runs or crashed; resume it first"
    return f"a run's checkpoint is at {state_path}: review its patches, then move it away"


def decide(today: date, state_path: Path) -> dict:
    """Build the verdict that CAO reads, and print why a run is skipped to stderr.

    On a date that is not due, the reason also names what would block the next due date.

    :param today: the local date.
    :param state_path: the checkpoint path of the scheduled runs.
    :returns: ``execute``, and the ``as_of``, ``run_id`` and ``state_path`` that fill the
        flow's placeholders.
    """
    reason = blocker(state_path)
    if not is_due(today):
        reason = f"not a due date; {reason}" if reason else "not a due date"
    if reason:
        print(f"evolution-weekly skipped: {reason}", file=sys.stderr)
    as_of = today.isoformat()
    output = {"as_of": as_of, "run_id": f"evolution-weekly-{as_of}", "state_path": str(state_path)}
    return {"execute": reason is None, "output": output}


def main() -> None:
    """Print today's verdict as one line of JSON."""
    state = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("EVOLUTION_STATE_PATH")
    print(json.dumps(decide(date.today(), Path(state or STATE_PATH)), separators=(",", ":")))


if __name__ == "__main__":
    main()
