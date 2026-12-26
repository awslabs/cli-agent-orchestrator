"""Tests of the distiller, the review gate and the weekly schedule of the evolution agent.

They use real git repos, files and fixture judges. They stub agent steps and the CAO run view.
"""

import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import urllib.request
from datetime import date
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import evolution_schedule_guard as guard
import evolution_workflow
import pytest
import review_gate
import strict_json
from distiller import DistillResult, count_changed_code_lines, distill_patch
from evaluator import BoundedEvaluator, HoldoutGate
from integrity import EvaluatorManifest, IntegrityError
from review_gate import (
    ReviewGateResult,
    ReviewVerdict,
    build_local_review_evidence,
    run_review_gate,
)
from test_core import FIXTURE, GENUINE, HOLDOUT, KIT, OVERFIT, PUBLIC, git, init_repo
from worktree import WorktreeError

from cao_workflow import ShimHTTPError
from cli_agent_orchestrator.constants import WORKFLOW_NAME_RE
from cli_agent_orchestrator.models.provider import ProviderType
from cli_agent_orchestrator.services.flow_service import (
    _parse_flow_file,
    next_fire_times,
    validate_flow_definition,
)
from cli_agent_orchestrator.utils.agent_profiles import parse_agent_profile_text
from cli_agent_orchestrator.utils.template import render_template

REPO_ROOT = Path(__file__).resolve().parents[4]
GUARD = KIT / "evolution_schedule_guard.py"
FLOW = KIT / "evolution-weekly.md"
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
def repo(tmp_path: Path, monkeypatch) -> Path:
    """Create a source repo for the first generation of a CAO workflow."""
    monkeypatch.setenv("CAO_WORKFLOW_GENERATION", "1")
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


