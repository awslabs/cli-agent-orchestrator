"""The unit suite split over CI runners (#1726): test/_test_parts.py and its checker."""

import json
import os
import subprocess
import sys
from pathlib import Path
from test import _test_parts

import pytest
from coverage import CoverageData
from hypothesis import given
from hypothesis import strategies as st

from scripts import unit_test_parts

REPO_ROOT = Path(__file__).resolve().parents[1]
PYTHON = f"{sys.version_info.major}.{sys.version_info.minor}"
XDIST = ("-n", "2", "--dist", "worksteal")

SUITE = {
    "test_a.py": (
        "import pytest\n"
        "@pytest.mark.parametrize('n', range(6))\n"
        "def test_many(n): pass\n"
        "@pytest.mark.skip(reason='no tool')\n"
        "def test_skipped(): pass\n"
    ),
    "test_b.py": (
        "import pytest\n"
        "@pytest.mark.must_run('unit')\n"
        "def test_assurance(): pass\n"
        "@pytest.mark.xfail\n"
        "def test_known_bug(): assert False\n"
    ),
    "test_c.py": "def test_one(): pass\ndef test_two(): pass\n",
    "test_new.py": "def test_not_in_the_times_file(): pass\n",
}
TIMES = {"test_a.py": [9.0, 7], "test_b.py": [4.0, 2], "test_c.py": [3.0, 2], "gone.py": [5.0, 1]}


@pytest.fixture
def suite(tmp_path: Path) -> Path:
    root = tmp_path / "suite"
    root.mkdir()
    for name, body in SUITE.items():
        (root / name).write_text(body)
    (root / "conftest.py").write_text(
        "import pathlib\n"
        "from test import _test_parts\n"
        "_test_parts.TIMES_FILE = pathlib.Path(__file__).with_name('times.json')\n"
        "pytest_plugins = ('test._must_run', 'test._test_parts')\n"
    )
    (root / "times.json").write_text(json.dumps(TIMES))
    (root / "pytest.ini").write_text("[pytest]\n")
    return root


def _run(suite: Path, part: str | None, *args: str, report: Path | None = None, **extra: str):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "COV_", "CAO_"))}
    env |= {"PYTHONPATH": str(REPO_ROOT), "PYTHONDONTWRITEBYTECODE": "1", **extra}
    if part is not None:
        env["CAO_TEST_PART"] = part
    if report is not None:
        env["CAO_TEST_PART_REPORT"] = str(report)
    command = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-v", *args]
    return subprocess.run(command, cwd=suite, env=env, capture_output=True, text=True, check=False)


def _run_parts(suite: Path, folder: Path, parts: int, *args: str) -> list[dict]:
    reports = []
    for part in range(1, parts + 1):
        report = folder / f"report-{part}.json"
        result = _run(suite, f"{part}/{parts}", *args, report=report)
        assert result.returncode == 0, result.stdout + result.stderr
        reports.append(json.loads(report.read_text()))
    return reports


# --- the split itself -------------------------------------------------------


@given(
    counts=st.dictionaries(st.text("abcdef", min_size=1, max_size=4), st.integers(1, 50)),
    times=st.dictionaries(
        st.text("abcdef", min_size=1, max_size=4),
        st.tuples(st.floats(0, 500), st.integers(1, 50)),
    ),
    parts=st.integers(1, 6),
)
def test_every_file_gets_exactly_one_part_whatever_the_order(counts, times, parts):
    assigned = _test_parts.assign_files(counts, times, parts)
    assert set(assigned) == set(counts)
    assert set(assigned.values()) <= set(range(1, parts + 1))
    backwards = dict(reversed(list(counts.items())))
    assert _test_parts.assign_files(backwards, times, parts) == assigned


def test_the_split_balances_by_time_and_a_new_file_gets_the_average():
    times = {"slow.py": [60.0, 6], "b.py": [20.0, 2], "c.py": [20.0, 2]}
    # 10 s per test on average: new.py weighs 20 s, so the three others balance slow.py.
    counts = {"slow.py": 6, "b.py": 2, "c.py": 2, "new.py": 2}
    assigned = _test_parts.assign_files(counts, times, 2)
    assert [name for name in counts if assigned[name] != assigned["slow.py"]] == [
        "b.py",
        "c.py",
        "new.py",
    ]


def test_a_file_that_gained_tests_weighs_more_than_its_old_time():
    times = {"grew.py": [10.0, 1], "same.py": [30.0, 3], "other.py": [30.0, 3]}
    assigned = _test_parts.assign_files({"grew.py": 9, "same.py": 3, "other.py": 3}, times, 2)
    assert assigned["same.py"] == assigned["other.py"] != assigned["grew.py"]


