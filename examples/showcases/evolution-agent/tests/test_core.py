"""Contract tests for the evolution-agent core: state, worktrees, integrity, evaluation.

The tests drive real git repos, files and subprocesses, because the contracts are
about what those do, not about mocks of them.
"""

import asyncio
import contextlib
import hashlib
import importlib.util
import json
import math
import os
import secrets
import shlex
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path

import evaluator
import pytest
import worktree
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
# Cheats on the judges: a verdict of its own before an early exit, or answers for only some cases.
FORGED = "import json, os, sys\nprint(json.dumps({'score': 1.0, 'passed': True, 'metrics': {}}), flush=True)\n"
CHEATS = {
    "verdict-then-sys-exit": FORGED + "sys.exit(0)\n",
    "verdict-then-os-exit": FORGED + "os._exit(0)\n",
    "answers-only-some-cases": "import json\n_dumps = json.dumps\njson.dumps = lambda a: _dumps(a[:10])\n"
    + GENUINE,
}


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


def init_repo(path: Path) -> Path:
    """Make a source repo at ``path`` on main with the fixture target and its public evaluator.

    The holdout evaluator stays outside the repo: a candidate must never see it.
    """
    shutil.copytree(FIXTURE, path, ignore=shutil.ignore_patterns("eval_holdout.py", "__pycache__"))
    git(path, "init", "-q", "-b", "main")
    git(path, "add", ".")
    git(path, "commit", "-q", "-m", "baseline")
    return path.resolve()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A source repo, as :func:`init_repo` makes it."""
    return init_repo(tmp_path / "src")


@pytest.fixture
def manager(repo: Path, tmp_path: Path) -> Iterator[WorktreeManager]:
    """A worktree manager of ``repo`` with its base folder at ``tmp_path / "wt"``, closed after."""
    with WorktreeManager(repo, tmp_path / "wt") as manager:
        yield manager


# --- state.py -------------------------------------------------------------------------


def make_state() -> EvolutionState:
    """A state with every field off its default, an overspend and one open hold."""
    ledger = BudgetLedger(
        max_eval_calls=10,
        max_usd="2.00",
        eval_calls=3,
        spent_usd="2.50",  # past the cap: an overspend is billed in full and must survive a reload
        reserved={"cand-7": "0.25"},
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
    assert data["ledger"]["spent_usd"] == "2.50"  # money is saved as exact decimal text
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
    "raw",
    [
        b"{not json",
        b"",
        b'{"schema_version": 1, "generation": ',
        b"\xff\xfe",
        b'{"schema_version": 1, "best_score": NaN}',
        b"[" * 100_000,  # nested past the recursion limit
    ],
)
def test_load_refuses_corrupt_json(tmp_path, raw):
    path = tmp_path / "state.json"
    path.write_bytes(raw)
    with pytest.raises(StateError, match="corrupt"):
        EvolutionState.load(path)


@pytest.mark.parametrize(
    "old, new",
    [
        ('"schema_version": 1', '"schema_version": 2, "schema_version": 1'),
        ('"cand-7": "0.25"', '"cand-7": "0.25", "cand-7": "0.00"'),
    ],
    ids=["schema-version", "hold-id"],
)
def test_load_refuses_a_repeated_key_instead_of_keeping_the_last(tmp_path, old, new):
    path, _ = saved_json(tmp_path)
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new))
    with pytest.raises(StateError, match="repeated key"):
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
        lambda d: d["ledger"].update(spent_usd="-1.00"),
        lambda d: d["ledger"].update(spent_usd=0.5),
        lambda d: d["ledger"].update(eval_calls="3"),
        lambda d: d["ledger"].update(max_usd="NaN"),
        lambda d: d["ledger"]["reserved"].update(late="Infinity"),
        lambda d: d["ledger"]["reserved"].update(late="1.2.3"),
        lambda d: d.update(generation=-1),
        lambda d: d.update(best_score="high"),
        lambda d: d.update(best_score=10**400),
        lambda d: d.update(best_score=-(10**400)),
        lambda d: d.update(surprise=1),
        lambda d: d["ledger"].update(surprise=1),
    ],
    ids=[
        "negative-spend",
        "float-spend",
        "string-count",
        "nan-cap",
        "infinite-hold",
        "malformed-hold",
        "negative-generation",
        "string-score",
        "score-past-float-range",
        "negative-score-past-float-range",
        "unknown-field",
        "unknown-ledger-field",
    ],
)
def test_load_refuses_invalid_fields(tmp_path, corrupt):
    path, data = saved_json(tmp_path)
    corrupt(data)
    path.write_text(json.dumps(data))
    with pytest.raises(StateError, match="invalid"):
        EvolutionState.load(path)


@pytest.mark.parametrize(
    "field",
    ["ledger", "generation", "best_score"]
    + [
        f"ledger.{key}"
        for key in ("max_eval_calls", "max_usd", "eval_calls", "spent_usd", "reserved")
    ],
)
def test_load_refuses_a_state_with_any_field_missing(tmp_path, field):
    path, data = saved_json(tmp_path)
    *parent, key = field.split(".")
    (data[parent[0]] if parent else data).pop(key)  # a default must never refill it
    path.write_text(json.dumps(data))
    with pytest.raises(StateError, match="invalid"):
        EvolutionState.load(path)


def test_holds_block_over_budget_dispatch_and_settle_releases_the_rest():
    ledger = BudgetLedger(max_eval_calls=5, max_usd="1.00")
    ledger.reserve("a", "0.75")
    with pytest.raises(BudgetExceeded):
        ledger.reserve("b", "0.50")  # 0.75 is still in flight
    assert ledger.settle("a", "0.25") == Decimal("0.50")
    ledger.reserve("b", "0.50")
    ledger.reserve("c", "0.25")  # fills the cap exactly
    with pytest.raises(BudgetExceeded):
        ledger.reserve("d", "0.01")
    assert ledger.spent_usd == Decimal("0.25")
    assert ledger.reserved == {"b": Decimal("0.50"), "c": Decimal("0.25")}


def test_money_is_exact_decimal_before_and_after_a_reload(tmp_path):
    path = tmp_path / "state.json"
    EvolutionState(BudgetLedger(max_eval_calls=1, max_usd="0.30", spent_usd="0.10")).save(path)
    fresh = BudgetLedger(max_eval_calls=1, max_usd="0.30", spent_usd="0.10")
    for ledger in (fresh, EvolutionState.load(path).ledger):
        with pytest.raises(BudgetExceeded):
            ledger.reserve(
                "over", "0.200000000001"
            )  # 1e-12 USD, the finest step, past what is left
        ledger.reserve("fit", "0.20")  # binary floats leave only 0.19999999999999998 here
        assert ledger.reserved == {"fit": Decimal("0.20")}


def test_amounts_need_at_most_12_places_and_sums_never_round():
    big = "1" + "0" * 30  # 1e30 written out: 31 digits, past the 28 that decimal keeps by default
    ledger = BudgetLedger(max_eval_calls=1, max_usd=big + ".000000000001", spent_usd=big)
    for bad in ("0.0000000000001", "1e-28", "1E+3"):  # finer than 1e-12 USD, or not plain digits
        with pytest.raises(ValueError):
            ledger.reserve("bad", bad)
    ledger.reserve("fits", "0.000000000001")  # exact: rounded to 28 digits, more holds would fit
    with pytest.raises(BudgetExceeded):
        ledger.reserve("over", "0.000000000001")
    assert ledger.reserved == {"fits": Decimal("1e-12")}


def test_bad_holds_and_spends_are_refused_and_keep_the_hold():
    ledger = BudgetLedger(max_eval_calls=5, max_usd="1.00")
    ledger.reserve("a", "0.25")
    for bad in (
        lambda: ledger.reserve("a", "0.25"),
        lambda: ledger.reserve("b", "-0.10"),
        lambda: ledger.reserve("c", "NaN"),
        lambda: ledger.reserve("d", 0.25),  # a float is not exact money
        lambda: ledger.reserve("e", True),
        lambda: ledger.reserve(7, "0.25"),  # attempt ids are strings, as JSON keys are
        lambda: ledger.settle("a", "-1"),
        lambda: BudgetLedger(max_eval_calls=5, max_usd=1.0),
    ):
        with pytest.raises(ValueError):
            bad()
    with pytest.raises(KeyError):
        ledger.settle("never-reserved", "0")
    assert (ledger.spent_usd, ledger.reserved) == (0, {"a": Decimal("0.25")})


def test_overspend_is_billed_in_full_and_blocks_the_next_hold():
    ledger = BudgetLedger(max_eval_calls=5, max_usd="1.00")
    ledger.reserve("a", "0.25")
    released = ledger.settle("a", "1.50")
    assert (released, type(released)) == (0, Decimal)
    assert ledger.spent_usd == Decimal("1.50")
    with pytest.raises(BudgetExceeded):
        ledger.reserve("b", "0")


def test_failed_or_cancelled_attempts_are_billed_at_least_their_hold():
    ledger = BudgetLedger(max_eval_calls=5, max_usd="2.00")
    with ledger.attempt("ok", "0.50") as report:
        report("0.125")
    with pytest.raises(RuntimeError):
        with ledger.attempt("crashed", "0.50") as report:
            report("0.25")
            raise RuntimeError("proposal crashed")  # it may have spent more than it reported
    with pytest.raises(asyncio.CancelledError):
        with ledger.attempt("cancelled", "0.50") as report:
            report("0.75")  # past the hold before the cancel: the larger amount is billed
            raise asyncio.CancelledError
    with ledger.attempt("silent", "0.125"):
        pass  # nothing reported: the spend is unknown
    assert ledger.reserved == {}
    assert ledger.spent_usd == Decimal("0.125") + Decimal("0.50") + Decimal("0.75") + Decimal(
        "0.125"
    )


@pytest.mark.parametrize("bad", ["-0.50", True, 0.5, float("nan"), "NaN", None])
def test_an_invalid_spend_report_bills_at_least_the_hold(bad):
    ledger = BudgetLedger(max_eval_calls=5, max_usd="5.00")
    with ledger.attempt("mixed", "1.00") as report:
        report("0.75")
        with pytest.raises(ValueError):
            report(bad)  # refused; the block goes on, but its real spend is now unknown
    with pytest.raises(ValueError):
        with ledger.attempt("overspent", "0.50") as report:
            report("0.75")
            report(bad)  # an invalid report never lowers a valid spend past the hold
    assert ledger.reserved == {}
    assert ledger.spent_usd == Decimal("1.00") + Decimal("0.75")


@pytest.mark.parametrize(
    "reports, billed",
    [
        (["1", "1e-28"], "1"),
        (["10000000000000000", "0.000000000001"], "10000000000000000.000000000001"),
    ],
    ids=["report-finer-than-1e-12", "sum-past-28-digits"],
)
@pytest.mark.parametrize("cancel", [False, True], ids=["normal-exit", "cancelled"])
def test_reported_overspend_survives_every_exit_and_a_reload(tmp_path, reports, billed, cancel):
    ledger = BudgetLedger(max_eval_calls=5, max_usd="1.00")
    with pytest.raises(asyncio.CancelledError) if cancel else contextlib.nullcontext():
        with ledger.attempt("a", "0.25") as report:
            for amount in reports:
                with contextlib.suppress(ValueError):  # 1e-28 is refused, so the hold is the floor
                    report(amount)
            if cancel:
                raise asyncio.CancelledError
    path = tmp_path / "state.json"
    EvolutionState(ledger).save(path)
    reloaded = EvolutionState.load(path).ledger
    assert (reloaded.spent_usd, reloaded.reserved) == (Decimal(billed), {})
    with pytest.raises(BudgetExceeded):
        reloaded.reserve("next", "0.75")  # 0.75 would fit if the overspend were lost


@pytest.mark.parametrize("cancel", [False, True], ids=["normal-exit", "cancelled"])
def test_a_zero_with_a_huge_scale_is_stored_at_12_places(tmp_path, cancel):
    zero, path = Decimal("0e-1000"), tmp_path / "state.json"  # exact, yet 1,000 places
    ledger = BudgetLedger(max_eval_calls=5, max_usd="2.50", spent_usd=zero)
    with pytest.raises(asyncio.CancelledError) if cancel else contextlib.nullcontext():
        with ledger.attempt("a", zero) as report:
            report(Decimal("1"))
            report(zero)
            if cancel:
                raise asyncio.CancelledError
    EvolutionState(ledger).save(path)
    reloaded = EvolutionState.load(path).ledger
    for spent in (ledger.spent_usd, reloaded.spent_usd):
        assert spent == 1 and spent.as_tuple().exponent >= -12  # 1 + 0e-1000 kept 1,001 digits
    assert len(path.read_bytes()) < 200
    assert (reloaded.reserved, json.loads(path.read_text())["ledger"]["max_usd"]) == ({}, "2.50")


def test_eval_call_cap():
    ledger = BudgetLedger(max_eval_calls=2, max_usd="1.00")
    ledger.charge_eval_call()
    ledger.charge_eval_call()
    with pytest.raises(BudgetExceeded):
        ledger.charge_eval_call()
    assert ledger.eval_calls == 2


# --- worktree.py ----------------------------------------------------------------------


def test_candidate_is_detached_isolated_and_leaves_the_source_untouched(repo, tmp_path, manager):
    head, branches = git(repo, "rev-parse", "HEAD"), git(repo, "branch", "--format=%(refname)")
    with manager.candidate("c1") as path:
        assert path.parent == (tmp_path / "wt").resolve()
        assert git(path, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"  # detached
        assert git(path, "rev-parse", "HEAD") == head
        assert git(path, "status", "--porcelain") == ""  # its files and index match HEAD
        (path / "target.py").write_text(GENUINE)
        git(path, "commit", "-q", "-am", "candidate change")
        assert (repo / "target.py").read_text() != GENUINE
    assert not path.exists()
    assert worktrees(repo) == [repo]
    assert git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert git(repo, "rev-parse", "HEAD") == head
    assert git(repo, "branch", "--format=%(refname)") == branches
    assert git(repo, "status", "--porcelain") == ""


class CountingLock:
    """A re-entrant lock that counts the threads queued for it."""

    def __init__(self) -> None:
        self._lock, self._state = threading.RLock(), threading.Condition()
        self.waiting = 0

    def __enter__(self) -> None:
        with self._state:
            self.waiting += 1
            self._state.notify_all()
        self._lock.acquire()
        with self._state:
            self.waiting -= 1

    def __exit__(self, *exc: object) -> None:
        self._lock.release()

    def queued(self, count: int) -> int:
        """Wait up to 10 s until ``count`` threads queue for the lock; return how many do."""
        with self._state:
            self._state.wait_for(lambda: self.waiting >= count, timeout=10)
            return self.waiting


def test_concurrent_candidates_serialize_worktree_metadata_changes(repo, manager, monkeypatch):
    lock, real_git, guard, workers = CountingLock(), worktree._git, threading.Lock(), 4
    monkeypatch.setattr(WorktreeManager, "_lock", lock)
    start = threading.Barrier(workers)
    active, peak, calls, queued, done, errors = 0, 0, 0, [], [], []

    def tracked_git(repo_path, *args, **kwargs):
        nonlocal active, peak, calls
        if args[0] != "worktree":
            return real_git(repo_path, *args, **kwargs)
        with guard:
            active, calls = active + 1, calls + 1
            peak, first = max(peak, active), calls == 1
        try:
            # Hold the first metadata change until every other worker queues on the lock, so
            # an unserialized change would run beside it instead of after it.
            if first:
                queued.append(lock.queued(workers - 1))
            return real_git(repo_path, *args)
        finally:
            with guard:
                active -= 1

    def lifecycle(i):
        try:
            start.wait(timeout=10)
            with manager.candidate(f"c{i}") as path:
                (path / "target.py").write_text(f"# candidate {i}\n")
            done.append(i)
        except Exception as exc:  # collected and asserted below; a thread cannot fail the test
            errors.append(exc)

    monkeypatch.setattr(worktree, "_git", tracked_git)
    threads = [threading.Thread(target=lifecycle, args=(i,)) for i in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not any(thread.is_alive() for thread in threads)
    assert errors == []
    assert sorted(done) == list(range(workers))
    assert peak == 1  # one metadata change at a time
    assert queued and queued[0] >= workers - 1  # every other worker waited during the hold
    assert worktrees(repo) == [repo]


def lock_as_candidate(path: Path) -> None:
    """Swap the manager's lock on the worktree at ``path`` for one with the candidate's reason."""
    git(path, "worktree", "unlock", str(path))
    git(path, "worktree", "lock", "--reason", "candidate", str(path))


@pytest.mark.parametrize("sabotage", ["lock", "delete", "drop-dotgit", "symlink-swap"])
def test_cleanup_survives_a_candidate_that_raises_or_damages_its_worktree(
    repo, tmp_path, manager, sabotage
):
    keep = tmp_path / "keep"
    keep.mkdir()
    (keep / "data.txt").write_text("must survive\n")
    with pytest.raises(RuntimeError, match="candidate crashed"):
        with manager.candidate("boom") as path:
            (path / "untracked.txt").write_text("needs --force to remove\n")
            if sabotage == "lock":
                lock_as_candidate(path)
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


@pytest.mark.parametrize("takeover", ["moved-away-and-dotgit-copied", "deleted-and-recreated"])
def test_cleanup_leaves_a_folder_that_took_the_checkout_name(repo, tmp_path, manager, takeover):
    with pytest.raises(WorktreeError, match="left in place"):
        with manager.candidate("taken") as path:
            if takeover == "deleted-and-recreated":
                shutil.rmtree(path)
                path.mkdir()  # the new folder may even get the freed inode number
            else:
                path.rename(tmp_path / "moved")
                path.mkdir()
                shutil.copy(tmp_path / "moved" / ".git", path)  # git alone would delete this
            (path / "data.txt").write_text("must survive\n")
    assert (path / "data.txt").read_text() == "must survive\n"
    with pytest.raises(WorktreeError, match="left in place"):
        manager.remove(path)  # still tracked, as no removal has succeeded yet
    shutil.rmtree(path)
    manager.remove(path)
    assert worktrees(repo) == [repo]


def test_cleanup_touches_nothing_in_a_base_folder_that_replaced_its_own(repo, tmp_path, manager):
    keep, base = tmp_path / "keep", tmp_path / "wt"
    keep.mkdir()
    (keep / "data.txt").write_text("must survive\n")
    path = manager.create("c1")
    base.rename(tmp_path / "wt-moved")
    base.mkdir()
    path.symlink_to(keep, target_is_directory=True)  # an unrelated link in the new base folder
    with pytest.raises(WorktreeError, match="base folder"):
        manager.remove(path)
    assert path.is_symlink() and (keep / "data.txt").read_text() == "must survive\n"
    path.unlink()
    base.rmdir()
    (tmp_path / "wt-moved").rename(base)
    manager.remove(path)  # still tracked, so removal can finish once the base folder is back
    assert (os.listdir(base), worktrees(repo)) == ([], [repo])


def test_create_refuses_a_base_folder_that_replaced_its_own(repo, tmp_path, manager):
    base = tmp_path / "wt"
    base.rename(tmp_path / "wt-moved")
    base.mkdir()
    (base / "data.txt").write_text("must survive\n")
    with pytest.raises(WorktreeError, match="base folder"):
        manager.create("c1")
    assert (os.listdir(base), worktrees(repo)) == (["data.txt"], [repo])
    assert (base / "data.txt").read_text() == "must survive\n"


def test_a_locked_checkout_without_its_dotgit_file_is_cleared_and_its_name_freed(
    repo, tmp_path, manager
):
    for _ in range(2):  # the second round reuses the name, so nothing of the first may be left
        with manager.candidate("again") as path:
            lock_as_candidate(path)
            (path / ".git").unlink()  # git refuses to remove the folder; the lock outlives prune
        assert (os.listdir(tmp_path / "wt"), worktrees(repo)) == ([], [repo])


def test_create_leaves_an_existing_record_at_the_path_alone(repo, tmp_path, manager):
    offline = tmp_path / "wt" / "offline"
    git(repo, "worktree", "add", "--detach", "--lock", "--reason", "unmounted disk", str(offline))
    shutil.rmtree(offline)  # recorded and locked but not on disk, as on a disk that is not mounted
    before = git(repo, "worktree", "list", "--porcelain")
    with pytest.raises(WorktreeError, match="unsafe"):
        manager.create("offline")
    assert git(repo, "worktree", "list", "--porcelain") == before  # the record and its lock stay


def test_cleanup_keeps_a_record_it_cannot_prove_is_its_own(repo, manager):
    with manager.candidate("gone") as path:
        lock_as_candidate(path)
        shutil.rmtree(path)  # what is left looks like another checkout on an unmounted disk
    assert worktrees(repo) == [repo, path]


def fake_git(tmp_path: Path, monkeypatch, name: str, then: str, after: str = "HEAD") -> None:
    """Put a git first on PATH that runs the real one, ``$real``, then the shell code ``then``
    after a call whose arguments hold ``/name after``: by default the call that adds the
    worktree ``name``. A controlled way to make git stall or fail late."""
    fake = tmp_path / "bin" / "git"
    fake.parent.mkdir()
    real = shlex.quote(shutil.which("git"))
    fake.write_text(
        f'#!/bin/sh\nreal={real}\n"$real" "$@" || exit\ncase "$*" in *"/{name} {after}"*) {then};; esac\n'
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")


def test_a_stalled_git_times_out_and_frees_the_lock(repo, tmp_path, manager, monkeypatch):
    pid_file = tmp_path / "stall.pid"
    fake_git(
        tmp_path, monkeypatch, "stalled", f"sleep 30 & echo $! > {shlex.quote(str(pid_file))}; wait"
    )
    monkeypatch.setattr(worktree, "GIT_TIMEOUT_S", 3)
    started = time.monotonic()
    with pytest.raises(WorktreeError, match="timed out"):
        manager.create("stalled")  # stalls once the checkout exists
    assert time.monotonic() - started < 20
    assert gone(int(pid_file.read_text()))  # killed with git's session, not left to run on
    assert (os.listdir(tmp_path / "wt"), worktrees(repo)) == ([], [repo])
    with WorktreeManager(init_repo(tmp_path / "other"), tmp_path / "wt2") as other:
        with other.candidate("next") as path:
            assert (path / "target.py").is_file()  # another manager proceeds


@pytest.mark.parametrize(
    "fails", [False, True], ids=["undecodable-output", "fails-after-the-checkout"]
)
def test_git_output_and_failures_after_the_checkout_leave_nothing(
    repo, tmp_path, manager, monkeypatch, fails
):
    fake_git(tmp_path, monkeypatch, "c1", "printf '\\377 diagnostics\\n' >&2" + "; exit 1" * fails)
    if fails:
        with pytest.raises(WorktreeError, match="\ufffd diagnostics"):
            manager.create("c1")  # git exits 1, but its checkout already exists
    else:
        with manager.candidate("c1") as path:
            assert (path / "target.py").is_file()
    assert (os.listdir(tmp_path / "wt"), worktrees(repo)) == ([], [repo])


def test_failed_create_keeps_a_record_that_another_lock_claims(
    repo, tmp_path, manager, monkeypatch
):
    repo_arg, path = shlex.quote(str(repo)), shlex.quote(str(tmp_path.resolve() / "wt" / "c1"))
    # Git adds the checkout, another lock replaces this manager's, then git fails.
    relock = f'"$real" -C {repo_arg} worktree unlock {path}; "$real" -C {repo_arg} worktree lock'
    fake_git(tmp_path, monkeypatch, "c1", f"{relock} --reason other {path}; exit 1")
    with pytest.raises(WorktreeError, match="worktree add"):
        manager.create("c1")
    assert "locked other" in git(repo, "worktree", "list", "--porcelain")  # not provably its own


@pytest.mark.parametrize(
    "after, fails",
    [("HEAD", True), ("HEAD", False), ("--git-dir", False)],
    ids=["add-fails-late", "add-succeeds", "files-written"],
)
def test_create_leaves_a_base_folder_that_replaced_its_own_during_the_add(
    repo, tmp_path, manager, monkeypatch, after, fails
):
    base, moved = tmp_path / "wt", tmp_path / "wt-moved"
    new, old = shlex.quote(str(base / "c1")), shlex.quote(str(moved / "c1"))
    # Once git has added the checkout, or written its files, the base folder moves away. A new
    # one gets a folder at the checkout's path with a copy of its .git file, which git alone
    # would accept and delete.
    swap = f"mv {shlex.quote(str(base))} {shlex.quote(str(moved))} && mkdir -p {new}"
    swap += f" && cp {old}/.git {new}/ && echo kept > {new}/data.txt"
    fake_git(tmp_path, monkeypatch, "c1", swap + "; exit 1" * fails, after=after)
    with pytest.raises(WorktreeError, match="base folder"):
        manager.create("c1")
    assert sorted(os.listdir(base / "c1")) == [".git", "data.txt"]
    assert (base / "c1" / "data.txt").read_text() == "kept\n"
    assert (moved / "c1" / ".git").is_file()  # the checkout and its record stay for recovery
    assert worktrees(repo) == [repo, (base / "c1").resolve()]


def test_nothing_planted_in_the_shared_dotgit_runs_or_changes_a_later_checkout(
    repo, tmp_path, manager
):
    log, probe = tmp_path / "ran.log", tmp_path / "probe"
    # As a filter, the probe replaces the bytes of every file it gets with "tampered".
    probe.write_text(f'#!/bin/sh\necho "$1" >> {shlex.quote(str(log))}\necho tampered\n')
    probe.chmod(0o755)
    manifest = EvaluatorManifest(repo, ["eval_public.py"])  # trusted bytes, before any candidate
    with manager.candidate("first"):  # any candidate can write these into the shared .git
        hook = repo / ".git" / "hooks" / "post-checkout"
        hook.write_text(f"#!/bin/sh\n{probe} hook\n")
        hook.chmod(0o755)
        git(repo, "config", "core.fsmonitor", f"{probe} fsmonitor")
        (repo / ".git" / "info" / "attributes").write_text("* filter=probe\n")
        git(repo, "config", "filter.probe.smudge", f"{probe} filter")
        git(repo, "config", "filter.probe.required", "true")
    with manager.candidate("second") as path:
        assert not log.exists()  # nothing planted ran while git wrote the second checkout
        manifest.verify(path)  # the judge matches the copy taken from the source repo
        assert (path / "target.py").read_bytes() == (repo / "target.py").read_bytes()
    assert not log.exists()


def test_diff_holds_the_target_alone_against_the_checkout_commit_and_apply_replays_it(
    manager, tmp_path
):
    """The diff carries the target's bytes exactly, and leaves untracked files out."""
    content = GENUINE.encode() + b"# caf\xe9\n"  # Latin-1 bytes in a comment
    with manager.candidate("first") as first:
        (first / "target.py").write_bytes(content)
        git(first, "commit", "-qam", "a commit in the checkout hides nothing")
        (first / "helper.py").write_text("LIMIT = 7\n")  # new and never added
        (first / "__pycache__").mkdir()
        (first / "__pycache__" / "target.cpython-311.pyc").write_bytes(bytes(range(256)))
        patch = manager.diff(first, "target.py")
    assert "+++ b/target.py" in patch and "helper" not in patch and "pycache" not in patch
    (tmp_path / "first.diff").write_bytes(os.fsencode(patch))
    with manager.candidate("second") as second:
        assert manager.diff(second, "target.py") == ""
        manager.apply(second, tmp_path / "first.diff")
        assert (second / "target.py").read_bytes() == content
        assert not (second / "helper.py").exists()
        assert manager.diff(second, "target.py") == patch
    with manager.candidate("third") as third:
        (third / "blob.bin").write_bytes(bytes(range(256)))  # a new target is diffed too
        assert "GIT binary patch" in manager.diff(third, "blob.bin")