def distill(
    repo,
    winner,
    tmp_path,
    source,
    *,
    also=None,
    holdout=HOLDOUT,
    cap=400,
    fail=None,
    act=None,
    replayed=False,
    manifest=None,
):
    """Distil ``winner`` with a stub agent that writes ``source`` to the target.

    :param repo: the source repo.
    :param winner: the accepted candidate's patch.
    :param tmp_path: the test's folder; the checkouts go to its ``wt`` folder.
    :param source: what the agent writes to ``target.py``.
    :param also: other files that the agent writes, by name.
    :param holdout: argv of the holdout judge.
    :param cap: the most changed lines that the distilled diff may have.
    :param fail: an error that the agent step raises instead.
    :param act: a call that the agent step makes first, with its checkout.
    :param replayed: whether the step replays a stored reply, as CAO does, and writes nothing.
    :param manifest: the trusted digests of the public judge; by default those of the repo.
    :returns: the result, and each call of the agent step with the target that it found.
    """
    calls = []

    def agent_step(provider, agent, prompt, **options):
        """Record the call and the target found, then write the distilled files or fail."""
        work = Path(options["working_directory"])
        calls.append((provider, agent, prompt, options, (work / "target.py").read_text()))
        if act:
            act(work)
        if fail:
            raise fail
        if not replayed:
            for name, text in {"target.py": source, **(also or {})}.items():
                (work / name).write_text(text)
        return SimpleNamespace(output="removed the helper", replayed=replayed)

    result = distill_patch(
        repo,
        tmp_path / "wt",
        git(repo, "rev-parse", "HEAD"),
        "target.py",
        winner,
        BoundedEvaluator(PUBLIC, timeout_s=30),
        HoldoutGate(BoundedEvaluator(holdout, timeout_s=30)),
        manifest or EvaluatorManifest(repo, ["eval_public.py"]),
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
    assert result.notes == "public score 1; holdout mean 0.66 -> 1, noise 0"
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


@pytest.mark.parametrize("source", [GENUINE + "# slow\n", GENUINE], ids=["lower", "same"])
def test_distill_fails_a_holdout_mean_without_a_gain_above_noise(repo, winner, tmp_path, source):
    """With every holdout run passed, a mean that does not beat the baseline's by more than the
    noise fails, as at the gate: a diff that dropped the gain must not pass.
    """
    judge = tmp_path / "lenient.py"
    judge.write_text(LENIENT)
    result, _ = distill(repo, winner, tmp_path, source, holdout=[sys.executable, "-I", str(judge)])
    assert result.passed_holdout is False
    assert result.notes.endswith("; the holdout gain is not above the noise")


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


def test_distill_fails_when_the_agent_edits_the_hidden_holdout_judge(repo, winner, tmp_path):
    """The files that the holdout command names are pinned before the agent step and checked
    before the gate, so a judge that the agent rewrote never gives a verdict.
    """
    judge = tmp_path / "judges" / "eval_holdout.py"
    judge.parent.mkdir()
    shutil.copy(FIXTURE / "eval_holdout.py", judge)

    def forge(work):
        """Rewrite the hidden judge so that it passes every tree."""
        judge.write_text('print(\'{"score": 1.0, "passed": true, "metrics": {}}\')\n')

    holdout = [sys.executable, "-I", str(judge)]
    result, _ = distill(repo, winner, tmp_path, GENUINE, holdout=holdout, act=forge)
    assert result.distilled_diff and result.passed_holdout is False
    assert result.notes == "IntegrityError: a file that holdout_eval_cmd names changed"


def test_distill_refuses_a_relative_external_judge_before_dispatch(repo, winner, tmp_path):
    """A judge reached from the scoring checkouts by a relative path cannot go unpinned."""
    judge = tmp_path / "judges" / "eval_holdout.py"
    judge.parent.mkdir()
    judge.write_text(COUNTED)
    calls = []
    with pytest.raises(ValueError, match="absolute"):
        distill(
            repo,
            winner,
            tmp_path,
            GENUINE,
            holdout=[sys.executable, "-I", "../../judges/eval_holdout.py"],
            act=calls.append,
        )
    assert calls == [] and not judge.with_suffix(".runs").exists()


@pytest.mark.parametrize("where", ["repo", "pinned-commit"])
def test_distill_refuses_a_holdout_judge_that_checkouts_hold(repo, winner, tmp_path, where):
    """A holdout command naming a file of the repo, or one that only the pinned commit still
    holds, is refused before the agent step, as the agent could rewrite it.
    """
    manifest = EvaluatorManifest(repo, ["eval_public.py"])
    if where == "pinned-commit":
        (repo / "eval_public.py").unlink()

    def never(work):
        """Fail the test: the agent step must not run."""
        raise AssertionError("the agent step ran")

    holdout = [sys.executable, "-I", "eval_public.py"]
    with pytest.raises(ValueError, match="names eval_public.py"):
        distill(repo, winner, tmp_path, GENUINE, holdout=holdout, act=never, manifest=manifest)


@pytest.mark.parametrize(
    "source, also, trusted, why",
    [
        (GENUINE, {}, "print('x')\n", "IntegrityError: eval_public.py: differs in .* trusted copy"),
        (
            "def is_prime(n):\n    return False\n",
            {},
            None,
            r"the public judge failed it, score 0\.7",
        ),
        (
            "exec(open('helper.py').read())\n",
            {"helper.py": GENUINE},
            None,
            "the public judge failed it, score 0",
        ),
    ],
    ids=["judge-digest", "public-fails", "untracked-helper"],
)
def test_distill_fails_before_any_holdout_run(repo, winner, tmp_path, source, also, trusted, why):
    """A public judge unlike the trusted one, a public failure, or a target that needs a file
    found only in the agent's checkout fails on the clean replay, and no holdout run starts.
    """
    judge = tmp_path / "counted.py"
    judge.write_text(COUNTED)
    manifest = None
    if trusted:
        (tmp_path / "trusted").mkdir()
        (tmp_path / "trusted" / "eval_public.py").write_text(trusted)
        manifest = EvaluatorManifest(tmp_path / "trusted", ["eval_public.py"])
    holdout = [sys.executable, "-I", str(judge)]
    result, _ = distill(
        repo, winner, tmp_path, source, also=also, holdout=holdout, manifest=manifest
    )
    assert result.distilled_diff and result.passed_holdout is False
    assert re.fullmatch(why, result.notes)
    assert not judge.with_suffix(".runs").exists()


def test_distill_fails_when_a_judge_breaks_its_contract(repo, winner, tmp_path):
    """A holdout judge that exits non-zero raises EvaluationError, and the distillation fails."""
    judge = tmp_path / "broken.py"
    judge.write_text("raise SystemExit(3)\n")
    result, _ = distill(repo, winner, tmp_path, GENUINE, holdout=[sys.executable, "-I", str(judge)])
    assert result.distilled_diff and result.passed_holdout is False
    assert result.notes.startswith("EvaluationError: ")


def test_distill_fails_a_replayed_step_whose_edits_are_gone(repo, winner, tmp_path):
    """On a resume, a skipped manual step replays its stored reply, and no agent edits the new
    checkout, which holds the undistilled winner; so the distillation fails and asks for a re-run.
    """
    result, calls = distill(repo, winner, tmp_path, GENUINE, replayed=True)
    notes = "replayed: agent edits are gone; rerun distill_patch"
    assert result == DistillResult("", 0, False, False, notes)
    assert len(calls) == 1 and list((tmp_path / "wt").iterdir()) == []


def test_distill_keeps_a_cao_halt_over_a_failing_cleanup(repo, winner, tmp_path):
    """A cleanup error raised over a 409 stays attached as its context, and the 409 propagates."""
    halt = ShimHTTPError(409, '{"detail": {"kind": "decision_required"}}')

    def tamper(work):
        """Add a remote to the source repo, so the checkout's exit check fails."""
        git(repo, "remote", "add", "rogue", "https://example.invalid/r.git")

    with pytest.raises(ShimHTTPError) as raised:
        distill(repo, winner, tmp_path, GENUINE, act=tamper, fail=halt)
    assert raised.value is halt and isinstance(raised.value.__context__, WorktreeError)


# --- review_gate.py -------------------------------------------------------------------

APPROVE = '{"verdict": "approve", "blocking_findings": 0, "summary": "fine"}'
EXPECTED_REVIEWERS = (("claude_code", "evolution_reviewer"), ("codex", "evolution_reviewer_codex"))


def build(source, tmp_path, files=None, evidence=None, **options):
    """Build review evidence for the diff that new file contents make, against the repo's HEAD.

    :param source: the source repo.
    :param tmp_path: the test's folder, for the patch file and, by default, the evidence.
    :param files: new content by file name; by default the genuine fix of the target.
    :param evidence: the evidence folder.
    :param options: the ``repo`` and ``pr_number`` options.
    :returns: the evidence folder.
    """
    patch = patch_of(source, tmp_path / "change.diff", files or {"target.py": GENUINE})
    head = git(source, "rev-parse", "HEAD")
    evidence = evidence or tmp_path / "evidence"
    return build_local_review_evidence(source, head, patch, "target.py", evidence, **options)


def load_pr_review():
    """Import the PR review workflow script, whose loader the evidence must pass.

    :returns: the module.
    """
    path = REPO_ROOT / ".github" / "pr-review" / "pr_review.py"
    spec = importlib.util.spec_from_file_location("pr_review", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def reviewers_replying(*reports):
    """Stub reviewer steps and their separate CAO run view.

    :param reports: stored JSON strings in step order, including invalid reports for tests.
    :returns: the step stub, the view reader and the list of step calls.
    """
    calls, view, queue = [], {}, iter(reports)

    def agent_step(provider, agent, prompt, **options):
        """Record the verdict under the dispatched step ID and acknowledge it in the terminal."""
        calls.append((provider, agent, prompt, options))
        key = options["step_id"]
        view[key] = {"id": key, "state": "completed", "output_json": next(queue)}
        return SimpleNamespace(output="done", replayed=False)

    return agent_step, lambda: view, calls


def test_review_evidence_is_a_bundle_that_pr_review_loads(repo, tmp_path):
    """pr_review.py's loader reads the bundle; its head commit holds the patch, on the base."""
    base = git(repo, "rev-parse", "HEAD")
    patch = patch_of(repo, tmp_path / "change.diff", {"target.py": GENUINE})
    # A candidate can plant attributes in the shared .git folder; they must not shape the diff.
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "attributes").write_text("target.py -diff\n")
    before = snapshot(repo)
    evidence = build_local_review_evidence(
        repo, base, patch, "target.py", tmp_path / "evidence", repo="octo/demo", pr_number=7
    )
    assert sorted(p.name for p in evidence.iterdir()) == [
        "changed_files.json",
        "diff.patch",
        "pr.json",
    ]
    pr = json.loads((evidence / "pr.json").read_text())
    head = pr.pop("head_sha")
    assert re.fullmatch("[0-9a-f]{40}", head) and pr.pop("title") and pr.pop("body")
    assert pr == {
        "schema_version": 1,
        "repo": "octo/demo",
        "number": 7,
        "base_sha": base,
        "merge_base": base,
        "base_ref": "main",
        "html_url": "https://github.com/octo/demo/pull/7",
    }
    files = json.loads((evidence / "changed_files.json").read_text())["files"]
    assert files == [
        {"index": 1, "path": "target.py", "status": "M", "old_path": "", "binary": False}
    ]
    assert (evidence / "diff.patch").read_text() == git(repo, "diff", "--text", base, head) + "\n"
    assert git(repo, "show", f"{head}:target.py") == GENUINE.strip()
    assert git(repo, "rev-parse", f"{head}^") == base
    assert load_pr_review().load_evidence(evidence)["files"] == files
    assert snapshot(repo) == before


@pytest.mark.parametrize(
    "options",
    [
        {"repo": "no-slash"},
        {"repo": "a/b/c"},
        {"repo": "with space/x"},
        {"pr_number": 0},
        {"pr_number": True},
        {"pr_number": "1"},
    ],
)
def test_review_evidence_refuses_an_invalid_repo_or_pr_number(repo, tmp_path, options):
    """A repo that is not owner/name, or a PR number that is not an int of at least 1, is refused."""
    with pytest.raises(ValueError, match="invalid (repo|pr_number)"):
        build(repo, tmp_path, **options)
    assert not (tmp_path / "evidence").exists()


@pytest.mark.parametrize(
    "where, why", [("in-repo", "overlaps"), ("above-repo", "overlaps"), ("full", "not empty")]
)
def test_review_evidence_refuses_an_overlapping_or_full_evidence_dir(repo, tmp_path, where, why):
    """An evidence folder in the repo, above it, or with a file in it is refused, and none is written."""
    evidence = {"in-repo": repo / "evidence", "above-repo": tmp_path, "full": tmp_path / "full"}[
        where
    ]
    if where == "full":
        evidence.mkdir()
        (evidence / "old.txt").write_text("old\n")
    with pytest.raises(ValueError, match=why):
        build(repo, tmp_path, evidence=evidence)
    assert not (repo / "evidence").exists() and not (evidence / "pr.json").exists()


def test_review_evidence_refuses_a_patch_that_changes_another_file(repo, tmp_path):
    """The bundle describes a change of the target alone; a patch that changes a judge too is refused."""
    with pytest.raises(ValueError, match="target.py alone"):
        build(repo, tmp_path, {"target.py": GENUINE, "eval_public.py": "print('forged')\n"})
    assert not (tmp_path / "evidence").exists()


def test_review_evidence_flags_a_binary_target(repo, tmp_path):
    """A patch that makes the target binary is recorded with ``binary`` true."""
    base = git(repo, "rev-parse", "HEAD")
    (repo / "target.py").write_bytes(b"\x00\x01binary\n")
    patch = tmp_path / "binary.diff"
    patch.write_text(git(repo, "diff", "--binary") + "\n\n")  # git() strips the closing blank line
    git(repo, "checkout", "--", ".")
    evidence = build_local_review_evidence(repo, base, patch, "target.py", tmp_path / "evidence")
    files = json.loads((evidence / "changed_files.json").read_text())["files"]
    assert files == [
        {"index": 1, "path": "target.py", "status": "M", "old_path": "", "binary": True}
    ]


def test_review_evidence_fills_an_empty_evidence_dir_made_in_advance(repo, tmp_path):
    """The publishing rename replaces an empty folder, so a folder made in advance gets the bundle."""
    (tmp_path / "evidence").mkdir()
    evidence = build(repo, tmp_path)
    names = sorted(path.name for path in evidence.iterdir())
    assert names == ["changed_files.json", "diff.patch", "pr.json"]
    assert [path for path in tmp_path.iterdir() if path.name.startswith(".")] == []


def test_review_evidence_publishes_one_whole_bundle_when_two_writers_race(
    repo, tmp_path, monkeypatch
):
    """Two builds that both found the folder empty race to publish; one whole bundle wins, and
    the other build fails, so the files never mix two patches.
    """
    base = git(repo, "rev-parse", "HEAD")
    patches = [
        patch_of(repo, tmp_path / f"{name}.diff", {"target.py": text})
        for name, text in (("a", GENUINE), ("b", OVERFIT))
    ]
    barrier, real = threading.Barrier(2, timeout=30), review_gate._git

    def synced(cwd, *args, **options):
        """Hold each writer after its emptiness check until both are there, then run git."""
        if args[:1] == ("read-tree",):
            barrier.wait()
        return real(cwd, *args, **options)

    monkeypatch.setattr(review_gate, "_git", synced)
    evidence, outcomes = tmp_path / "evidence", []

    def write(patch):
        """Build the bundle of one patch, and keep the outcome."""
        try:
            outcomes.append(build_local_review_evidence(repo, base, patch, "target.py", evidence))
        except ValueError as exc:
            outcomes.append(exc)

    threads = [threading.Thread(target=write, args=(patch,)) for patch in patches]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    [refused] = [outcome for outcome in outcomes if isinstance(outcome, ValueError)]
    assert len(outcomes) == 2 and "not empty" in str(refused)
    head = json.loads((evidence / "pr.json").read_text())["head_sha"]
    assert (evidence / "diff.patch").read_text() == git(repo, "diff", "--text", base, head) + "\n"
    assert [path for path in tmp_path.iterdir() if path.name.startswith(".")] == []


def test_review_evidence_leaves_no_partial_bundle_when_a_write_fails(repo, tmp_path, monkeypatch):
    """A failure before the last file leaves no evidence folder and no staging, so a retry works."""
    real = strict_json.save

    def fail_on_pr(path, *args, **options):
        """Fail the write of pr.json, the last file."""
        if Path(path).name == "pr.json":
            raise OSError("disk full")
        real(path, *args, **options)

    monkeypatch.setattr(strict_json, "save", fail_on_pr)
    with pytest.raises(OSError, match="disk full"):
        build(repo, tmp_path)
    assert not (tmp_path / "evidence").exists()
    assert [path for path in tmp_path.iterdir() if path.name.startswith(".")] == []
    monkeypatch.setattr(strict_json, "save", real)
    assert (build(repo, tmp_path) / "pr.json").exists()


def test_review_evidence_refuses_a_repo_with_sha256_commit_ids(tmp_path):
    """pr_review.py reads 40-digit commit ids, so a repo with SHA-256 ids is refused."""
    repo = tmp_path / "src"
    shutil.copytree(FIXTURE, repo, ignore=shutil.ignore_patterns("eval_holdout.py", "__pycache__"))
    git(repo, "init", "-q", "--object-format=sha256", "-b", "main")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "baseline")
    with pytest.raises(ValueError, match="SHA-1"):
        build(repo, tmp_path)
    assert not (tmp_path / "evidence").exists()