def test_the_committed_times_split_the_real_files_evenly():
    times = _test_parts.load_times()
    counts = {name: tests for name, (_seconds, tests) in times.items()}
    assigned = _test_parts.assign_files(counts, times, 3)
    totals = [sum(times[f][0] for f in times if assigned[f] == part) for part in (1, 2, 3)]
    assert min(totals) > 0.95 * max(totals), totals


# --- real pytest sessions ---------------------------------------------------


@pytest.mark.parametrize("xdist", [(), XDIST], ids=["serial", "xdist"])
def test_the_parts_together_are_exactly_the_full_suite(suite: Path, tmp_path: Path, xdist):
    (full,) = _run_parts(suite, tmp_path / "full", 1, *xdist)
    parts = _run_parts(suite, tmp_path / "parts", 3, *xdist)
    assert len(full["tests"]) == full["collected"] == 12
    ran = [test for part in parts for test in part["tests"]]
    assert sorted(ran) == sorted(full["tests"])
    assert {k: v for part in parts for k, v in part["tests"].items()} == full["tests"]
    assert {part["digest"] for part in parts} == {full["digest"]}
    for part in parts:
        assert part["tests"], "a part ran nothing"
    # A file never spans two parts, so tests that share something stay together.
    files = [{test.split("::")[0] for test in part["tests"]} for part in parts]
    assert sum(len(names) for names in files) == len(SUITE)
    assert unit_test_parts.check(tmp_path / "parts", {"unit"}) == []


def test_workers_that_collect_different_tests_fail_every_part(suite: Path, tmp_path: Path):
    """The split hides another part's files from xdist's own comparison of the workers."""
    (suite / "test_a.py").write_text(
        SUITE["test_a.py"]
        + "import os\n"
        + "if os.environ.get('PYTEST_XDIST_WORKER') == 'gw0':\n"
        + "    def test_only_here(): assert False\n"
    )
    xdist_says, split_says = "Different tests were collected", "workers collected different tests"
    full = _run(suite, "1/1", *XDIST)
    assert full.returncode != 0 and xdist_says in full.stdout, full.stdout
    messages = []
    for part in (1, 2, 3):
        report = tmp_path / f"report-{part}.json"
        result = _run(suite, f"{part}/3", *XDIST, report=report)
        assert result.returncode == pytest.ExitCode.TESTS_FAILED, result.stdout
        messages.append([text in result.stdout for text in (xdist_says, split_says)])
        assert not report.exists(), "a part whose workers disagree must not pass as complete"
    # xdist itself still catches it in the part that has the file.
    assert sum(ours for _xdist, ours in messages) >= 2 and all(map(any, messages)), messages


def test_without_the_setting_a_run_a_file_and_k_behave_as_before(suite: Path):
    assert "10 passed, 1 skipped, 1 xfailed" in _run(suite, None).stdout
    assert "2 passed" in _run(suite, None, "test_c.py").stdout
    result = _run(suite, None, "-k", "test_one")
    assert "1 passed, 11 deselected" in result.stdout
    assert "unit test part" not in result.stdout


@pytest.mark.parametrize("xdist", [(), XDIST], ids=["serial", "xdist"])
@pytest.mark.parametrize("value", ["4/3", "0/3", "1/0", "2", "two/3", "-1/3", "1/3/3", "", " "])
def test_a_wrong_setting_stops_with_a_clear_message(suite: Path, value: str, xdist):
    result = _run(suite, value, *xdist)
    assert result.returncode == pytest.ExitCode.USAGE_ERROR
    assert f"CAO_TEST_PART must be k/n with 1 <= k <= n, such as 2/3, got {value!r}" in (
        result.stdout + result.stderr
    )
    assert "passed" not in result.stdout


@pytest.mark.parametrize("xdist", [(), XDIST], ids=["serial", "xdist"])
def test_a_part_without_tests_fails_and_says_so(suite: Path, xdist):
    result = _run(suite, "2/2", "test_new.py", *xdist)
    assert result.returncode == pytest.ExitCode.NO_TESTS_COLLECTED
    assert "unit test part 2/2: ran 0 of 1 collected tests" in result.stdout


def test_child_processes_do_not_inherit_the_setting(suite: Path, tmp_path: Path):
    """Tests start their own pytest sessions; those must run in full."""
    (suite / "test_new.py").write_text(
        "import os\ndef test_env(): assert not [k for k in os.environ if 'CAO_TEST_PART' in k]\n"
    )
    for args in ((), XDIST):
        result = _run(suite, "1/1", *args, report=tmp_path / "r.json")
        assert "test_new.py::test_env" in result.stdout and result.returncode == 0, result.stdout