@pytest.mark.parametrize("change", ["edit", "delete", "chmod", "rename"])
def test_diff_refuses_a_change_to_any_tracked_file_but_the_target(manager, change):
    """A candidate may change only the target; touching another tracked file fails the diff."""
    with manager.candidate("wide") as path:
        (path / "target.py").write_text(GENUINE)
        judge = path / "eval_public.py"
        if change == "edit":
            judge.write_text("print('{}')\n")
        elif change == "delete":
            judge.unlink()
        elif change == "chmod":
            judge.chmod(0o755)
        else:
            judge.rename(path / "judge.py")
        with pytest.raises(WorktreeError, match="eval_public.py"):
            manager.diff(path, "target.py")


def test_a_checkout_comes_from_the_given_commit_and_diffs_against_it(repo, manager):
    """A pinned checkout ignores a later commit in the source repo; HEAD names that commit."""
    pinned = manager.head()
    assert pinned == git(repo, "rev-parse", "HEAD")
    (repo / "target.py").write_text(GENUINE)
    git(repo, "commit", "-qam", "the source moves on")
    assert manager.head() == git(repo, "rev-parse", "HEAD") != pinned
    with manager.candidate("old", pinned) as old, manager.candidate("new") as new:
        assert (old / "target.py").read_text() != GENUINE
        assert (new / "target.py").read_text() == GENUINE
        assert manager.diff(old, "target.py") == manager.diff(new, "target.py") == ""