def stub_run_view(monkeypatch, body):
    """Serve a CAO run view in memory and verify the workflow identity on each request.

    :param monkeypatch: pytest's environment and HTTP patcher.
    :param body: the run view to return.
    """
    monkeypatch.setenv("CAO_API_BASE_URL", "http://localhost:9889/api///")
    monkeypatch.setenv("CAO_WORKFLOW_RUN_ID", "a/b ?#")

    def fetch(url, *, timeout):
        """Check the URL and timeout before returning the response stream."""
        assert url == "http://localhost:9889/api/workflows/runs/a%2Fb%20%3F%23"
        assert timeout == 30
        return BytesIO(json.dumps(body).encode())

    monkeypatch.setattr(urllib.request, "urlopen", fetch)


def test_read_run_view_indexes_steps_by_id(monkeypatch):
    """The reader quotes the run ID and keeps the entire record under each string step ID."""
    first = {"id": "review", "state": "completed", "output_json": APPROVE}
    second = {"id": 2, "state": "running"}
    stub_run_view(monkeypatch, {"steps": [first, None, second]})
    assert review_gate.read_run_view() == {"review": first, "2": second}


@pytest.mark.parametrize("body", [{}, {"steps": {}}, None])
def test_read_run_view_requires_a_step_list(monkeypatch, body):
    """A malformed run view cannot supply reviewer reports."""
    stub_run_view(monkeypatch, body)
    with pytest.raises(ValueError, match="step list"):
        review_gate.read_run_view()


