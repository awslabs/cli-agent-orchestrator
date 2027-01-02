"""Which record numbers are missing, and when CAO can't know it."""

import pytest

from cli_agent_orchestrator.telemetry import coverage

# Session, number, time.
FIRST = [("a", n, n) for n in range(5)]
MANY = [("a", n, n) for n in range(coverage.MAX_RECENT + 1)]


@pytest.mark.parametrize(
    "marks, missing",
    [
        ([("a", n, n) for n in (5, 3, 4, 9, 5, 1, 10)], [[0, 0], [2, 2], [6, 8]]),  # Late, twice.
        ([("a", 0, 0), ("a", 2, 2), ("b", 0, 9), ("b", 1, 10)], [[1, 1]]),  # Each from its start.
        (FIRST + FIRST, []),  # Sent again after a kill.
        (MANY + MANY[-1:], []),
        # From here on there are two ways to sort the records into processes.
        ([("a", 0, 100), ("a", 0, 200), ("a", 2, 201), ("a", 1, 101)], None),  # Resumed, a late 1.
        ([("a", 0, 0), ("a", 2, 2), ("b", 1, 9)], None),  # Another process, or not?
        (FIRST + [("b", 5, 5), ("b", 6, 6)], None),  # /clear, or a new process with a loss.
        (FIRST + [("a", 0, 9)], None),  # Resumed.
        (MANY + MANY[:1], None),  # The same, or another one? Its time is forgotten.
        ([("a", 0, 5), ("a", 2, 4)], None),  # A higher number that is older.
        ([("a", 0, 0), ("a", 4, 4), ("a", 2, 5)], None),
        (FIRST + [None], None),  # No session, number or usable time.
        ([(str(n), 0, 0) for n in range(coverage.MAX_SESSIONS + 1)], None),
        ([("a", n, n) for n in range(0, 2 * coverage.MAX_RANGES + 2, 2)], None),  # Too many gaps.
    ],
)
def test_gaps_are_named_only_if_there_is_one_way_to_sort_the_records(marks, missing):
    seen = coverage.new_seen({})
    for mark in marks:
        coverage.add(seen, mark)
    assert coverage.gaps(seen) == (missing or [], missing is None)
    assert seen["records"] == len(marks) and len(seen["sessions"]) <= coverage.MAX_SESSIONS
    assert len(seen.get("recent", ())) <= coverage.MAX_RECENT
    assert all(len(ranges) <= coverage.MAX_RANGES for ranges in seen["sessions"].values())
    found = coverage.judge({}, seen, None)
    assert found.get("gaps", []) == (missing or [])
    assert found.get("gaps_unknown", False) == (missing is None)


def test_one_line_for_a_person():
    found = {"state": "received", "records": 3}
    line = "received, 3 records"
    assert coverage.describe(found) == line
    assert coverage.describe({**found, "records": 1}) == "received, 1 record"
    assert coverage.describe({**found, "gaps_unknown": True}) == (
        f"{line}, unknown whether some are missing"
    )
    found.update(gaps=[[2, 4], [7, 7]], reason="r")
    more = "gap in the record numbers: 2-4, 7 (r)"
    assert coverage.describe(found) == f"{line}, {more}"
