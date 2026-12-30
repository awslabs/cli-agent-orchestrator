"""Which record numbers are missing, and when CAO can't know it."""

import pytest

from cli_agent_orchestrator.telemetry import coverage

# Session, number, time.
FIRST = [("a", n, n) for n in range(5)]


@pytest.mark.parametrize(
    "marks, missing, unknown",
    [
        ([("a", n, n) for n in (5, 3, 4, 9, 5, 1, 10)], [[0, 0], [2, 2], [6, 8]], False),
        ([("a", 0, 0), ("a", 2, 2), ("b", 1, 9)], [], True),  # Another process, or not?
        ([("a", 0, 0), ("a", 2, 2), ("b", 0, 9), ("b", 1, 10)], [[1, 1]], False),
        (FIRST + [("b", 5, 5), ("b", 6, 6)], [], True),  # /clear, or a new process with a loss.
        (FIRST + [("a", 0, 9), ("a", 1, 10), ("a", 3, 12)], [[2, 2]], False),  # Resumed.
        (FIRST + [("a", 1, 9), ("a", 2, 10)], [], True),  # Resumed, and its start is lost.
        (FIRST + FIRST, [], False),  # Sent again after a kill.
        (FIRST + [("a", 0, 9), ("a", 3, 3)], [], False),  # A late one from before the resume.
        (FIRST + [None], [], True),  # No session, number or usable time.
        ([(str(n), 0, 0) for n in range(coverage.MAX_PARTS + 1)], [], True),
    ],
)
def test_gaps_for_each_session_and_process(marks, missing, unknown):
    seen = coverage.new_seen({})
    for mark in marks:
        coverage.add(seen, mark)
    assert coverage.gaps(seen) == (missing, unknown) and seen["records"] == len(marks)
    found = coverage.judge({}, seen, True)
    assert found.get("gaps", []) == missing and found.get("gaps_unknown", False) == unknown


def test_the_ranges_are_bounded_and_a_forgotten_gap_is_unknown():
    seen = coverage.new_seen({})
    for number in range(0, 400, 2):
        coverage.add(seen, ("a", number, number))
    missing, unknown = coverage.gaps(seen)
    assert unknown and len(missing) == coverage.MAX_RANGES - 1


def test_one_line_for_a_person():
    found = {"state": "received", "records": 3}
    line = "received, 3 records"
    assert coverage.describe(found) == line
    assert coverage.describe({**found, "records": 1}) == "received, 1 record"
    assert coverage.describe({**found, "gaps_unknown": True}) == (
        f"{line}, unknown whether some are missing"
    )
    found.update(gaps=[[2, 4], [7, 7]], gaps_unknown=True, reason="r")
    more = "gap in the record numbers: 2-4, 7, more may be missing (r)"
    assert coverage.describe(found) == f"{line}, {more}"