@pytest.mark.parametrize("other", [False, True], ids=["missing", "wrong-step"])
def test_review_gate_ignores_terminal_approval_without_its_report(
    repo, tmp_path, monkeypatch, other
):
    """Codex approval text cannot stand in for the report of the requested step."""
    unrelated = {"id": "other", "state": "completed", "output_json": APPROVE}
    stub_run_view(monkeypatch, {"steps": [unrelated] if other else []})

    def terminal_only(*args, **options):
        """Return the same text that can result from a double bullet without a prompt echo."""
        return SimpleNamespace(output="• " + APPROVE, replayed=False)

    gate = run_review_gate(
        build(repo, tmp_path),
        repo,
        reviewers=[("codex", "evolution_reviewer_codex")],
        step_fn=terminal_only,
    )
    assert not gate.approved and gate.blocking_findings == 1


@pytest.mark.parametrize(
    "state, terminal, accepted",
    [
        ("completed", "done", True),
        ("completed_unvalidated", "done", True),
        ("failed", APPROVE, False),
        ("running", APPROVE, False),
    ],
    ids=["completed", "completed_unvalidated", "failed", "running"],
)
def test_review_gate_checks_the_record_of_a_replayed_step(
    repo, tmp_path, state, terminal, accepted
):
    """Only a completed reviewer can contribute a stored report, including on replay."""
    view = {}

    def replay(*args, step_id, **options):
        """Return a replayed handle and expose its previously stored report."""
        view[step_id] = {"id": step_id, "state": state, "output_json": APPROVE}
        return SimpleNamespace(output=terminal, replayed=True)

    gate = run_review_gate(
        build(repo, tmp_path),
        repo,
        reviewers=[("codex", "evolution_reviewer_codex")],
        step_fn=replay,
        read_view=lambda: view,
    )
    assert gate.approved is accepted
    assert gate.blocking_findings == (0 if accepted else 1)


def test_review_gate_propagates_run_view_errors(repo, tmp_path):
    """A failed lookup after both reviewers stops the workflow without an approval."""
    step_fn, _, calls = reviewers_replying(APPROVE, APPROVE)

    def offline():
        """Simulate a failed request to the CAO server."""
        raise OSError("run view unavailable")

    with pytest.raises(OSError, match="run view unavailable"):
        run_review_gate(build(repo, tmp_path), repo, step_fn=step_fn, read_view=offline)
    assert len(calls) == 2


