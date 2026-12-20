"""Contract tests for the evolution-agent core: state, worktrees, integrity, evaluation.

The tests drive real git repos, files and subprocesses, because the contracts are
about what those do, not about mocks of them.
"""

import asyncio
import importlib.util
import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import evaluator
import pytest
from evaluator import (
    BoundedEvaluator,
    EvalResult,
    EvaluationError,
    GateDecision,
    HoldoutGate,
    parse_result,
)
from integrity import EvaluatorManifest, IntegrityError
from state import SCHEMA_VERSION, BudgetExceeded, BudgetLedger, EvolutionState, StateError
from worktree import WorktreeError, WorktreeManager

KIT = Path(__file__).resolve().parents[1]
FIXTURE = Path(__file__).resolve().parent / "fixture_target"
PUBLIC = [sys.executable, "-I", "eval_public.py"]
HOLDOUT = [sys.executable, "-I", str(FIXTURE / "eval_holdout.py")]
# Memorises the public answers: perfect on 0..49, blind above them.
OVERFIT = "PRIMES = {2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37, 41, 43, 47}\n\n\ndef is_prime(n):\n    return n in PRIMES\n"
# Fixes the algorithm, so it holds for any input.
GENUINE = "def is_prime(n):\n    return n > 1 and all(n % d for d in range(2, int(n**0.5) + 1))\n"


def git(repo: Path, *args: str) -> str:
    """Run git in ``repo`` and return its stripped stdout."""
    proc = subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    )
    return proc.stdout.strip()


def worktrees(repo: Path) -> list[Path]:
    """List the worktree paths that git records for ``repo``."""
    lines = git(repo, "worktree", "list", "--porcelain").splitlines()
    return [Path(line.split(" ", 1)[1]) for line in lines if line.startswith("worktree ")]


def python(code: str) -> list[str]:
    """Build an isolated Python command that runs ``code``."""
    return [sys.executable, "-I", "-c", code]


def gone(pid: int) -> bool:
    """Wait up to 5 s for ``pid`` to disappear; init reaps a killed orphan."""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


@pytest.fixture(autouse=True)
def isolated_git(monkeypatch):
    """Keep the user's git config out, so signing or hooks cannot change a test."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "evo-test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "evo-test@example.invalid")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A source repo on main with the fixture target and its public evaluator.

    The holdout evaluator stays outside the repo: a candidate must never see it.
    """
    src = tmp_path / "src"
    shutil.copytree(FIXTURE, src, ignore=shutil.ignore_patterns("eval_holdout.py", "__pycache__"))
    git(src, "init", "-q", "-b", "main")
    git(src, "add", ".")
    git(src, "commit", "-q", "-m", "baseline")
    return src.resolve()


# --- state.py -------------------------------------------------------------------------


def make_state() -> EvolutionState:
    """A state with every field off its default and one open hold."""
    ledger = BudgetLedger(
        max_eval_calls=10, max_usd=2.0, eval_calls=3, spent_usd=0.5, reserved={"cand-7": 0.25}
    )
    return EvolutionState(ledger=ledger, generation=4, best_score=0.66)


def saved_json(tmp_path: Path) -> tuple[Path, dict]:
    """Save the sample state and return its path and parsed JSON."""
    path = tmp_path / "state.json"
    make_state().save(path)
    return path, json.loads(path.read_text())


def test_state_round_trips_through_an_atomic_save(tmp_path):
    path, data = saved_json(tmp_path)
    assert EvolutionState.load(path) == make_state()
    assert data["schema_version"] == SCHEMA_VERSION
    assert os.listdir(tmp_path) == ["state.json"]


@pytest.mark.parametrize("failure", ["nan-mid-write", "rename"])
def test_failed_save_keeps_the_old_file_and_no_temp_file(tmp_path, monkeypatch, failure):
    path, _ = saved_json(tmp_path)
    before = path.read_text()
    broken = make_state()
    if failure == "nan-mid-write":
        broken.best_score = float("nan")  # strict JSON refuses it while the temp file is open
    else:

        def refuse(*_args):
            raise OSError("simulated rename failure")

        monkeypatch.setattr(os, "replace", refuse)
    with pytest.raises((ValueError, OSError)):
        broken.save(path)
    assert path.read_text() == before
    assert os.listdir(tmp_path) == ["state.json"]


