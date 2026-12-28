#!/usr/bin/env python3
"""Check the parts of a split unit test run, or refresh the times that balance it (#1726).

``pack REPORT`` runs after each part. It moves ``.coverage`` next to the report that
``test/_test_parts.py`` wrote, as ``coverage-<part>``, and notes its hash in the report.

``check FOLDER`` runs on all parts together. It fails unless there are as many parts as
``UNIT_TEST_PARTS`` says, all from this commit and Python version, each with the coverage file it
packed, and every collected test ran exactly once. It also fails when a ``must_run`` test of a
gate in ``CAO_MUST_RUN`` was skipped or is missing.

``times FOLDER`` writes ``test/unit_test_times.json`` from the parts of any one complete run. The
times only balance the parts: with old times every test still runs, but one part takes longer than
the others. Refresh them when the seconds that ``check`` prints drift apart.
"""

import argparse
import hashlib
import json
import os
import shutil
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Mapping, Sequence

from coverage import CoverageData
from coverage.exceptions import CoverageException

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from test import _test_parts  # noqa: E402
from test._must_run import active_gates  # noqa: E402

from scripts.ci_changed_paths import UNIT_TEST_PARTS  # noqa: E402


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def pack(path: Path) -> None:
    report = json.loads(path.read_text())
    target = path.with_name(f"coverage-{report['part']}")
    shutil.move(".coverage", target)
    path.write_text(json.dumps(report | {"coverage": sha256(target)}))


def load_reports(folder: Path) -> list[dict[str, Any]]:
    reports = [json.loads(path.read_text()) for path in folder.rglob("report*.json")]
    return sorted(reports, key=lambda report: report["part"])


def check_coverage(folder: Path, reports: Sequence[Mapping[str, Any]]) -> list[str]:
    """`coverage combine` only warns about a file it can't use, so each is checked before."""
    problems = []
    files = {path.name: path for path in sorted(folder.glob("coverage*"))}
    for part, packed in ((report["part"], report.get("coverage")) for report in reports):
        path = files.pop(f"coverage-{part}", None)
        if path is None:
            problems.append(f"part {part} has no coverage file")
        elif sha256(path) != packed:
            problems.append(f"{path.name} is not the file that part {part} packed")
        else:
            data = CoverageData(basename=str(path))
            try:
                data.read()
                usable = bool(data.measured_files())
            except CoverageException:
                usable = False
            if not usable:
                problems.append(f"{path.name} has no readable coverage")
    return problems + [f"{name} belongs to no part" for name in files]


def check(folder: Path, gates: set[str], expected: Mapping[str, object] | None = None) -> list[str]:
    """What is wrong with the parts together; empty when they are exactly the suite.

    Without ``expected`` the parts only have to agree with each other.
    """
    reports = load_reports(folder)
    if not reports:
        return ["no part reports found"]
    first = reports[0]
    expected = expected or {key: first.get(key) for key in ("parts", "python", "commit")}
    problems = [
        f"part {report['part']}: {key} is {report.get(key)}, expected {value}"
        for report in reports
        for key, value in expected.items()
        if report.get(key) != value
    ]
    if problems:
        return problems
    if any(report["digest"] != first["digest"] for report in reports):
        return ["the parts collected different tests"]
    wanted = range(1, first["parts"] + 1)
    have = Counter(report["part"] for report in reports)
    problems = [
        f"part {part} of {first['parts']} has {have[part]} reports, not {int(part in wanted)}"
        for part in sorted({*wanted, *have})
        if have[part] != int(part in wanted)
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
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("pack", "check", "times"))
    parser.add_argument("path", type=Path, help="the report to pack, or the folder of all parts")
    parser.add_argument("--parts", type=int, help="check a local run with this many parts")
    args = parser.parse_args(argv)
    if args.command == "pack":
        pack(args.path)
        return 0
    folder = args.path
    if args.command == "check":
        here = _test_parts.checkout()
        parts = args.parts or UNIT_TEST_PARTS.get(here["python"], 1)
        problems = check(folder, active_gates(dict(environ)), {"parts": parts, **here})
        problems += check_coverage(folder, load_reports(folder))
    else:
        problems = check(folder, set())
    for problem in problems:
        print(f"unit test parts: {problem}")
    if problems:
        return 1
    reports = load_reports(folder)
    for report in reports:
        seconds = sum(spent for spent, _count in report["times"].values())
        print(f"part {report['part']}: {len(report['tests'])} tests, {seconds:.0f} s of test time")
    print(f"{len(reports)} part(s), {reports[0]['collected']} tests, each ran once")
    if args.command == "times":
        times = {name: spent for report in reports for name, spent in report["times"].items()}
        lines = [f"{json.dumps(name)}: {json.dumps(times[name])}" for name in sorted(times)]
        _test_parts.TIMES_FILE.write_text("{\n" + ",\n".join(lines) + "\n}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], os.environ))