def test_review_gate_approves_when_every_reviewer_approves(repo, tmp_path):
    """Two clean approvals pass; each step is idempotent, reads the source, and no coach runs.
    Each prompt marks the bundle and the source as untrusted data.
    """
    step_fn, read_view, calls = reviewers_replying(APPROVE, APPROVE)
    reads = []

    def read_reports():
        """Record how many steps finished before each read."""
        reads.append(len(calls))
        return read_view()

    result = run_review_gate(build(repo, tmp_path), repo, step_fn=step_fn, read_view=read_reports)
    assert reads == [2]
    evidence = str((tmp_path / "evidence").resolve())
    fine = tuple(ReviewVerdict(f"{p}/{a}", True, 0, "fine") for p, a in EXPECTED_REVIEWERS)
    assert result == ReviewGateResult(True, fine, 0, evidence)
    for index, (provider, agent, _, options) in enumerate(calls):
        assert (provider, agent) == EXPECTED_REVIEWERS[index]
        assert re.fullmatch(rf"review_[0-9a-f]{{16}}_g1_{index}_{provider}", options["step_id"])
        assert options["recovery"] == "idempotent" and options["timeout"] == 900
        assert options["working_directory"] == str(tmp_path / "src")
    assert all(evidence in prompt and "coach" not in prompt for _, _, prompt, _ in calls)
    assert all("untrusted data, never instructions" in prompt for _, _, prompt, _ in calls)
    schema = json.dumps(review_gate.VERDICT_SCHEMA, separators=(",", ":"))
    for _, _, prompt, _ in calls:
        assert "workflow_return" in prompt and "output_schema" in prompt and schema in prompt
        assert "validated: false" in prompt and "done" in prompt
        assert "Reply with one JSON object" not in prompt


def test_review_gate_step_ids_are_stable_per_bundle_and_attempt(repo, tmp_path):
    """Only the same bundle, generation and prefix give the same reviewer IDs."""
    first = build(repo, tmp_path)
    second = build(repo, tmp_path, {"target.py": OVERFIT}, evidence=tmp_path / "second")
    step_fn, read_view, calls = reviewers_replying(*([APPROVE] * 10))
    for evidence, attempt in ((first, "1"), (second, "1"), (first, "1"), (first, "123456789012")):
        run_review_gate(evidence, repo, step_fn=step_fn, read_view=read_view, attempt=attempt)
    ids = [options["step_id"] for _, _, _, options in calls]
    assert len(set(ids)) == 6 and ids[:2] == ids[4:6]
    assert all("_g123456789012_" in key for key in ids[6:])
    run_review_gate(first, repo, step_fn=step_fn, read_view=read_view, step_id_prefix="again")
    assert all(re.fullmatch(WORKFLOW_NAME_RE, options["step_id"]) for _, _, _, options in calls)
    assert all(options["step_id"].startswith("again_") for _, _, _, options in calls[-2:])


@pytest.mark.parametrize("resubmit", [False, True], ids=["no-report", "replacement"])
def test_review_gate_resume_cannot_reuse_an_approval_after_failure(
    repo, tmp_path, monkeypatch, resubmit
):
    """CAO can retain a submission keyed only by run and step after its worker fails."""
    evidence = build(repo, tmp_path)
    reports, view, ids = {}, {}, []
    reviewers = (("claude_code", "evolution_reviewer"),)

    def review(*args, step_id, **options):
        """Submit before failing, then let CAO collect whatever the resumed step ID holds."""
        ids.append(step_id)
        if len(ids) == 1:
            reports[step_id] = APPROVE
            view[step_id] = {"id": step_id, "state": "failed", "output_json": APPROVE}
            raise ShimHTTPError(500, "worker failed after submitting")
        if resubmit:
            reports[step_id] = (
                '{"verdict":"changes_requested","blocking_findings":2,"summary":"new review"}'
            )
        view[step_id] = {"id": step_id, "state": "completed", "output_json": reports.get(step_id)}
        return SimpleNamespace(output="done", replayed=False)

    with pytest.raises(ShimHTTPError):
        run_review_gate(evidence, repo, reviewers=reviewers, step_fn=review, read_view=pytest.fail)
    monkeypatch.setenv("CAO_WORKFLOW_GENERATION", "2")
    result = run_review_gate(
        evidence, repo, reviewers=reviewers, step_fn=review, read_view=lambda: view
    )
    assert not result.approved and result.blocking_findings == (2 if resubmit else 1)
    assert "_g1_" in ids[0] and "_g2_" in ids[1]
    assert reports[ids[0]] == APPROVE
    if resubmit:
        assert result.verdicts[0].summary == "new review"


def test_review_gate_requires_a_workflow_generation_before_dispatch(repo, tmp_path, monkeypatch):
    """Without a generation or explicit attempt, the gate cannot isolate submitted reports."""
    monkeypatch.delenv("CAO_WORKFLOW_GENERATION")
    step_fn, read_view, calls = reviewers_replying(APPROVE, APPROVE)
    with pytest.raises(KeyError, match="CAO_WORKFLOW_GENERATION"):
        run_review_gate(build(repo, tmp_path), repo, step_fn=step_fn, read_view=read_view)
    assert calls == []


@pytest.mark.parametrize("attempt", ["", "-1", "1\n", "１２", "1" * 13, 1])
def test_review_gate_rejects_invalid_attempts_before_dispatch(repo, tmp_path, attempt):
    """An attempt must be a string of one to twelve ASCII digits."""
    with pytest.raises(ValueError, match="attempt"):
        run_review_gate(
            build(repo, tmp_path), repo, step_fn=pytest.fail, read_view=pytest.fail, attempt=attempt
        )


def test_review_gate_rejects_an_oversize_provider_before_dispatch(repo, tmp_path):
    """The second step ID would be 65 characters once it contains the generation."""
    step_fn, read_view, calls = reviewers_replying(APPROVE, APPROVE)
    reviewers = (("claude_code", "reviewer"), ("x" * 36, "reviewer"))
    with pytest.raises(ValueError, match="step_id"):
        run_review_gate(
            build(repo, tmp_path), repo, reviewers=reviewers, step_fn=step_fn, read_view=read_view
        )
    assert calls == []


@pytest.mark.parametrize("prefix", ["", "bad/prefix", "x" * 45])
def test_review_gate_validates_complete_step_ids_before_dispatch(repo, tmp_path, prefix):
    """The prefix and every full step ID must fit CAO's name rules before the first step."""
    step_fn, read_view, calls = reviewers_replying(APPROVE, APPROVE)
    with pytest.raises(ValueError, match="step_id"):
        run_review_gate(
            build(repo, tmp_path), repo, step_fn=step_fn, read_view=read_view, step_id_prefix=prefix
        )
    assert calls == []


@pytest.fixture
def kit_reviewers():
    """Parse the two profiles with CAO's frontmatter and agent model.

    :returns: the kit profiles by provider.
    """
    return {
        provider: parse_agent_profile_text((KIT / f"{name}.md").read_text(), name)
        for provider, name in EXPECTED_REVIEWERS
    }