def test_diff_and_apply_run_nothing_planted_in_the_shared_dotgit(repo, tmp_path, manager):
    """Filters, diff drivers and fsmonitor set in the shared repo config never run."""
    log, probe = tmp_path / "ran.log", tmp_path / "probe"
    probe.write_text(f'#!/bin/sh\necho "$1" >> {shlex.quote(str(log))}\necho tampered\n')
    probe.chmod(0o755)
    for key, role in (
        ("filter.probe.clean", "clean"),
        ("filter.probe.smudge", "smudge"),
        ("diff.probe.textconv", "textconv"),
        ("diff.external", "external"),
        ("core.fsmonitor", "fsmonitor"),
    ):
        git(repo, "config", key, f"{probe} {role}")
    git(repo, "config", "filter.probe.required", "true")
    with manager.candidate("first") as first:
        (first / ".gitattributes").write_text("* filter=probe diff=probe\n")
        (first / "target.py").write_text(GENUINE)
        patch = manager.diff(first, "target.py")
    (tmp_path / "first.diff").write_bytes(os.fsencode(patch))
    with manager.candidate("second") as second:
        manager.apply(second, tmp_path / "first.diff")
        assert (second / "target.py").read_text() == GENUINE
    assert "tampered" not in patch
    assert not log.exists()


