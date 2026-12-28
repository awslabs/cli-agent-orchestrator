#!/usr/bin/env python3
"""Check the reports of a split unit test run, or refresh the times that balance it (#1726).

    python scripts/unit_test_parts.py check FOLDER   every collected test ran exactly once
    python scripts/unit_test_parts.py times FOLDER   check, then write test/unit_test_times.json

FOLDER holds one ``report*.json`` per part, written by ``test/_test_parts.py``. ``check`` also
fails when a ``must_run`` test of a gate in ``CAO_MUST_RUN`` was skipped or is missing.

The times only balance the parts: with old times every test still runs, but one part takes
longer than the others. Refresh them when the seconds that ``check`` prints drift apart.
"""

import json
import os
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Mapping, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test import _test_parts  # noqa: E402
from test._must_run import active_gates  # noqa: E402


def load_reports(folder: Path) -> list[dict[str, Any]]:
    reports = [json.loads(path.read_text()) for path in folder.rglob("report*.json")]
    return sorted(reports, key=lambda report: report["part"])


def check(folder: Path, gates: set[str]) -> list[str]:
    """What is wrong with the parts together; empty when they are exactly the suite."""
    reports = load_reports(folder)
    if not reports:
        return ["no part reports found"]
    first = reports[0]
    if any(report["parts"] != first["parts"] for report in reports):
        return ["the reports come from runs with different numbers of parts"]
    if any(report["digest"] != first["digest"] for report in reports):
        return ["the parts collected different tests"]
    have = Counter(report["part"] for report in reports)
    problems = [
        f"part {part} of {first['parts']} has {have[part]} reports, not 1"
        for part in range(1, first["parts"] + 1)
        if have[part] != 1
    ]
    ran = Counter(test for report in reports for test in report["tests"])
    problems += [f"{test}: ran in {times} parts" for test, times in ran.items() if times > 1]
    if not problems and _test_parts.digest(list(ran)) != first["digest"]:
        problems.append(f"{len(ran)} tests ran, not the collected suite of {first['collected']}")
    outcomes = {test: result for report in reports for test, result in report["tests"].items()}
    problems += [f"{test}: failed" for test, result in outcomes.items() if result == "failed"]
    for gate in sorted(gates):
        tests = first["must_run"].get(gate, [])
        if not tests:
            problems.append(f"must_run[{gate}]: no must_run test was collected")
        for test in tests:
            if outcomes.get(test, "did not run") in ("skipped", "did not run"):
                problems.append(f"must_run[{gate}] {test}: {outcomes.get(test, 'did not run')}")
    return problems


def main(argv: Sequence[str], environ: Mapping[str, str]) -> int:
    if len(argv) != 2 or argv[0] not in ("check", "times"):
        print(__doc__)
        return 2
    folder = Path(argv[1])
    problems = check(folder, active_gates(dict(environ)))
    for problem in problems:
        print(f"unit test parts: {problem}")
    if problems:
        return 1
    reports = load_reports(folder)
    for report in reports:
        seconds = sum(spent for spent, _count in report["times"].values())
        print(f"part {report['part']}: {len(report['tests'])} tests, {seconds:.0f} s of test time")
    print(f"{len(reports)} part(s), {reports[0]['collected']} tests, each ran once")
    if argv[0] == "times":
        times = {name: spent for report in reports for name, spent in report["times"].items()}
        lines = [f"{json.dumps(name)}: {json.dumps(times[name])}" for name in sorted(times)]
        _test_parts.TIMES_FILE.write_text("{\n" + ",\n".join(lines) + "\n}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], os.environ))
