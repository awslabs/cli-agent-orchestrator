"""Run one part of the unit suite, so CI can split it over several runners (#1726).

``CAO_TEST_PART=2/3`` keeps part 2 of 3; without it nothing changes. Whole test files are
spread by the times in ``unit_test_times.json``, the slowest first, each to the part with the
least work. That depends only on the collected tests and the times file, so every run and
every pytest-xdist worker decides the same. A file that is not listed counts as average.

``CAO_TEST_PART_REPORT=<file>`` writes what the run collected and ran.
``scripts/unit_test_parts.py`` compares those reports and refreshes the times file.
"""

import hashlib
import json
import os
import re
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path
from test._must_run import MARKER, marker_gates
from typing import Any, Mapping, Sequence

import pytest

PART_ENV = "CAO_TEST_PART"
REPORT_ENV = "CAO_TEST_PART_REPORT"
TIMES_FILE = Path(__file__).with_name("unit_test_times.json")
_KEY = "cao_test_part"


def parse_part(value: str) -> tuple[int, int]:
    match = re.fullmatch(r"([0-9]+)/([0-9]+)", value)
    part, parts = (int(match[1]), int(match[2])) if match else (0, 0)
    if not 1 <= part <= parts:
        raise pytest.UsageError(
            f"{PART_ENV} must be k/n with 1 <= k <= n, such as 2/3, got {value!r}"
        )
    return part, parts


def load_times() -> dict[str, Sequence[float]]:
    """Test file -> [seconds, number of tests] of the run the times were taken from."""
    times: dict[str, Sequence[float]] = json.loads(TIMES_FILE.read_text(encoding="utf-8"))
    return times


def file_of(nodeid: str) -> str:
    return nodeid.split("::", 1)[0]


def assign_files(
    counts: Mapping[str, int], times: Mapping[str, Sequence[float]], parts: int
) -> dict[str, int]:
    """Give each file in ``counts`` (file -> tests collected now) a part from 1 to ``parts``."""
    tests = sum(count for _seconds, count in times.values())
    average = sum(seconds for seconds, _count in times.values()) / tests if tests else 1.0

    def weight(name: str) -> float:
        seconds, count = times.get(name, (average, 1))
        return seconds / count * counts[name]  # scaled, so a file that grew weighs more

    load = [0.0] * parts
    assigned = {}
    for name in sorted(counts, key=lambda name: (-weight(name), name)):
        lightest = load.index(min(load))
        load[lightest] += weight(name)
        assigned[name] = lightest + 1
    return assigned


class TestParts:
    __test__ = False

    def __init__(self, part: int, parts: int, report: str | None) -> None:
        self.part, self.parts, self.report = part, parts, report
        self.suite: dict[str, Any] = {"collected": 0, "digest": "", "must_run": {}}
        self.tests: dict[str, str] = {}
        self.seconds: defaultdict[str, float] = defaultdict(float)
        self.digests: set[str | None] = set()

    # Last, so the split sees what -m and -k left. It drops tests without calling
    # pytest_deselected: another part runs them, so the must_run gate must not object.
    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, items: list[pytest.Item]) -> None:
        nodeids = sorted(item.nodeid for item in items)
        self.suite["collected"] = len(nodeids)
        self.suite["digest"] = digest(nodeids)
        for item in items:
            for gate in marker_gates(item.get_closest_marker(MARKER)):
                self.suite["must_run"].setdefault(gate, []).append(item.nodeid)
        if self.parts > 1:
            assigned = assign_files(Counter(map(file_of, nodeids)), load_times(), self.parts)
            items[:] = [item for item in items if assigned[file_of(item.nodeid)] == self.part]

    @pytest.hookimpl(optionalhook=True)
    def pytest_configure_node(self, node: Any) -> None:
        node.workerinput[_KEY] = (self.part, self.parts)

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node: Any) -> None:
        # xdist compares only what the split left on each worker, so compare the full
        # collections here. A worker that died without an answer counts as different.
        suite = getattr(node, "workeroutput", {}).get(_KEY)
        self.digests.add(suite and suite["digest"])
        self.suite = suite or self.suite

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        self.seconds[file_of(report.nodeid)] += report.duration
        outcome: str = report.outcome
        if outcome == "skipped" and hasattr(report, "wasxfail"):
            outcome = "xfailed"
        if report.when == "call" or outcome != "passed":
            self.tests[report.nodeid] = outcome

    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        if hasattr(session.config, "workeroutput"):
            session.config.workeroutput[_KEY] = self.suite
        elif len(self.digests) > 1:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED  # and no report
        elif self.report:
            counts = Counter(map(file_of, self.tests))
            times = {name: [round(self.seconds[name], 2), counts[name]] for name in counts}
            data = {"part": self.part, "parts": self.parts, **checkout(), **self.suite}
            path = Path(self.report)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({**data, "tests": self.tests, "times": times}))

    def pytest_terminal_summary(self, terminalreporter: Any) -> None:
        terminalreporter.write_line(
            f"unit test part {self.part}/{self.parts}: ran {len(self.tests)} of "
            f"{self.suite['collected']} collected tests"
        )
        if len(self.digests) > 1:
            terminalreporter.write_line(
                "unit test part: FAILED, the pytest-xdist workers collected different tests. "
                f"A run without {PART_ENV} shows which."
            )


def checkout() -> dict[str, str]:
    """The Python version and commit that every part and the check must share."""
    command = ["git", "-C", str(Path(__file__).parent), "rev-parse", "HEAD"]
    commit = subprocess.run(command, check=True, capture_output=True, text=True).stdout.strip()
    return {"python": f"{sys.version_info.major}.{sys.version_info.minor}", "commit": commit}


def digest(nodeids: Sequence[str]) -> str:
    return hashlib.sha256("\n".join(sorted(nodeids)).encode()).hexdigest()


def pytest_configure(config: pytest.Config) -> None:
    # Out of the environment before any test runs: tests start pytest sessions of their own,
    # and those must run in full. Workers get the part from pytest_configure_node instead.
    value, report = os.environ.pop(PART_ENV, None), os.environ.pop(REPORT_ENV, None)
    if hasattr(config, "workerinput"):
        if _KEY in config.workerinput:
            part, parts = config.workerinput[_KEY]
            config.pluginmanager.register(TestParts(part, parts, None))
    elif value is not None:
        part, parts = parse_part(value)
        config.pluginmanager.register(TestParts(part, parts, report))
