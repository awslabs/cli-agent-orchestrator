"""Tests of the distiller, the review gate and the weekly schedule of the evolution agent.

They drive real git repos, files and the fixture judges; only the agent steps are stubbed.
"""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from distiller import DistillResult, count_changed_code_lines, distill_patch
from evaluator import BoundedEvaluator, HoldoutGate
from integrity import EvaluatorManifest
from test_core import FIXTURE, GENUINE, HOLDOUT, OVERFIT, PUBLIC, git, init_repo

from cao_workflow import ShimHTTPError

BASELINE = (FIXTURE / "target.py").read_text()
# An accepted candidate: the genuine fix, plus an import and a helper that the fix does not need.
WINNER = "import sys\n\n\ndef unused_helper():\n    return sys.maxsize\n\n\n" + GENUINE
# A holdout judge that passes every run, and scores a target that holds "slow" lower.
LENIENT = (
    "import json, pathlib\n"
    "slow = 'slow' in pathlib.Path('target.py').read_text()\n"
    "print(json.dumps({'score': 0.5 if slow else 1.0, 'passed': True, 'metrics': {}}))\n"
)
# A holdout judge that scores its runs in order: the baseline's score range passes the float limit.
COUNTED = (
    "import json, pathlib\n"
    "log = pathlib.Path(__file__).with_suffix('.runs')\n"
    "n = len(log.read_text()) if log.exists() else 0\n"
    "log.write_text('x' * (n + 1))\n"
    "score = [-1e308, 1e308, 0.0, 1e308, 1e308, 1e308][n]\n"
    "print(json.dumps({'score': score, 'passed': True, 'metrics': {}}))\n"
)
# Headers, context, blank lines and no-newline markers, around code lines that start with -- or ++.
DIFF = """\
diff --git a/a.py b/a.py
index 1111111..2222222 100644
--- a/a.py
+++ b/a.py
@@ -1,4 +1,4 @@ def f():
 context
--- removed code that starts with two dashes
+++ added code that starts with two pluses
-
+\t
 more context
\\ No newline at end of file
diff --git a/b.py b/b.py
new file mode 100644
--- /dev/null
+++ b/b.py
@@ -0,0 +1,2 @@
+x = 1
+
diff --git a/c.py b/c.py
--- a/c.py
+++ b/c.py
@@ -3 +3 @@
-old = 1
\\ No newline at end of file
+new = 1
\\ No newline at end of file
"""


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A source repo, as :func:`test_core.init_repo` makes it."""
    return init_repo(tmp_path / "src")


def patch_of(repo: Path, path: Path, files: dict[str, str]) -> Path:
    """Write the diff that new contents of tracked files make in ``repo``, then undo them.

    :param repo: the source repo.
    :param path: the patch file to write.
    :param files: new content by file name.
    :returns: ``path``.
    """
    for name, text in files.items():
        (repo / name).write_text(text)
    path.write_text(git(repo, "diff") + "\n")
    git(repo, "checkout", "--", ".")
    return path


@pytest.fixture
def winner(repo: Path, tmp_path: Path) -> Path:
    """The patch of the accepted candidate, :data:`WINNER`, against the pinned commit."""
    return patch_of(repo, tmp_path / "winner.diff", {"target.py": WINNER})


def snapshot(repo: Path) -> tuple[str, ...]:
    """Read what the kit must leave as it was in ``repo``: refs, HEAD, status, worktrees, target.

    :param repo: the source repo.
    :returns: the parts, as text.
    """
    return (
        git(repo, "show-ref"),
        git(repo, "symbolic-ref", "HEAD"),
        git(repo, "status", "--porcelain", "--ignored"),
        git(repo, "worktree", "list", "--porcelain"),
        (repo / "target.py").read_text(),
    )


def distill(repo, winner, tmp_path, source, *, also=None, holdout=HOLDOUT, cap=400, fail=None):
    """Distil ``winner`` with a stub agent that writes ``source`` to the target.

    :param repo: the source repo.
    :param winner: the accepted candidate's patch.
    :param tmp_path: the test's folder; the checkouts go to its ``wt`` folder.
    :param source: what the agent writes to ``target.py``.
    :param also: other files that the agent writes, by name.
    :param holdout: argv of the holdout judge.
    :param cap: the most changed lines that the distilled diff may have.
    :param fail: an error that the agent step raises instead.
    :returns: the result, and each call of the agent step with the target that it found.
    """
    calls = []

    def agent_step(provider, agent, prompt, **options):
        """Record the call and the target found, then write the distilled files or fail."""
        work = Path(options["working_directory"])
        calls.append((provider, agent, prompt, options, (work / "target.py").read_text()))
        if fail:
            raise fail
        for name, text in {"target.py": source, **(also or {})}.items():
            (work / name).write_text(text)
        return SimpleNamespace(output="removed the helper", replayed=False)

    result = distill_patch(
        repo,
        tmp_path / "wt",
        git(repo, "rev-parse", "HEAD"),
        "target.py",
        winner,
        BoundedEvaluator(PUBLIC, timeout_s=30),
        HoldoutGate(BoundedEvaluator(holdout, timeout_s=30)),
        EvaluatorManifest(repo, ["eval_public.py"]),
        max_changed_lines=cap,
        step_fn=agent_step,
    )
    return result, calls


# --- distiller.py ---------------------------------------------------------------------


def test_count_changed_code_lines_counts_only_code_lines_inside_hunks():
    """Headers, context, blank and no-newline lines never count; code lines that start with -- do."""
    assert count_changed_code_lines(DIFF) == 5
    assert count_changed_code_lines("") == 0


def test_distill_keeps_a_small_target_diff_that_passes_both_judges(repo, winner, tmp_path):
    """The agent's target diff, replayed alone, passes; the repo and the base folder end clean."""
    before = snapshot(repo)
    result, calls = distill(repo, winner, tmp_path, GENUINE)
    assert (result.passed_holdout, result.within_cap, result.changed_lines) == (True, True, 9)
    assert result.changed_lines == count_changed_code_lines(result.distilled_diff)
    assert "+def is_prime(n):" in result.distilled_diff
    assert "unused_helper" not in result.distilled_diff
    assert "every holdout run passed" in result.notes
    [(provider, agent, prompt, options, found)] = calls
    assert (provider, agent, found) == ("claude_code", "developer", WINNER)
    assert options == {
        "recovery": "manual",
        "step_id": "distill_patch",
        "timeout": 900,
        "working_directory": str((tmp_path / "wt" / "distill").resolve()),
    }
    assert "target.py" in prompt and "400" in prompt
    assert snapshot(repo) == before
    assert list((tmp_path / "wt").iterdir()) == []