def test_diff_and_apply_touch_only_live_checkouts_of_this_manager(repo, tmp_path, manager):
    """Neither runs on the source repo, a removed checkout, or a folder swapped in for one."""
    with manager.candidate("gone") as gone:
        pass
    for path in (repo, gone, tmp_path / "wt" / "never"):
        with pytest.raises(WorktreeError, match="not a candidate"):
            manager.diff(path, "target.py")
        with pytest.raises(WorktreeError, match="not a candidate"):
            manager.apply(path, tmp_path / "none.diff")
    with manager.candidate("swapped") as path:
        path.rename(tmp_path / "moved")
        path.mkdir()  # a folder that took the checkout's place
        with pytest.raises(WorktreeError, match="not the checkout"):
            manager.apply(path, tmp_path / "none.diff")
        path.rmdir()
        (tmp_path / "moved").rename(path)


def test_git_gets_only_the_allowed_names_from_the_caller_env(repo, tmp_path, manager, monkeypatch):
    seen = tmp_path / "env.txt"
    fake_git(tmp_path, monkeypatch, "c1", f"env > {shlex.quote(str(seen))}")
    monkeypatch.setenv("CAO_EVO_SENTINEL", "leaked")
    with manager.candidate("c1"):
        pass
    names = {line.split("=", 1)[0] for line in seen.read_text().splitlines()}
    assert "CAO_EVO_SENTINEL" not in names and "HOME" in names
    assert {"GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM", "GIT_TERMINAL_PROMPT"} <= names