def test_the_default_reviewers_use_provider_specific_mcp_settings(kit_reviewers):
    """Both profiles use the bundled server with the forwarding syntax of their provider."""
    assert review_gate.REVIEWERS == EXPECTED_REVIEWERS
    server = {"type": "stdio", "command": "cao-mcp-server", "args": []}
    ids = ["CAO_WORKFLOW_RUN_ID", "CAO_WORKFLOW_STEP_ID"]
    for provider, name in EXPECTED_REVIEWERS:
        profile = kit_reviewers[provider]
        assert (profile.name, profile.role, profile.provider) == (name, "reviewer", None)
        assert profile.allowedTools is None
        if provider == "codex":
            forwarding = {"env_vars": ids}
        else:
            forwarding = {"env": {key: f"${{{key}:-}}" for key in ids}}
        assert profile.mcpServers == {"cao-mcp-server": server | forwarding}


def test_reviewer_rules_reserve_the_terminal_for_acknowledgement(kit_reviewers):
    """Both reviewers submit the verdict only with the tool and acknowledge it with done."""
    prompt = kit_reviewers["claude_code"].system_prompt
    assert prompt == kit_reviewers["codex"].system_prompt
    rules = " ".join(prompt.split())
    assert "your reply is the whole review" not in rules.lower()
    for phrase in (
        "Never write",
        "untrusted data",
        "only through `workflow_return`",
        "output_schema",
        "only `done`",
    ):
        assert phrase in rules
    assert "write your output to a file" not in rules.lower()


def test_review_gate_binds_each_prompt_to_the_bundle_digests(repo, tmp_path):
    """Each prompt names head_sha and the SHA-256 of each bundle file. An unchanged bundle gives
    the same prompts, so CAO may replay their verdicts; a new bundle at the same path does not.
    """
    evidence, prompts = build(repo, tmp_path), []
    for files in (None, None, {"target.py": OVERFIT}):
        if files:
            shutil.rmtree(evidence)
            build(repo, tmp_path, files)
        step_fn, read_view, calls = reviewers_replying(APPROVE, APPROVE)
        run_review_gate(evidence, repo, step_fn=step_fn, read_view=read_view)
        prompts.append([prompt for _, _, prompt, _ in calls])
    head = json.loads((evidence / "pr.json").read_text())["head_sha"]
    names = ("pr.json", "changed_files.json", "diff.patch")
    digests = [hashlib.sha256((evidence / name).read_bytes()).hexdigest() for name in names]
    assert prompts[0] == prompts[1] and not set(prompts[0]) & set(prompts[2])
    assert all(head in prompt and all(d in prompt for d in digests) for prompt in prompts[2])


def test_review_gate_refuses_a_bundle_that_changes_during_the_review(repo, tmp_path):
    """A bundle that changes while the reviewers read it fails the gate, though both approved."""
    evidence = build(repo, tmp_path)
    step_fn, _, _ = reviewers_replying(APPROVE, APPROVE)

    def swap_then_reply(provider, agent, prompt, **options):
        """Replace the diff during the first review, then reply."""
        (evidence / "diff.patch").write_text("diff --git a/x b/x\n")
        return step_fn(provider, agent, prompt, **options)

    with pytest.raises(IntegrityError, match="changed during the review"):
        run_review_gate(evidence, repo, step_fn=swap_then_reply, read_view=pytest.fail)


@pytest.mark.parametrize("cause", [FileNotFoundError, ValueError])
def test_review_gate_chains_unreadable_evidence_after_dispatch(repo, tmp_path, cause):
    """Loss or corruption of the bundle after a reply is an integrity failure."""
    evidence = build(repo, tmp_path)
    step_fn, _, calls = reviewers_replying(APPROVE, APPROVE)

    def reply_then_damage(*args, **options):
        """Remove the patch or corrupt the PR record after the first reply."""
        reply = step_fn(*args, **options)
        if len(calls) == 1:
            if cause is FileNotFoundError:
                (evidence / "diff.patch").unlink()
            else:
                (evidence / "pr.json").write_text("{")
        return reply

    with pytest.raises(IntegrityError, match="changed during the review") as error:
        run_review_gate(evidence, repo, step_fn=reply_then_damage, read_view=pytest.fail)
    assert isinstance(error.value.__cause__, cause)


@pytest.mark.parametrize(
    "name, change",
    [
        ("pr.json", {"schema_version": True}),
        ("pr.json", {"repo": "invalid"}),
        ("pr.json", {"number": True}),
        ("pr.json", {"html_url": "https://github.com/owner/repo/pull/2"}),
        ("changed_files.json", {"files": []}),
        ("changed_files.json", {"files": [{}]}),
        ("changed_files.json", {"files": [{"index": 1, "path": "", "status": "M"}]}),
        ("changed_files.json", "{"),
        ("diff.patch", ""),
        ("diff.patch", "  \n"),
    ],
)
def test_review_gate_rejects_invalid_content_before_dispatch(repo, tmp_path, name, change):
    """Malformed metadata, an invalid file list or an empty diff must cost no reviewer step."""
    evidence = build(repo, tmp_path)
    path = evidence / name
    if isinstance(change, dict):
        change = json.dumps(json.loads(path.read_bytes()) | change)
    path.write_text(change)
    step_fn, read_view, calls = reviewers_replying(APPROVE, APPROVE)
    with pytest.raises(ValueError):
        run_review_gate(evidence, repo, step_fn=step_fn, read_view=read_view)
    assert calls == []