@pytest.mark.parametrize("xdist", [(), XDIST], ids=["serial", "xdist"])
def test_a_skipped_must_run_test_fails_its_own_part_only(suite: Path, xdist):
    path = suite / "test_b.py"
    path.write_text(path.read_text().replace("assurance(): pass", "assurance(): pytest.skip('x')"))
    codes = [_run(suite, f"{k}/3", *xdist, CAO_MUST_RUN="unit").returncode for k in (1, 2, 3)]
    assert sorted(codes) == [0, 0, 1]


# --- the check after the parts ----------------------------------------------


@pytest.fixture
def reports(suite: Path, tmp_path: Path, monkeypatch) -> Path:
    """Three parts as CI uploads them: each with its own coverage file, packed."""
    folder = tmp_path / "parts"
    _run_parts(suite, folder, 3)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(unit_test_parts.UNIT_TEST_PARTS, PYTHON, 3)
    for part in (1, 2, 3):
        CoverageData(basename=".coverage").add_lines({f"/src/{part}.py": [part]})
        assert unit_test_parts.main(["pack", str(folder / f"report-{part}.json")], {}) == 0
        assert not Path(".coverage").exists()
    return folder


def _edit(folder: Path, part: int, change) -> None:
    path = folder / f"report-{part}.json"
    report = json.loads(path.read_text())
    change(report)
    path.write_text(json.dumps(report))


def _part_with(folder: Path, test: str) -> int:
    paths = {k: folder / f"report-{k}.json" for k in (1, 2, 3)}
    return next(k for k, p in paths.items() if test in json.loads(p.read_text())["tests"])


def _refused(folder: Path, capsys, *args: str) -> str:
    capsys.readouterr()
    code = unit_test_parts.main(["check", str(folder), *args], {"CAO_MUST_RUN": "unit"})
    out = capsys.readouterr().out
    assert code == 1, out
    return out


def test_the_check_accepts_a_complete_set(reports: Path, capsys):
    assert unit_test_parts.main(["check", str(reports)], {"CAO_MUST_RUN": "unit"}) == 0
    assert "3 part(s), 12 tests, each ran once" in capsys.readouterr().out


@pytest.mark.parametrize("part", [1, 2, 3])
def test_the_check_refuses_a_missing_part(reports: Path, part: int, capsys):
    (reports / f"report-{part}.json").unlink()
    assert f"part {part} of 3 has 0 reports, not 1" in _refused(reports, capsys)


def test_the_check_refuses_a_repeated_part_and_one_out_of_range(reports: Path, capsys):
    extra = reports / "report-again.json"
    extra.write_text((reports / "report-3.json").read_text())
    assert "part 3 of 3 has 2 reports, not 1" in _refused(reports, capsys)
    report = json.loads(extra.read_text())
    extra.write_text(json.dumps(report | {"part": 4, "tests": {}}))
    assert "part 4 of 3 has 1 reports, not 0" in _refused(reports, capsys)


def test_the_check_refuses_an_empty_folder(tmp_path: Path, capsys):
    assert "no part reports found" in _refused(tmp_path, capsys)


@pytest.mark.parametrize("part", [1, 2, 3])
def test_the_check_refuses_a_missing_or_corrupt_coverage_file(reports: Path, part: int, capsys):
    """`coverage combine` only warns about these, and the limits then pass on the rest."""
    path = reports / f"coverage-{part}"
    path.write_text("bad coverage file")
    assert f"coverage-{part} is not the file that part {part} packed" in _refused(reports, capsys)
    path.unlink()
    assert f"part {part} has no coverage file" in _refused(reports, capsys)


def test_the_check_refuses_an_extra_and_a_wrongly_labelled_coverage_file(reports: Path, capsys):
    one, two, extra = (reports / f"coverage-{name}" for name in ("1", "2", "4"))
    extra.write_bytes(one.read_bytes())
    assert "coverage-4 belongs to no part" in _refused(reports, capsys)
    extra.unlink()
    swapped = one.read_bytes()
    one.write_bytes(two.read_bytes())
    two.write_bytes(swapped)
    out = _refused(reports, capsys)
    assert "coverage-1 is not the file" in out and "coverage-2 is not the file" in out


@pytest.mark.parametrize("content", [b"bad coverage file", b""], ids=["corrupt", "empty"])
def test_the_check_refuses_coverage_that_was_unusable_when_packed(reports, content, capsys):
    Path(".coverage").write_bytes(content)
    (reports / "coverage-2").unlink()
    assert unit_test_parts.main(["pack", str(reports / "report-2.json")], {}) == 0
    assert "coverage-2 has no readable coverage" in _refused(reports, capsys)