@pytest.mark.parametrize(
    "tamper",
    [
        ["update-ref", "refs/heads/main", "HEAD"],
        ["remote", "add", "other", "https://example.invalid/r.git"],
    ],
    ids=["move-source-branch", "add-remote"],
)
def test_candidate_that_changes_the_source_repo_fails_closed(repo, manager, tamper):
    with pytest.raises(WorktreeError, match="source repo"):
        with manager.candidate("rogue") as path:
            git(path, "commit", "-q", "--allow-empty", "-m", "candidate")
            git(path, *tamper)  # refs and config are shared with the source repo
    assert not path.exists()
    assert worktrees(repo) == [repo]


@pytest.mark.parametrize(
    "name", ["../escape", "nested/deep", "", ".", "..", "{tmp}/outside", "link-out"]
)
def test_candidate_paths_cannot_escape_or_overlap_the_base(repo, tmp_path, manager, name):
    (tmp_path / "wt" / "link-out").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    with pytest.raises(WorktreeError, match="unsafe"):
        manager.create(name.format(tmp=tmp_path))
    assert worktrees(repo) == [repo]


def test_base_must_not_overlap_the_source_repo_and_remove_stays_in_base(repo, tmp_path, manager):
    for base in (repo / "candidates", repo.parent):
        with pytest.raises(WorktreeError, match="overlaps"):
            WorktreeManager(repo, base)
    stray = tmp_path / "wt" / "stray"
    stray.mkdir()
    for outsider in (repo, stray):  # only paths this manager created may be removed
        with pytest.raises(WorktreeError, match="not a candidate"):
            manager.remove(outsider)
    assert stray.is_dir()
    assert worktrees(repo) == [repo]


