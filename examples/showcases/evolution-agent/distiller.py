"""Distil an accepted candidate's patch to a small change of the target, and judge it again.

An agent rewrites the winning patch in a checkout of the pinned commit, keeping only what the gain
needs. The diff of the target alone is then replayed on a clean checkout of that commit and judged
there, as the evolution workflow judges candidates, so nothing else in the agent's checkout counts.
The agent runs as the user, so the files that the holdout command names are hashed before its step
and checked before the gate runs.
"""

import os
import re
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from evaluator import BoundedEvaluator, EvaluationError, HoldoutGate
from evolution_workflow import _halt, _holdout, _inside
from integrity import EvaluatorManifest, IntegrityError
from worktree import WorktreeError, WorktreeManager

from cao_workflow import step

Step = Callable[..., Any]  # the shim's step, or a stand-in with its signature
_HUNK = re.compile(r"@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")


@dataclass(frozen=True)
class DistillResult:
    """Outcome of one distillation.

    :param distilled_diff: the diff of the target alone against the pinned commit; empty if the
        step replayed a stored reply, or the agent changed another tracked file or left no
        change to the target.
    :param changed_lines: the added and removed lines of the diff that are not blank.
    :param within_cap: whether there is a diff and it has at most the cap's changed lines.
    :param passed_holdout: whether the diff, replayed alone on a clean checkout of the pinned
        commit, passed the public judge there, and the holdout gate accepted it as it accepts
        candidates: every holdout run passed, with a mean above the pinned commit's by more
        than the noise margin.
    :param notes: the scores, or why the distillation failed.
    """

    distilled_diff: str
    changed_lines: int
    within_cap: bool
    passed_holdout: bool
    notes: str


def count_changed_code_lines(diff_text: str) -> int:
    """Count the added and removed lines that are not blank, in the hunks of a unified diff.

    The line counts in each ``@@`` header bound its hunk. So file headers, the ``---`` and
    ``+++`` lines, context lines and ``\\ No newline at end of file`` markers never count, even
    when a removed line itself starts with ``--``. A binary patch has no hunks and counts 0.

    :param diff_text: the diff.
    :returns: the number of changed lines.
    """
    count = old = new = 0
    for line in diff_text.split("\n"):  # not splitlines(), which also splits at a form feed
        if old > 0 or new > 0:
            tag = line[:1]
            if tag == "\\":
                continue
            if tag != "+":
                old -= 1
            if tag != "-":
                new -= 1
            if tag in ("+", "-") and line[1:].strip():
                count += 1
        elif match := _HUNK.match(line):
            old, new = (1 if n is None else int(n) for n in match.groups())
    return count