def test_a_part_that_measured_nothing_cannot_be_packed(reports: Path):
    with pytest.raises(FileNotFoundError):
        unit_test_parts.main(["pack", str(reports / "report-1.json")], {})


def test_the_number_of_parts_comes_from_the_setting_not_from_the_report(
    suite: Path, reports: Path, tmp_path: Path, capsys, monkeypatch
):
    single = tmp_path / "single"
    _run_parts(suite, single, 1)
    CoverageData(basename=".coverage").add_lines({"/src/1.py": [1]})
    unit_test_parts.main(["pack", str(single / "report-1.json")], {})
    assert "parts is 1, expected 3" in _refused(single, capsys)
    monkeypatch.setitem(unit_test_parts.UNIT_TEST_PARTS, PYTHON, 1)
    assert unit_test_parts.main(["check", str(single)], {}) == 0
    assert "parts is 3, expected 1" in _refused(reports, capsys)
    # Someone who tries three parts locally says so.
    assert unit_test_parts.main(["check", str(reports), "--parts", "3"], {}) == 0


@pytest.mark.parametrize(("key", "value"), [("python", "3.10"), ("commit", "0" * 40)])
def test_the_check_refuses_a_part_of_another_python_or_commit(reports, key, value, capsys):
    _edit(reports, 2, lambda r: r.update({key: value}))
    assert f"part 2: {key} is {value}, expected " in _refused(reports, capsys)
    _edit(reports, 2, lambda r: r.pop(key))
    assert f"part 2: {key} is None, expected " in _refused(reports, capsys)


def test_the_check_refuses_a_lost_a_repeated_and_an_unfinished_test(reports: Path):
    part = _part_with(reports, "test_c.py::test_one")
    other = part % 3 + 1
    _edit(reports, other, lambda r: r["tests"].update({"test_c.py::test_one": "passed"}))
    assert any("ran in 2 parts" in line for line in unit_test_parts.check(reports, set()))
    _edit(reports, other, lambda r: r["tests"].pop("test_c.py::test_one"))
    assert unit_test_parts.check(reports, set()) == []
    _edit(reports, part, lambda r: r["tests"].pop("test_c.py::test_one"))
    assert any("not the collected suite" in line for line in unit_test_parts.check(reports, set()))


def test_the_check_refuses_parts_that_collected_different_tests(reports: Path):
    _edit(reports, 2, lambda r: r.update(digest="0" * 64))
    assert any("different tests" in line for line in unit_test_parts.check(reports, set()))


def test_the_check_refuses_a_failed_test(reports: Path):
    _edit(reports, 1, lambda r: r["tests"].update({next(iter(r["tests"])): "failed"}))
    assert any("failed" in line for line in unit_test_parts.check(reports, set()))


def test_the_check_refuses_a_skipped_or_absent_must_run_test(reports: Path):
    test = "test_b.py::test_assurance"
    assert unit_test_parts.check(reports, {"unit"}) == []
    assert any("no must_run test" in line for line in unit_test_parts.check(reports, {"other"}))
    _edit(reports, _part_with(reports, test), lambda r: r["tests"].update({test: "skipped"}))
    assert unit_test_parts.check(reports, {"unit"}) == [f"must_run[unit] {test}: skipped"]


def test_the_times_command_writes_what_the_splitter_reads(reports: Path, tmp_path, monkeypatch):
    """The parts come from an earlier CI run: another commit, maybe another number of parts."""
    target = tmp_path / "times.json"
    monkeypatch.setattr(_test_parts, "TIMES_FILE", target)
    monkeypatch.setitem(unit_test_parts.UNIT_TEST_PARTS, PYTHON, 1)
    for part in (1, 2, 3):
        _edit(reports, part, lambda r: r.update(commit="1" * 40))
    assert unit_test_parts.main(["times", str(reports)], {}) == 0
    times = _test_parts.load_times()
    assert {name: tests for name, (_seconds, tests) in times.items()} == {
        "test_a.py": 7,
        "test_b.py": 2,
        "test_c.py": 2,
        "test_new.py": 1,
    }
    assert list(times) == sorted(times)
    target.unlink()
    _edit(reports, 2, lambda r: r.update(commit="2" * 40))
    assert unit_test_parts.main(["times", str(reports)], {}) == 1, "parts of two different runs"
    (reports / "report-2.json").unlink()
    assert unit_test_parts.main(["times", str(reports)], {}) == 1
    assert not target.exists(), "an incomplete set must not replace the times file"