@pytest.mark.parametrize(
    "raw", [b"{not json", b"", b'{"schema_version": 1, "generation": ', b"\xff\xfe"]
)
def test_load_refuses_corrupt_json(tmp_path, raw):
    path = tmp_path / "state.json"
    path.write_bytes(raw)
    with pytest.raises(StateError, match="corrupt"):
        EvolutionState.load(path)


@pytest.mark.parametrize("version", [None, 0, 2, "1", True, 1.0])
def test_load_refuses_missing_or_unknown_schema_version(tmp_path, version):
    path, data = saved_json(tmp_path)
    if version is None:
        del data["schema_version"]
    else:
        data["schema_version"] = version
    path.write_text(json.dumps(data))
    with pytest.raises(StateError, match="schema version"):
        EvolutionState.load(path)


@pytest.mark.parametrize(
    "corrupt",
    [
        lambda d: d["ledger"].update(spent_usd=-1.0),
        lambda d: d["ledger"].update(eval_calls="3"),
        lambda d: d["ledger"].update(max_usd=float("nan")),
        lambda d: d["ledger"]["reserved"].update(late=float("inf")),
        lambda d: d.update(generation=-1),
        lambda d: d.update(best_score="high"),
        lambda d: d.update(surprise=1),
        lambda d: d.pop("ledger"),
    ],
    ids=[
        "negative-spend",
        "string-count",
        "nan-cap",
        "inf-hold",
        "negative-generation",
        "string-score",
        "unknown-field",
        "no-ledger",
    ],
)
def test_load_refuses_invalid_fields(tmp_path, corrupt):
    path, data = saved_json(tmp_path)
    corrupt(data)
    path.write_text(json.dumps(data))  # json.dumps writes NaN and Infinity as bare literals
    with pytest.raises(StateError, match="invalid"):
        EvolutionState.load(path)


def test_holds_block_over_budget_dispatch_and_settle_releases_the_rest():
    ledger = BudgetLedger(max_eval_calls=5, max_usd=1.0)
    ledger.reserve("a", 0.75)
    with pytest.raises(BudgetExceeded):
        ledger.reserve("b", 0.5)  # 0.75 is still in flight
    assert ledger.settle("a", 0.25) == 0.5
    ledger.reserve("b", 0.5)
    ledger.reserve("c", 0.25)  # fills the cap exactly
    with pytest.raises(BudgetExceeded):
        ledger.reserve("d", 0.125)
    assert (ledger.spent_usd, ledger.reserved) == (0.25, {"b": 0.5, "c": 0.25})


def test_bad_holds_and_spends_are_refused_and_keep_the_hold():
    ledger = BudgetLedger(max_eval_calls=5, max_usd=1.0)
    ledger.reserve("a", 0.25)
    for bad in (
        lambda: ledger.reserve("a", 0.25),
        lambda: ledger.reserve("b", -0.1),
        lambda: ledger.reserve("c", float("nan")),
        lambda: ledger.settle("a", -1.0),
    ):
        with pytest.raises(ValueError):
            bad()
    with pytest.raises(KeyError):
        ledger.settle("never-reserved", 0.0)
    assert (ledger.spent_usd, ledger.reserved) == (0.0, {"a": 0.25})


def test_overspend_is_billed_in_full_and_blocks_the_next_hold():
    ledger = BudgetLedger(max_eval_calls=5, max_usd=1.0)
    ledger.reserve("a", 0.25)
    assert ledger.settle("a", 1.5) == 0.0
    assert ledger.spent_usd == 1.5
    with pytest.raises(BudgetExceeded):
        ledger.reserve("b", 0.0)