def distill_patch(
    repo_dir: Path,
    work_base: Path,
    pinned_head: str,
    target_file: str,
    winning_patch_path: Path,
    public_eval: BoundedEvaluator,
    holdout_gate: HoldoutGate,
    public_manifest: EvaluatorManifest,
    *,
    max_changed_lines: int = 400,
    provider: str = "claude_code",
    agent: str = "developer",
    timeout_s: float = 900,
    step_fn: Step = step,
    step_id: str = "distill_patch",
) -> DistillResult:
    """Ask an agent to distil a winning patch, then replay and judge its target diff alone.

    The agent works in a checkout of ``pinned_head`` that holds the winning patch. Its diff of
    the target is replayed on a clean checkout of that commit, where the public judge scores it
    and the holdout gate compares it with another clean checkout of the commit. Every checkout is
    a candidate worktree under ``work_base``, so ``repo_dir`` is never changed. The files that
    the holdout command names are hashed before the agent step and checked before the gate runs.

    :param repo_dir: the source repo.
    :param work_base: folder for the checkouts; it must not overlap the source repo.
    :param pinned_head: the commit that the evolution run pinned.
    :param target_file: the file that the patches change, relative to the repo.
    :param winning_patch_path: the accepted candidate's diff, such as
        ``<state_path>.patches/<candidate>.diff``.
    :param public_eval: the public judge.
    :param holdout_gate: the hidden holdout gate. Use absolute paths for external judge files.
    :param public_manifest: digests of the judge files, taken from a trusted tree.
    :param max_changed_lines: the most changed lines that the distilled diff may have.
    :param provider: provider of the agent step.
    :param agent: agent profile of the agent step.
    :param timeout_s: time limit of the agent step.
    :param step_fn: the shim's ``step``, or a stand-in for tests.
    :param step_id: id of the agent step in the CAO run.
    :returns: the distilled diff and its checks. ``passed_holdout`` is ``False``, with the reason
        in ``notes``, if the step replayed a stored reply (no agent edited the new checkout, so
        rerun the step), if the agent changed another tracked file or left no change to the
        target, or if git, a judge file or a judge failed while the diff was judged.
    :raises ValueError: if the holdout command names a file of the repo or a checkout of
        ``pinned_head``, or reaches outside the checkout by a relative path.
    :raises WorktreeError: if a checkout cannot be made or removed, or the winning patch does
        not apply to ``pinned_head``.
    :raises ShimError: if the agent step fails, such as on CAO's 409; the 409 comes out even if
        a checkout's cleanup then fails, with that error as its context.
    """
    target = str(PurePosixPath(target_file))
    command = list(holdout_gate.evaluator.command)
    _, check_holdout = _holdout(command, Path(repo_dir))
    prompt = (
        f"This git checkout holds an accepted change to {target}: it passed the public judge "
        f"and a hidden holdout. Distil it to the smallest change to {target}, against commit "
        f"{pinned_head}, that keeps the gain. Remove debug code, dead code, edits that the gain "
        "does not need, and comments that repeat the code. Keep the change within "
        f"{max_changed_lines} changed lines. Change only {target}, and do not commit."
    )
    try:
        with WorktreeManager(Path(repo_dir), Path(work_base)) as manager:
            with manager.candidate("distill", pinned_head) as work:
                if arg := _inside(command, work):
                    raise ValueError(f"the holdout command names {arg}, which checkouts hold")
                # Judges run in sibling checkouts. Only absolute file arguments are pinned.
                for path in map(Path, command):
                    if not path.is_absolute() and not (work / path).resolve().is_relative_to(work):
                        raise ValueError(f"use an absolute path for the holdout judge file {path}")
                manager.apply(work, Path(winning_patch_path))
                handle = step_fn(
                    provider,
                    agent,
                    prompt,
                    recovery="manual",  # the checkout is gone afterwards: a re-run needs a person
                    step_id=step_id,
                    timeout=timeout_s,
                    working_directory=str(work),
                )
                if handle.replayed:  # a stored reply: no agent edited this checkout
                    notes = "replayed: agent edits are gone; rerun distill_patch"
                    return DistillResult("", 0, False, False, notes)
                try:
                    diff = manager.diff(work, target)
                except WorktreeError as exc:
                    return DistillResult("", 0, False, False, f"refused: {exc}")
            if not diff:
                return DistillResult("", 0, False, False, f"the agent left no change to {target}")
            changed = count_changed_code_lines(diff)
            try:
                passed, notes = _judge(
                    manager,
                    pinned_head,
                    diff,
                    public_eval,
                    holdout_gate,
                    public_manifest,
                    check_holdout,
                )
            except (WorktreeError, EvaluationError, IntegrityError) as exc:
                passed, notes = False, f"{type(exc).__name__}: {exc}"
    except Exception as exc:
        halt = _halt(exc)
        if halt is None or halt is exc:
            raise
        raise halt  # a cleanup error was raised over CAO's 409; it stays as the context
    return DistillResult(diff, changed, changed <= max_changed_lines, passed, notes)


def _judge(
    manager: WorktreeManager,
    head: str,
    diff: str,
    public_eval: BoundedEvaluator,
    holdout_gate: HoldoutGate,
    manifest: EvaluatorManifest,
    check_holdout: Callable[[], None],
) -> tuple[bool, str]:
    """Replay a diff alone on a clean checkout of ``head``, and judge it there.

    :param manager: the worktree manager of the source repo.
    :param head: the pinned commit.
    :param diff: the distilled diff of the target.
    :param public_eval: the public judge.
    :param holdout_gate: the hidden holdout gate; its baseline is another clean checkout of
        ``head``.
    :param manifest: digests of the public judge files.
    :param check_holdout: raises if a file that the holdout command names changed.
    :returns: whether the diff passed, as :class:`DistillResult` defines it, and the scores.
    :raises WorktreeError: if git fails.
    :raises IntegrityError: if a judge file differs from its digest.
    :raises EvaluationError: if a judge run fails.
    """
    with tempfile.TemporaryDirectory() as tmp, manager.candidate("distill-scored", head) as scored:
        patch = Path(tmp, "distilled.diff")
        patch.write_bytes(os.fsencode(diff))
        manager.apply(scored, patch)
        manifest.verify(scored)
        public = public_eval.run(scored)
        if not public.passed:
            return False, f"the public judge failed it, score {public.score:.4g}"
        check_holdout()
        with manager.candidate("distill-base", head) as base:
            decision = holdout_gate.compare(base, scored)
    base_mean, mean, margin = decision.baseline_mean, decision.candidate_mean, decision.noise_margin
    notes = (
        f"public score {public.score:.4g}; holdout mean {base_mean:.4g} -> {mean:.4g}, "
        f"noise {margin:.4g}"
    )
    if not decision.accepted:
        failed = mean > base_mean + margin  # then only a failed run can explain the refusal
        notes += "; a holdout run failed" if failed else "; the holdout gain is not above the noise"
    return decision.accepted, notes