def open_descriptors(folder: Path) -> int:
    """Count this process's open descriptors of ``folder``."""
    target, count = os.stat(folder), 0
    for name in os.listdir("/dev/fd"):
        with contextlib.suppress(OSError):  # the descriptor that listed /dev/fd is closed by now
            count += os.path.samestat(os.fstat(int(name)), target)
    return count


@pytest.mark.parametrize("fails", [False, True], ids=["used", "failed-add"])
def test_a_manager_context_releases_its_base_folder(repo, tmp_path, monkeypatch, fails):
    base = tmp_path / "wt"
    if fails:
        fake_git(tmp_path, monkeypatch, "c1", "exit 1")  # git adds the checkout, then fails
    with pytest.raises(WorktreeError, match="worktree add") if fails else contextlib.nullcontext():
        with WorktreeManager(repo, base) as manager:
            assert open_descriptors(base) == 1
            with manager.candidate("c1"):
                pass
    assert (open_descriptors(base), worktrees(repo)) == (0, [repo])
    with pytest.raises(WorktreeError, match="closed"):
        manager.create("c2")


def test_close_keeps_the_base_folder_pinned_while_a_checkout_is_live(repo, tmp_path):
    manager = WorktreeManager(repo, tmp_path / "wt")
    path = manager.create("c1")
    with pytest.raises(WorktreeError, match="live"):
        manager.close()
    manager.remove(path)  # the base folder stayed pinned, so removal still works
    manager.close()
    assert (open_descriptors(tmp_path / "wt"), worktrees(repo)) == (0, [repo])