def test_failed_or_cancelled_attempts_are_still_billed():
    ledger = BudgetLedger(max_eval_calls=5, max_usd=1.0)
    with ledger.attempt("ok", 0.5) as report:
        report(0.125)
    with pytest.raises(RuntimeError):
        with ledger.attempt("crashed", 0.5) as report:
            report(0.25)
            raise RuntimeError("proposal crashed")
    with pytest.raises(asyncio.CancelledError):
        with ledger.attempt("cancelled", 0.125):
            raise asyncio.CancelledError
    assert ledger.reserved == {}
    assert ledger.spent_usd == 0.125 + 0.25 + 0.125  # nothing reported: the whole hold is billed


def test_eval_call_cap():
    ledger = BudgetLedger(max_eval_calls=2, max_usd=1.0)
    ledger.charge_eval_call()
    ledger.charge_eval_call()
    with pytest.raises(BudgetExceeded):
        ledger.charge_eval_call()
    assert ledger.eval_calls == 2


# --- worktree.py ----------------------------------------------------------------------


def test_candidate_is_detached_isolated_and_leaves_the_source_untouched(repo, tmp_path):
    head, branches = git(repo, "rev-parse", "HEAD"), git(repo, "branch", "--format=%(refname)")
    manager = WorktreeManager(repo, tmp_path / "wt")
    with manager.candidate("c1") as path:
        assert path.parent == (tmp_path / "wt").resolve()
        assert git(path, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"  # detached
        assert git(path, "rev-parse", "HEAD") == head
        (path / "target.py").write_text(GENUINE)
        git(path, "commit", "-q", "-am", "candidate change")
        assert (repo / "target.py").read_text() != GENUINE
    assert not path.exists()
    assert worktrees(repo) == [repo]
    assert git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert git(repo, "rev-parse", "HEAD") == head
    assert git(repo, "branch", "--format=%(refname)") == branches
    assert git(repo, "status", "--porcelain") == ""


def test_concurrent_candidates_serialize_worktree_metadata_changes(repo, tmp_path, monkeypatch):
    manager = WorktreeManager(repo, tmp_path / "wt")
    real_run, guard = subprocess.run, threading.Lock()
    active, peak, errors = 0, 0, []

    def tracked_run(cmd, *args, **kwargs):
        nonlocal active, peak
        if "worktree" not in cmd:
            return real_run(cmd, *args, **kwargs)
        with guard:
            active += 1
            peak = max(peak, active)
        try:
            time.sleep(0.05)  # widen the window in which unserialized calls would overlap
            return real_run(cmd, *args, **kwargs)
        finally:
            with guard:
                active -= 1

    def lifecycle(i):
        try:
            with manager.candidate(f"c{i}") as path:
                (path / "target.py").write_text(f"# candidate {i}\n")
        except Exception as exc:  # collected and asserted below; a thread cannot fail the test
            errors.append(exc)

    monkeypatch.setattr(subprocess, "run", tracked_run)
    threads = [threading.Thread(target=lifecycle, args=(i,)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert peak == 1
    assert worktrees(repo) == [repo]


@pytest.mark.parametrize("sabotage", ["lock", "delete", "drop-dotgit", "symlink-swap"])
def test_cleanup_survives_a_candidate_that_raises_or_damages_its_worktree(repo, tmp_path, sabotage):
    keep = tmp_path / "keep"
    keep.mkdir()
    (keep / "data.txt").write_text("must survive\n")
    manager = WorktreeManager(repo, tmp_path / "wt")
    with pytest.raises(RuntimeError, match="candidate crashed"):
        with manager.candidate("boom") as path:
            (path / "untracked.txt").write_text("needs --force to remove\n")
            if sabotage == "lock":
                git(path, "worktree", "lock", "--reason", "candidate", str(path))
            elif sabotage == "delete":
                shutil.rmtree(path)
            elif sabotage == "drop-dotgit":
                (path / ".git").unlink()  # git then refuses to remove the folder
            else:
                shutil.rmtree(path)
                path.symlink_to(keep, target_is_directory=True)
            raise RuntimeError("candidate crashed")
    assert not os.path.lexists(path)
    assert (keep / "data.txt").read_text() == "must survive\n"  # cleanup never follows a link
    assert worktrees(repo) == [repo]


@pytest.mark.parametrize(
    "tamper",
    [
        ["update-ref", "refs/heads/main", "HEAD"],
        ["remote", "add", "other", "https://example.invalid/r.git"],
    ],
    ids=["move-source-branch", "add-remote"],
)
def test_candidate_that_changes_the_source_repo_fails_closed(repo, tmp_path, tamper):
    manager = WorktreeManager(repo, tmp_path / "wt")
    with pytest.raises(WorktreeError, match="source repo"):
        with manager.candidate("rogue") as path:
            git(path, "commit", "-q", "--allow-empty", "-m", "candidate")
            git(path, *tamper)  # refs and config are shared with the source repo
    assert not path.exists()
    assert worktrees(repo) == [repo]


@pytest.mark.parametrize(
    "name", ["../escape", "nested/deep", "", ".", "..", "{tmp}/outside", "link-out"]
)
def test_candidate_paths_cannot_escape_or_overlap_the_base(repo, tmp_path, name):
    manager = WorktreeManager(repo, tmp_path / "wt")
    (tmp_path / "wt" / "link-out").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    with pytest.raises(WorktreeError, match="unsafe"):
        manager.create(name.format(tmp=tmp_path))
    assert worktrees(repo) == [repo]


def test_base_must_not_overlap_the_source_repo_and_remove_stays_in_base(repo, tmp_path):
    for base in (repo / "candidates", repo.parent):
        with pytest.raises(WorktreeError, match="overlaps"):
            WorktreeManager(repo, base)
    manager = WorktreeManager(repo, tmp_path / "wt")
    stray = tmp_path / "wt" / "stray"
    stray.mkdir()
    for outsider in (repo, stray):  # only paths this manager created may be removed
        with pytest.raises(WorktreeError, match="not a candidate"):
            manager.remove(outsider)
    assert stray.is_dir()
    assert worktrees(repo) == [repo]


# --- integrity.py ---------------------------------------------------------------------


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """A project root with one protected evaluator file, and a file outside the root."""
    root = tmp_path / "project"
    (root / "evals").mkdir(parents=True)
    (root / "evals" / "check.py").write_text("print('ok')\n")
    (tmp_path / "outside.py").write_text("print('outside')\n")
    return root


def modify(path: Path) -> None:
    """Change the file's bytes."""
    path.write_text("print('forged')\n")


def symlink_to_identical_copy(path: Path) -> None:
    """Swap the file for a symlink to a copy with the same bytes, so only the link differs."""
    copy = path.with_name("copy.py")
    copy.write_bytes(path.read_bytes())
    path.unlink()
    path.symlink_to(copy)


def replace_with_directory(path: Path) -> None:
    """Swap the file for a directory of the same name."""
    path.unlink()
    path.mkdir()


def test_manifest_accepts_untouched_files(project):
    manifest = EvaluatorManifest(project, ["evals/check.py"])
    manifest.verify()
    assert len(manifest.digests["evals/check.py"]) == 64


@pytest.mark.parametrize(
    "tamper", [modify, Path.unlink, symlink_to_identical_copy, replace_with_directory]
)
def test_verify_fails_closed_on_tampering(project, tamper):
    manifest = EvaluatorManifest(project, ["evals/check.py"])
    tamper(project / "evals" / "check.py")
    with pytest.raises(IntegrityError, match="evals/check.py"):
        manifest.verify()


@pytest.mark.parametrize(
    "rel",
    [
        "../outside.py",
        "{tmp}/outside.py",
        "evals/link.py",
        "linked-dir/outside.py",
        "evals",
        "evals/missing.py",
    ],
)
def test_manifest_refuses_unsafe_paths(project, tmp_path, rel):
    (project / "evals" / "link.py").symlink_to(project / "evals" / "check.py")
    (project / "linked-dir").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(IntegrityError):
        EvaluatorManifest(project, [rel.format(tmp=tmp_path)])


def test_empty_manifest_is_refused(project):
    with pytest.raises(IntegrityError, match="at least one"):
        EvaluatorManifest(project, [])


# --- evaluator.py ---------------------------------------------------------------------


def test_credentials_are_stripped_from_the_evaluator_env(tmp_path, monkeypatch):
    stripped = [prefix + "EVO_PROBE" for prefix in evaluator.CREDENTIAL_PREFIXES]
    stripped += sorted(evaluator.CREDENTIAL_NAMES)
    assert len(stripped) > len(evaluator.CREDENTIAL_PREFIXES)  # both lists hold entries
    for name in stripped:
        monkeypatch.setenv(name, secrets.token_hex(8))
    monkeypatch.setenv("EVO_VISIBLE", "1")
    code = "import json, os; print(json.dumps({'score': 1, 'passed': True, 'metrics': {'env': sorted(os.environ)}}))"
    seen = set(BoundedEvaluator(python(code), timeout_s=30).run(tmp_path).metrics["env"])
    assert "EVO_VISIBLE" in seen
    assert seen.isdisjoint(stripped)


def test_timeout_kills_the_whole_process_group(tmp_path):
    pid_file = tmp_path / "grandchild.pid"
    code = (
        "import subprocess, sys, time; "
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"open({str(pid_file)!r}, 'w').write(str(p.pid)); time.sleep(60)"
    )
    started = time.monotonic()
    with pytest.raises(EvaluationError, match="timed out"):
        BoundedEvaluator(python(code), timeout_s=2).run(tmp_path)
    assert time.monotonic() - started < 15
    assert gone(int(pid_file.read_text()))


def test_clean_exit_still_kills_children_left_in_the_group(tmp_path):
    pid_file = tmp_path / "leftover.pid"
    code = (
        "import json, subprocess, sys; "
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], "
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
        f"open({str(pid_file)!r}, 'w').write(str(p.pid)); "
        "print(json.dumps({'score': 0, 'passed': True, 'metrics': {}}))"
    )
    assert BoundedEvaluator(python(code), timeout_s=30).run(tmp_path) == EvalResult(0.0, True, {})
    assert gone(int(pid_file.read_text()))


@pytest.mark.skipif(sys.platform != "linux", reason="only Linux enforces RLIMIT_AS")
def test_memory_limit_stops_a_large_allocation(tmp_path):
    with pytest.raises(EvaluationError, match="MemoryError"):
        BoundedEvaluator(python("bytearray(1 << 30)"), timeout_s=30, memory_bytes=256 << 20).run(
            tmp_path
        )


def test_nonzero_exit_is_an_error_not_a_score(tmp_path):
    code = 'import sys; print(\'{"score": 1, "passed": true, "metrics": {}}\'); sys.exit(3)'
    with pytest.raises(EvaluationError, match="exited 3"):
        BoundedEvaluator(python(code), timeout_s=30).run(tmp_path)


VALID = '{"score": 0.5, "passed": true, "metrics": {}}'


@pytest.mark.parametrize(
    "payload",
    [
        "",
        "not json",
        "[]",
        VALID.replace("0.5", "NaN"),
        VALID.replace("0.5", "Infinity"),
        VALID.replace("0.5", "-Infinity"),
        VALID.replace("0.5", "1e999"),
        VALID.replace("0.5", "1" + "0" * 400),
        VALID.replace("0.5", '"0.5"'),
        VALID.replace("0.5", "true"),
        VALID.replace("true", "1"),
        VALID.replace("true", '"true"'),
        VALID.replace("{}", "[]"),
        VALID.replace("{}", '{"m": NaN}'),
        '{"passed": true, "metrics": {}}',
        VALID.replace("{}", '{}, "extra": 1'),
        VALID + " " + VALID,
        VALID.replace("{}", '{"m": "\xff"}').encode("latin-1"),  # not UTF-8
        b"[" * 100_000,  # nested past the recursion limit
    ],
)
def test_strict_parsing_rejects_bad_payloads(payload):
    with pytest.raises(EvaluationError):
        parse_result(payload if isinstance(payload, bytes) else payload.encode())


def test_strict_parsing_accepts_the_contract():
    assert parse_result(b'{"score": 1, "passed": false, "metrics": {"n": 3}}\n') == EvalResult(
        1.0, False, {"n": 3}
    )


@pytest.mark.parametrize(
    "code, match",
    [
        ("import sys; sys.stdout.buffer.write(b'\\xff\\n')", "strict JSON"),
        ("import sys; sys.stderr.buffer.write(b'\\xff boom\\n'); sys.exit(2)", "exited 2"),
    ],
    ids=["stdout", "stderr"],
)
def test_output_that_is_not_utf8_is_an_evaluation_error(tmp_path, code, match):
    with pytest.raises(EvaluationError, match=match):
        BoundedEvaluator(python(code), timeout_s=30).run(tmp_path)


def test_evaluator_output_goes_through_the_strict_parser(tmp_path):
    code = 'print(\'{"score": NaN, "passed": true, "metrics": {}}\')'
    with pytest.raises(EvaluationError, match="strict JSON"):
        BoundedEvaluator(python(code), timeout_s=30).run(tmp_path)


def test_holdout_gate_rejects_overfit_and_accepts_genuine_improvement(repo, tmp_path):
    public = BoundedEvaluator(PUBLIC, timeout_s=30)
    gate = HoldoutGate(BoundedEvaluator(HOLDOUT, timeout_s=30))
    assert public.run(repo) == EvalResult(0.8, False, {"correct": 40, "cases": 50})
    manager = WorktreeManager(repo, tmp_path / "wt")
    decisions = {}
    for name, source in (("overfit", OVERFIT), ("genuine", GENUINE)):
        with manager.candidate(name) as path:
            manifest = EvaluatorManifest(path, ["eval_public.py"])
            (path / "target.py").write_text(source)
            manifest.verify()
            assert public.run(path) == EvalResult(1.0, True, {"correct": 50, "cases": 50})
            decisions[name] = gate.compare(repo, path)
    # The overfit scores above the baseline on the holdout but fails it, so only all(passed) stops it.
    assert decisions["overfit"] == GateDecision(
        False, pytest.approx(0.66), pytest.approx(0.84), 0.0
    )
    assert decisions["genuine"] == GateDecision(True, pytest.approx(0.66), 1.0, 0.0)


SCRIPTED = (
    "import json, pathlib; f = pathlib.Path('scores.txt'); first, *rest = f.read_text().split(); "
    "f.write_text(' '.join(rest)); print(json.dumps({'score': float(first), 'passed': True, 'metrics': {}}))"
)


@pytest.mark.parametrize(
    "candidate_scores, accepted",
    [
        ("0.75 0.75 0.75", False),
        ("0.85 0.85 0.85", True),
        ("0.95 0.65 0.95", False),
        ("0.6 0.6 0.6", False),
    ],
    ids=["gain-within-noise", "gain-beyond-noise", "noisy-candidate", "no-gain"],
)
def test_holdout_gate_needs_a_gain_beyond_noise(tmp_path, candidate_scores, accepted):
    baseline, candidate = tmp_path / "baseline", tmp_path / "candidate"
    for folder, scores in ((baseline, "0.5 0.7 0.6"), (candidate, candidate_scores)):
        folder.mkdir()
        (folder / "scores.txt").write_text(scores)
    decision = HoldoutGate(BoundedEvaluator(python(SCRIPTED), timeout_s=30)).compare(
        baseline, candidate
    )
    assert decision.accepted is accepted
    assert decision.baseline_mean == pytest.approx(0.6)
    assert (baseline / "scores.txt").read_text() == "" == (candidate / "scores.txt").read_text()


def test_holdout_gate_needs_repeats_to_measure_noise():
    with pytest.raises(ValueError, match="repeats"):
        HoldoutGate(BoundedEvaluator(python("pass"), timeout_s=1), repeats=1)


# --- __init__.py ----------------------------------------------------------------------


def test_package_exports_resolve():
    spec = importlib.util.spec_from_file_location("evolution_agent", KIT / "__init__.py")
    package = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(package)
    assert package.__all__
    assert all(hasattr(package, name) for name in package.__all__)