@pytest.mark.parametrize("cap, within", [(8, False), (9, True)])
def test_distill_flags_a_diff_over_the_cap_and_still_judges_it(repo, winner, tmp_path, cap, within):
    """``within_cap`` compares the changed lines with the cap; the judges run either way."""
    result, _ = distill(repo, winner, tmp_path, GENUINE, cap=cap)
    assert (result.changed_lines, result.within_cap, result.passed_holdout) == (9, within, True)


def test_distill_fails_a_diff_that_fails_a_holdout_run_with_a_higher_mean(repo, winner, tmp_path):
    """The overfit diff passes the public judge and beats the baseline mean, but fails holdout runs."""
    result, _ = distill(repo, winner, tmp_path, OVERFIT)
    assert result.distilled_diff and result.passed_holdout is False
    assert "0.66 -> 0.84" in result.notes and "a holdout run failed" in result.notes


@pytest.mark.parametrize(
    "source, passed", [(GENUINE + "# slow\n", False), (GENUINE, True)], ids=["lower", "same"]
)
def test_distill_fails_a_holdout_mean_that_falls_by_more_than_noise(
    repo, winner, tmp_path, source, passed
):
    """With every holdout run passed, a mean below the baseline's by more than noise fails."""
    judge = tmp_path / "lenient.py"
    judge.write_text(LENIENT)
    result, _ = distill(repo, winner, tmp_path, source, holdout=[sys.executable, "-I", str(judge)])
    assert result.passed_holdout is passed


def test_distill_fails_when_the_holdout_noise_is_unbounded(repo, winner, tmp_path):
    """A score range past the float limit makes the noise infinite, and then nothing passes."""
    judge = tmp_path / "counted.py"
    judge.write_text(COUNTED)
    result, _ = distill(repo, winner, tmp_path, GENUINE, holdout=[sys.executable, "-I", str(judge)])
    assert result.passed_holdout is False and "noise inf" in result.notes


@pytest.mark.parametrize(
    "source, also, why",
    [
        (GENUINE, {"eval_public.py": "print('forged')\n"}, "tracked files other than target.py"),
        (BASELINE, {}, "no change to target.py"),
    ],
    ids=["judge-change", "no-change"],
)
def test_distill_fails_closed_on_another_tracked_change_or_no_target_change(
    repo, winner, tmp_path, source, also, why
):
    """A change beside the target, or no target change, leaves no diff and fails, repo untouched."""
    before = snapshot(repo)
    result, _ = distill(repo, winner, tmp_path, source, also=also)
    assert result == DistillResult("", 0, False, False, result.notes)
    assert why in result.notes
    assert snapshot(repo) == before


def test_distill_lets_a_halt_from_cao_through(repo, winner, tmp_path):
    """A 409 from the agent step propagates for CAO to resolve, and no checkout stays."""
    halt = ShimHTTPError(409, '{"detail": {"kind": "decision_required"}}')
    with pytest.raises(ShimHTTPError) as raised:
        distill(repo, winner, tmp_path, GENUINE, fail=halt)
    assert raised.value is halt
    assert list((tmp_path / "wt").iterdir()) == []