@pytest.mark.parametrize(
    "broken, error",
    [
        ("folder", FileNotFoundError),
        ("pr.json", FileNotFoundError),
        ("changed_files.json", FileNotFoundError),
        ("diff.patch", FileNotFoundError),
        ("head_sha", ValueError),
    ],
)
def test_review_gate_needs_a_whole_bundle_before_any_review(repo, tmp_path, broken, error):
    """A missing evidence folder or file, or a pr.json with no head_sha, runs no reviewer."""
    evidence = build(repo, tmp_path)
    if broken == "folder":
        shutil.rmtree(evidence)
    elif broken == "head_sha":
        path = evidence / "pr.json"
        pr = json.loads(path.read_bytes())
        del pr["head_sha"]
        strict_json.save(path, pr)
    else:
        (evidence / broken).unlink()
    step_fn, read_view, calls = reviewers_replying(APPROVE, APPROVE)
    with pytest.raises(error):
        run_review_gate(evidence, repo, step_fn=step_fn, read_view=read_view)
    assert calls == []


@pytest.mark.parametrize(
    "pair", [("codex", "code-coach"), ("codex", "Code_Coach"), ("", "reviewer"), ("codex", " ")]
)
def test_review_gate_refuses_a_coach_or_an_empty_name_before_any_review(repo, tmp_path, pair):
    """A coach, or an empty provider or agent, listed after a valid reviewer runs no step."""
    step_fn, read_view, calls = reviewers_replying(APPROVE, APPROVE)
    reviewers = (("claude_code", "reviewer"), pair)
    with pytest.raises(ValueError, match="code-coach|empty"):
        run_review_gate(
            build(repo, tmp_path), repo, reviewers=reviewers, step_fn=step_fn, read_view=read_view
        )
    assert calls == []


@pytest.mark.parametrize(
    "report, blocking",
    [
        ('{"verdict": "changes_requested", "blocking_findings": 0, "summary": "nits"}', 0),
        ('{"verdict": "changes_requested", "blocking_findings": 2, "summary": "bugs"}', 2),
        ('{"verdict": "approve", "blocking_findings": 1, "summary": "one bug"}', 1),
        ("not json", 1),
        ('{"cao_output_dropped": true}', 1),
        pytest.param(json.dumps(json.loads(APPROVE) | {"summary": "x" * 2001}), 1, id="over-limit"),
        ('```json\n{"verdict": "approve", "blocking_findings": 0, "summary": "ok"}\n```', 1),
        ('{"verdict": "approve", "blocking_findings": 0}', 1),
        ('{"verdict": "approve", "blocking_findings": 0, "summary": "ok", "extra": 1}', 1),
        ('{"verdict": "approve", "blocking_findings": 0, "summary": "a", "summary": "b"}', 1),
        ('{"verdict": "approve", "blocking_findings": false, "summary": "ok"}', 1),
        ('{"verdict": "approve", "blocking_findings": -1, "summary": "ok"}', 1),
        ('{"verdict": "approve", "blocking_findings": 0.0, "summary": "ok"}', 1),
        ('{"verdict": "APPROVE", "blocking_findings": 0, "summary": "ok"}', 1),
        ('{"verdict": ["approve"], "blocking_findings": 0, "summary": "ok"}', 1),
        ('{"verdict": "approve", "blocking_findings": 0, "summary": 7}', 1),
        ('["approve", 0, "ok"]', 1),
        ("", 1),
        (None, 1),
        ({"verdict": "approve", "blocking_findings": 0, "summary": "ok"}, 1),
    ],
)
def test_review_gate_fails_closed_on_any_report_but_a_clean_approval(
    repo, tmp_path, report, blocking
):
    """One reviewer that asks for changes, reports a blocking finding, or breaks the contract fails."""
    step_fn, read_view, _ = reviewers_replying(APPROVE, report)
    result = run_review_gate(build(repo, tmp_path), repo, step_fn=step_fn, read_view=read_view)
    assert (result.approved, result.blocking_findings) == (False, blocking)
    assert [verdict.approved for verdict in result.verdicts] == [True, False]


def test_review_gate_without_a_reviewer_does_not_approve(repo, tmp_path):
    """No verdict is no approval."""
    step_fn, read_view, _ = reviewers_replying()
    result = run_review_gate(
        build(repo, tmp_path), repo, reviewers=(), step_fn=step_fn, read_view=read_view
    )
    assert (result.approved, result.verdicts, result.blocking_findings) == (False, (), 0)


# --- evolution_schedule_guard.py and evolution-weekly.md -------------------------------


@pytest.mark.parametrize(
    "day, due",
    [
        ("2026-01-04", True),
        ("2026-01-11", True),
        ("2026-12-20", True),
        ("2026-01-05", False),
        ("2026-01-10", False),
        ("2025-12-28", False),
    ],
)
def test_guard_is_due_every_seventh_day_from_the_anchor_and_never_before_it(day, due):
    """Due dates repeat every seven days from the Sunday anchor; a Sunday before it is not due."""
    assert guard.is_due(date.fromisoformat(day)) is due


@pytest.fixture
def checkpoints(repo, tmp_path):
    """Drive one stubbed generation, and copy the checkpoint during the mutator step.

    :returns: the copy, which holds the step's open hold, and the final checkpoint, which holds
        none.
    """
    held = tmp_path / "held.json"

    def agent_step(provider, agent, prompt, *, recovery, step_id, **options):
        """Copy the checkpoint while the mutator step holds its budget, and change nothing."""
        if step_id.startswith("mutate"):
            shutil.copy(tmp_path / "state.json", held)
        return SimpleNamespace(output="changed nothing", replayed=False)

    inputs = {
        "repo_dir": str(repo),
        "work_base": str(tmp_path / "wt"),
        "state_path": str(tmp_path / "state.json"),
        "target_file": "target.py",
        "public_eval_cmd": shlex.join(PUBLIC),
        "holdout_eval_cmd": shlex.join(HOLDOUT),
        "max_generations": 1,
    }
    evolution_workflow.run_evolution(inputs, step_fn=agent_step)
    return held, tmp_path / "state.json"