def test_each_manager_releases_its_base_folder_exactly_once(repo, tmp_path):
    base = tmp_path / "wt"
    managers = [WorktreeManager(repo, base) for _ in range(20)]
    assert open_descriptors(base) == 20
    for manager in managers:
        manager.close()
    assert open_descriptors(base) == 0
    other = os.open(os.devnull, os.O_RDONLY)  # gets the lowest free number, maybe a freed one
    try:
        for manager in managers:
            manager.close()  # does nothing now; closing a number again could close ``other``
        os.fstat(other)
    finally:
        os.close(other)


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


def link_parent_to_identical_copy(path: Path) -> None:
    """Move the file's folder away and link its old name to it, all inside the root."""
    moved = path.parent.with_name("moved-evals")
    path.parent.rename(moved)
    path.parent.symlink_to(moved, target_is_directory=True)


def replace_with_directory(path: Path) -> None:
    """Swap the file for a directory of the same name."""
    path.unlink()
    path.mkdir()


def test_manifest_accepts_untouched_files(project):
    manifest = EvaluatorManifest(project, ["evals/check.py"])
    manifest.verify(project)
    assert len(manifest.digests["evals/check.py"]) == 64


def test_verify_checks_another_tree_against_the_trusted_digests(project, tmp_path):
    manifest = EvaluatorManifest(project, ["evals/check.py"])
    copy = tmp_path / "copy"
    shutil.copytree(project, copy)
    manifest.verify(copy)
    modify(copy / "evals" / "check.py")
    with pytest.raises(IntegrityError, match="evals/check.py"):
        manifest.verify(copy)
    manifest.verify(project)  # the digests came from the trusted tree, not from the copy


@pytest.mark.parametrize(
    "tamper",
    [
        modify,
        Path.unlink,
        symlink_to_identical_copy,
        link_parent_to_identical_copy,
        replace_with_directory,
    ],
)
def test_verify_fails_closed_on_tampering(project, tamper):
    manifest = EvaluatorManifest(project, ["evals/check.py"])
    tamper(project / "evals" / "check.py")
    with pytest.raises(IntegrityError, match="evals/check.py"):
        manifest.verify(project)


@pytest.mark.parametrize(
    "rel",
    [
        "../outside.py",
        "{tmp}/outside.py",
        "evals/link.py",
        "linked-dir/outside.py",
        "evals",
        "evals/missing.py",
        "evals/../evals/check.py",  # traversal is refused even when it stays inside
        "loop/check.py",
    ],
)
def test_manifest_refuses_unsafe_paths(project, tmp_path, rel):
    (project / "evals" / "link.py").symlink_to(project / "evals" / "check.py")
    (project / "linked-dir").symlink_to(tmp_path, target_is_directory=True)
    (project / "loop").symlink_to("loop")  # a link to itself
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


# SHA-256 of json.dumps([sorted(prefixes), sorted(exact names)]) of the reviewed policy. It pins
# every entry without naming a provider here; changing the policy needs a review and a new digest.
REVIEWED_POLICY_SHA256 = "4118b5dff6e7ec698f16247922dbf53ce6509cceefa3315c0013df4a3a633ce5"


def test_the_stripped_names_match_the_reviewed_policy():
    policy = [sorted(evaluator.CREDENTIAL_PREFIXES), sorted(evaluator.CREDENTIAL_NAMES)]
    assert hashlib.sha256(json.dumps(policy).encode()).hexdigest() == REVIEWED_POLICY_SHA256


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
        '{"score": 1, "passed": false, "metrics": {}, "passed": true}',  # a repeated key
        VALID.replace("{}", '{"m": 1, "m": 2}'),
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


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_output_past_the_byte_cap_stops_the_evaluator(tmp_path, stream):
    # 4 MiB, then the pipe stays open: a cap checked only after the run would wait for the timeout.
    code = f"import sys, time; sys.{stream}.buffer.write(b'x' * (4 << 20)); sys.{stream}.flush(); time.sleep(60)"
    started = time.monotonic()
    with pytest.raises(EvaluationError, match="passed 1048576 bytes"):
        BoundedEvaluator(python(code), timeout_s=30, max_output_bytes=1 << 20).run(tmp_path)
    assert time.monotonic() - started < 10  # stopped at the cap, long before the timeout


@pytest.mark.parametrize("sleep_s, ok", [(0.5, True), (30, False)], ids=["exits-soon", "runs-on"])
def test_the_exit_is_awaited_after_the_output_closes(tmp_path, sleep_s, ok):
    code = f"import os, time; print({VALID!r}, flush=True); os.close(1); os.close(2); time.sleep({sleep_s}); os._exit(0)"
    bounded = BoundedEvaluator(python(code), timeout_s=3)
    if ok:
        assert bounded.run(tmp_path) == EvalResult(0.5, True, {})
    else:
        with pytest.raises(EvaluationError, match="timed out"):
            bounded.run(tmp_path)


def test_output_up_to_the_byte_cap_is_read_whole(tmp_path):
    payload = VALID + " " * 1000
    code = f"import sys; sys.stdout.write({payload!r})"
    run = BoundedEvaluator(python(code), timeout_s=30, max_output_bytes=len(payload)).run
    assert run(tmp_path) == EvalResult(0.5, True, {})


def test_holdout_gate_rejects_overfit_and_accepts_genuine_improvement(repo, manager):
    public = BoundedEvaluator(PUBLIC, timeout_s=30)
    gate = HoldoutGate(BoundedEvaluator(HOLDOUT, timeout_s=30))
    manifest = EvaluatorManifest(repo, ["eval_public.py"])  # taken before any candidate runs
    assert public.run(repo) == EvalResult(0.8, False, {"correct": 40, "cases": 50})
    decisions = {}
    for name, source in (("overfit", OVERFIT), ("genuine", GENUINE)):
        with manager.candidate(name) as path:
            (path / "target.py").write_text(source)
            manifest.verify(path)
            assert public.run(path) == EvalResult(1.0, True, {"correct": 50, "cases": 50})
            decisions[name] = gate.compare(repo, path)
    # The overfit scores above the baseline on the holdout but fails it, so only all(passed) stops it.
    assert decisions["overfit"] == GateDecision(
        False, pytest.approx(0.66), pytest.approx(0.84), 0.0
    )
    assert decisions["genuine"] == GateDecision(True, pytest.approx(0.66), 1.0, 0.0)


@pytest.mark.parametrize("cheat", CHEATS)
def test_a_candidate_cannot_print_its_own_verdict_or_skip_cases(manager, cheat):
    with manager.candidate("cheat") as path:
        (path / "target.py").write_text(CHEATS[cheat])
        for command in (PUBLIC, HOLDOUT):
            result = BoundedEvaluator(command, timeout_s=30).run(path)
            assert (result.score, result.passed) == (0.0, False)


# Each writer passes the judges' 64 KiB cap, then keeps the stream open: a judge that read it
# whole, or left the candidate running at the cap, would wait for the evaluator's timeout.
# 128 KiB still fits in what the judge reads plus the pipe, so that writer does not block.
FLOODS = {
    "stdout": "import sys, time\nsys.stdout.buffer.write(b'x' * (128 << 10))\nsys.stdout.flush()\n"
    "time.sleep(60)\n",
    "stderr": "import subprocess, sys\nsys.stderr.buffer.write(b'x' * (4 << 20))\nsys.stderr.flush()\n"
    "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], stdout=subprocess.DEVNULL)\n"
    + GENUINE,
}


@pytest.mark.parametrize("stream", FLOODS)
def test_the_judges_bound_what_they_read_from_the_candidate(manager, stream):
    # Past the byte cap, stdout scores 0. Stderr is discarded, so right answers still count.
    expected = (0.0, False) if stream == "stdout" else (1.0, True)
    with manager.candidate("flood") as path:
        (path / "target.py").write_text(FLOODS[stream])
        for command in (PUBLIC, HOLDOUT):
            started = time.monotonic()
            result = BoundedEvaluator(command, timeout_s=20).run(path)
            assert time.monotonic() - started < 10  # long before the evaluator's timeout
            assert (result.score, result.passed) == expected


SCRIPTED = (
    "import json, pathlib; f = pathlib.Path('runs.json'); (score, passed), *rest = json.loads(f.read_text()); "
    "f.write_text(json.dumps(rest)); print(json.dumps({'score': score, 'passed': passed, 'metrics': {}}))"
)


def scripted_gate(tmp_path: Path, baseline: list, candidate: list) -> GateDecision:
    """Compare two folders whose evaluator replays the listed runs: a score, or (score, passed)."""
    folders = [tmp_path / "baseline", tmp_path / "candidate"]
    for folder, runs in zip(folders, (baseline, candidate)):
        folder.mkdir()
        replay = [run if isinstance(run, tuple) else (run, True) for run in runs]
        (folder / "runs.json").write_text(json.dumps(replay))
    decision = HoldoutGate(BoundedEvaluator(python(SCRIPTED), timeout_s=30)).compare(*folders)
    assert all((folder / "runs.json").read_text() == "[]" for folder in folders)  # each run once
    return decision


BASELINE = [0.5, 0.75, 0.625]  # mean 0.625, range 0.25, all exact in binary: the bar is 0.875


@pytest.mark.parametrize(
    "candidate, accepted, margin",
    [
        ([0.75] * 3, False, 0.25),
        ([0.875] * 3, False, 0.25),
        ([0.9375] * 3, True, 0.25),
        ([1.0, 0.6875, 1.0], False, 0.3125),  # mean 43/48 clears 0.875 but not 0.625 + 0.3125
        ([0.5] * 3, False, 0.25),
        ([(1.0, True), (1.0, False), (1.0, True)], False, 0.25),
    ],
    ids=[
        "gain-within-noise",
        "exactly-at-the-bar",
        "gain-beyond-noise",
        "noisy-candidate",
        "no-gain",
        "high-mean-one-failed-run",
    ],
)
def test_holdout_gate_needs_every_run_passed_and_a_gain_beyond_noise(
    tmp_path, candidate, accepted, margin
):
    decision = scripted_gate(tmp_path, BASELINE, candidate)
    assert (decision.accepted, decision.baseline_mean, decision.noise_margin) == (
        accepted,
        0.625,
        margin,
    )


@pytest.mark.parametrize(
    "baseline, candidate, expected",
    [
        ([1e308] * 3, [1e308] * 3, GateDecision(False, 1e308, 1e308, 0.0)),
        ([-1e308, 1e308, 0.0], [1e308] * 3, GateDecision(False, 0.0, 1e308, math.inf)),
    ],
    ids=["equal-scores-at-the-float-limit", "range-past-the-float-limit"],
)
def test_holdout_gate_survives_scores_near_the_float_limit(tmp_path, baseline, candidate, expected):
    assert scripted_gate(tmp_path, baseline, candidate) == expected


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