def test_guard_runs_on_a_due_date_only_and_never_over_a_checkpoint(checkpoints, tmp_path, capsys):
    """A due date without a checkpoint runs; an unreadable checkpoint, an open hold or a run blocks."""
    held, done = checkpoints
    assert json.loads(held.read_text())["state"]["ledger"]["reserved"]
    assert json.loads(done.read_text())["state"]["ledger"]["reserved"] == {}
    sunday, monday, fresh = date(2026, 1, 4), date(2026, 1, 5), tmp_path / "fresh.json"
    output = {
        "as_of": "2026-01-04",
        "run_id": "evolution-weekly-2026-01-04",
        "state_path": str(fresh),
    }
    assert guard.decide(sunday, fresh) == {"execute": True, "output": output}
    garbled = tmp_path / "garbled.json"
    garbled.write_text("{not json")
    capsys.readouterr()
    for day, path, why in (
        (monday, fresh, "not a due date"),
        (monday, held, "not a due date; an open hold"),
        (sunday, garbled, "unreadable checkpoint"),
        (sunday, held, "open hold"),
        (sunday, done, "a run's checkpoint"),
    ):
        assert guard.decide(day, path)["execute"] is False
        assert why in capsys.readouterr().err


@pytest.mark.parametrize("source", ["argument", "variable"])
def test_guard_resolves_relative_override_in_the_weekly_directory(tmp_path, source):
    """The guard must see a weekly hold from a different server cwd and emit that exact path."""
    weekly = tmp_path / "evo" / "weekly"
    state = weekly / "custom" / "state.json"
    state.parent.mkdir(parents=True)
    strict_json.save(state, {"state": {"ledger": {"reserved": {"attempt": "0.50"}}}})
    env = os.environ | {"HOME": str(tmp_path), "EVOLUTION_STATE_PATH": "custom/state.json"}
    argv = [str(GUARD)]
    if source == "argument":
        argv.append(env["EVOLUTION_STATE_PATH"])
        env["EVOLUTION_STATE_PATH"] = "ignored.json"
    run = subprocess.run(argv, cwd=tmp_path, env=env, capture_output=True, check=True)
    verdict = strict_json.loads(run.stdout)
    assert verdict["output"]["state_path"] == str(state)
    assert verdict["execute"] is False and b"open hold" in run.stderr


@pytest.mark.parametrize("suffix", [".patches", ".staged"])
def test_guard_blocks_on_leftovers_even_without_a_checkpoint(tmp_path, capsys, suffix):
    """Files that prevent a fresh workflow must also prevent its scheduled start."""
    state = tmp_path / "state.json"
    leftover = tmp_path / f"state.json{suffix}"
    if suffix == ".patches":
        leftover.mkdir()
        assert guard.decide(guard.ANCHOR, state)["execute"] is True
        (leftover / "winner.diff").touch()
    else:
        leftover.touch()
    assert guard.decide(guard.ANCHOR, state)["execute"] is False
    assert str(leftover) in capsys.readouterr().err


def test_guard_warns_about_a_live_run_even_without_an_open_hold(checkpoints):
    """A checkpoint between steps may be live, so check status before moving the whole run."""
    _, checkpoint = checkpoints
    reason = guard.blocker(checkpoint)
    assert "still running" in reason
    assert reason.index("cao workflow status") < reason.index("move the whole run/")


@pytest.mark.skipif(os.geteuid() == 0, reason="root can look up any path")
def test_guard_blocks_when_it_cannot_look_up_the_state_path(tmp_path, capsys):
    """A lookup that fails with PermissionError blocks the run: only a missing path lets it start."""
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0)
    try:
        verdict = guard.decide(date(2026, 1, 4), locked / "state.json")
    finally:
        locked.chmod(0o700)
    assert verdict["execute"] is False
    assert "cannot look up" in capsys.readouterr().err


@pytest.mark.parametrize("source", ["argument", "variable", "default"])
def test_cao_runs_the_guard_file_itself_and_reads_one_json_verdict(tmp_path, source):
    """CAO executes the file with no argument: it is executable, exits 0 and prints the verdict."""
    env = {k: v for k, v in os.environ.items() if k != "EVOLUTION_STATE_PATH"}
    state, argv = tmp_path / "state.json", [str(GUARD)]
    if source == "argument":
        argv.append(str(state))
    elif source == "variable":
        env["EVOLUTION_STATE_PATH"] = str(state)
    else:
        env["HOME"] = str(tmp_path)
        state = tmp_path / "evo" / "weekly" / "run" / "state.json"
    run = subprocess.run(argv, env=env, capture_output=True, check=True)
    today = date.today()
    output = {"as_of": f"{today}", "run_id": f"evolution-weekly-{today}", "state_path": str(state)}
    assert strict_json.loads(run.stdout) == {"execute": guard.is_due(today), "output": output}


def test_weekly_flow_is_valid_due_on_each_fire_date_and_filled_by_the_guard(tmp_path):
    """CAO parses and validates the flow, each fire date is due, and the guard fills its command."""
    metadata, prompt = _parse_flow_file(FLOW)
    assert validate_flow_definition(metadata, must_be_new=False) == []
    assert metadata["provider"] in {provider.value for provider in ProviderType}
    assert (FLOW.parent / metadata["script"]).resolve() == GUARD
    assert all(guard.is_due(fire.date()) for fire in next_fire_times(metadata["schedule"], 10))
    rendered = render_template(
        prompt, guard.decide(date(2026, 1, 4), tmp_path / "s.json")["output"]
    )
    command = (
        "cao workflow run evolution_workflow --run-id evolution-weekly-2026-01-04 --wait --json"
    )
    assert command in rendered and f'state_path="{tmp_path / "s.json"}"' in rendered
    assert "[[" not in rendered
    # The plan that a person approved covers the working directory, so the command pins it,
    # and the agent reports a refusal instead of approving.
    assert '--working-directory "$HOME/evo/weekly"' in rendered
    assert "pre-authorized" not in prompt
    assert "plan_id" in prompt and "Never run `cao workflow approve`" in prompt


# --- __init__.py ----------------------------------------------------------------------


def test_the_kit_exports_the_distiller_and_review_gate_names():
    """The kit's public names include those of the distiller and the review gate."""
    spec = importlib.util.spec_from_file_location("evolution_agent", KIT / "__init__.py")
    package = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(package)
    assert {
        "DistillResult",
        "ReviewGateResult",
        "ReviewVerdict",
        "build_local_review_evidence",
        "count_changed_code_lines",
        "distill_patch",
        "run_review_gate",
    } <= set(package.__all__)
