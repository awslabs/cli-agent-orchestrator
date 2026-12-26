"""Evolution agent as a CAO script workflow: a preflight brief, then mutate, score and gate.

``cao workflow run evolution_workflow`` drives it. One preflight agent step reads the target and
writes a brief. Each generation then asks a mutator agent, the providers taking turns, to change
``target_file`` in a fresh git worktree of the run's pinned commit. The AB-MCTS controller decides
whether an attempt starts from that commit (GEN) or refines an accepted candidate (CONT). The
diff of the target alone is replayed on a clean checkout and scored there, and the island
archive skips content it has seen. A candidate is accepted only if the public evaluator passes
it and the hidden holdout gate finds a gain over the pinned commit larger than noise; its diff
is then kept as a patch file.

The run saves one checkpoint file as it goes, so ``cao workflow resume`` goes on from there.
"""

import hashlib
import os
import shlex
import stat
import sys
import time
from collections import Counter
from collections.abc import Callable
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Any

from cao_workflow import ShimError, ShimHTTPError, emit_output, get_inputs, step

# cao workflow run executes a copy of this file from a scratch folder, so the kit_dir input names
# the folder of the sibling modules. A direct run finds them next to this file.
KIT_DIR = get_inputs().get("kit_dir") or str(Path(__file__).resolve().parent)
if KIT_DIR not in sys.path:
    sys.path.insert(0, KIT_DIR)

import strict_json
from archive import Candidate, IslandArchive, fingerprint, finite
from controller import ABMCTSController, Selection, StopPolicy
from evaluator import BoundedEvaluator, EvaluationError, HoldoutGate
from integrity import EvaluatorManifest, IntegrityError
from state import BudgetLedger, EvolutionState
from worktree import WorktreeError, WorktreeManager

INPUTS = {
    "kit_dir": {"type": "path", "required": True},
    "repo_dir": {"type": "path", "required": True},
    "work_base": {"type": "string", "required": True},
    "state_path": {"type": "string", "required": True},
    "target_file": {"type": "string", "required": True},
    "public_eval_cmd": {"type": "string", "required": True},
    "holdout_eval_cmd": {"type": "string", "required": True},
    "max_generations": {"type": "int", "required": False, "default": 20},
    "max_eval_calls": {"type": "int", "required": False, "default": 40},
    "max_usd": {"type": "string", "required": False, "default": "10.00"},
    "attempt_hold_usd": {"type": "string", "required": False, "default": "0.50"},
    "wall_clock_s": {"type": "int", "required": False, "default": 3600},
    "plateau_generations": {"type": "int", "required": False, "default": 8},
    "num_islands": {"type": "int", "required": False, "default": 2},
    "migrate_every": {"type": "int", "required": False, "default": 4},
    "seed": {"type": "int", "required": False, "default": 0},
    "preflight_provider": {"type": "string", "required": False, "default": "claude_code"},
    "preflight_agent": {"type": "string", "required": False, "default": "reviewer"},
    "mutator_providers": {"type": "string", "required": False, "default": "claude_code,codex"},
    "mutator_agents": {"type": "string", "required": False, "default": "developer"},
    "mutator_timeout_s": {"type": "int", "required": False, "default": 1800},
}

EVAL_TIMEOUT_S = 600.0  # one public or holdout evaluator run
PREFLIGHT_TIMEOUT_S = 900.0
MAX_PER_ISLAND = 16
BRIEF_CHARS = 2000  # the brief goes into every mutator prompt
Step = Callable[..., Any]  # the shim's step, or a stand-in with its signature


def _pick(names: str, generation: int) -> str:
    """Take a generation's turn in a comma-separated list, such as ``claude_code,codex``.

    :param names: the list.
    :param generation: the generation.
    :returns: the name whose turn it is.
    """
    items = [name.strip() for name in names.split(",")]
    return items[generation % len(items)]


def _preflight(step: Step, inputs: dict, repo: Path) -> str:
    """Ask the preflight agent for a brief of the target; it works in the source repo, read-only.

    :param step: the shim's ``step``, or a stand-in.
    :param inputs: the run inputs.
    :param repo: the source repo.
    :returns: the brief, cut to :data:`BRIEF_CHARS` characters.
    """
    handle = step(
        inputs["preflight_provider"],
        inputs["preflight_agent"],
        f"Read {inputs['target_file']} and the evaluator that `{inputs['public_eval_cmd']}` runs. "
        "Change no file. In at most ten lines, say what the code does, how it is scored, and "
        "which changes would most likely raise the score.",
        recovery="idempotent",  # it only reads and reports
        step_id="preflight",
        timeout=PREFLIGHT_TIMEOUT_S,
        working_directory=str(repo),
    )
    return (handle.output or "")[:BRIEF_CHARS]


def _mutate(
    step: Step, provider: str, inputs: dict, gen: int, sel: Selection, task: str, cwd: Path
) -> Any:
    """Ask the generation's mutator agent to change the target in a candidate checkout.

    The prompt is the task, then the parent if the attempt refines one, then the inspirations.
    It depends only on saved data, so a resumed run writes the same prompt again.

    :param step: the shim's ``step``, or a stand-in.
    :param provider: the provider whose turn it is.
    :param inputs: the run inputs; the agents take turns by generation.
    :param gen: the generation.
    :param sel: the controller's selection.
    :param task: what every mutator is asked to do, with the preflight brief.
    :param cwd: the candidate checkout, where the agent works.
    :returns: the step handle.
    """
    if sel.parent_id:
        task += f"\nThe checkout already holds candidate {sel.parent_id}. Refine it."
    for c in sel.inspirations:
        task += f"\nCandidate {c.candidate_id} scored {c.score:.4f}: {c.patch_summary}"
    return step(
        provider,
        _pick(inputs["mutator_agents"], gen),
        task,
        recovery="manual",  # its checkout is gone afterwards, so a re-run needs a person
        step_id=f"mutate_g{gen}_i{sel.island}",
        timeout=float(inputs["mutator_timeout_s"]),
        working_directory=str(cwd),
    )


def _target(name: str) -> str:
    """Write the target as git names it: no ``.`` parts and no repeated slashes.

    :param name: the ``target_file`` input, such as ``./target.py`` or ``pkg//mod.py``.
    :returns: the plain path in the repo, such as ``target.py`` or ``pkg/mod.py``.
    :raises ValueError: if the path is empty, absolute, or holds ``..``.
    """
    path = PurePosixPath(name)
    if not path.parts or path.is_absolute() or ".." in path.parts:
        raise ValueError(f"target_file {name!r} is not a path inside the repo")
    return str(path)


def _fingerprint(checkout: Path, target: str) -> str:
    """Fingerprint the target as a replayed patch left it in a clean checkout.

    :param checkout: the checkout.
    :param target: the target file, relative to it.
    :returns: :func:`archive.fingerprint` of its git mode and content.
    :raises IntegrityError: if the target is there but is neither a file nor a symlink.
    """
    path = checkout / target
    if path.is_symlink():
        return fingerprint(target, "120000", os.fsencode(os.readlink(path)))
    if not path.exists():
        return fingerprint(target, "deleted", b"")
    if not path.is_file():
        raise IntegrityError(f"{target} is not a file in {checkout}")
    mode = "100755" if path.stat().st_mode & stat.S_IXUSR else "100644"
    return fingerprint(target, mode, path.read_bytes())


def _inside(command: list[str], tree: Path) -> str | None:
    """Find an argument that names a path in ``tree``, where candidates can read it.

    A relative argument names a file of the checkout that the judge runs in, so it counts if the
    source repo or the pinned commit holds that path.

    :param command: argv of the holdout evaluator.
    :param tree: the source repo, or a clean checkout of the pinned commit.
    :returns: the first such argument, or ``None``.
    """
    tree = tree.resolve()
    for arg in command:
        if arg and os.path.lexists(tree / arg) and (tree / arg).resolve().is_relative_to(tree):
            return arg
    return None


def _holdout(command: list[str], repo: Path) -> tuple[str, Callable[[], None]]:
    """Guard the holdout judge: refuse a path in the repo, and pin the files the command names.

    Each absolute file argument, such as the judge script or the interpreter, is resolved and
    hashed now. The checkpoint keeps one digest of the command and of those files, so a resume
    can refuse another judge without the checkpoint naming where the judge lives.

    :param command: argv of the holdout evaluator.
    :param repo: the source repo.
    :returns: that digest, and a check to call before each gate comparison.
    :raises ValueError: if an argument names a path in the repo.
    """
    if arg := _inside(command, repo):
        raise ValueError(f"holdout_eval_cmd names {arg}, in the repo, where candidates read")
    named = {a: Path(a).resolve() for a in command if Path(a).is_absolute() and Path(a).is_file()}
    rels = [p.relative_to("/") for p in named.values()]
    manifest = EvaluatorManifest(Path("/"), rels) if named else None
    files = [(a, str(p), manifest.digests[str(p.relative_to("/"))]) for a, p in named.items()]
    identity = hashlib.sha256(repr((command, files)).encode()).hexdigest()

    def check() -> None:
        """Refuse a file that changed, or an argument that now resolves to another file.

        :raises IntegrityError: if so; the message names no path, as the archive keeps it.
        """
        try:
            if any(Path(a).resolve() != p for a, p in named.items()):
                raise IntegrityError("an argument resolves to another file")
            if manifest:
                manifest.verify(Path("/"))
        except IntegrityError:
            raise IntegrityError("a file that holdout_eval_cmd names changed") from None

    return identity, check


def _dispatch(
    ledger: BudgetLedger, cid: str, hold: str, save: Callable[[], None], call: Callable[[], Any]
) -> Any:
    """Run one agent step under a budget hold that is saved open first, then settle the hold.

    The step is billed the whole hold, as its spend is unknown, unless CAO ran nothing now: a
    replayed step ran in an earlier drive, whose hold is billed already, and a 409 means CAO
    refused the step. Such a release is saved at once, so a crash after it cannot bill it as
    unknown spend; then the handle returns, or the 409 propagates.

    :param ledger: the run's budget.
    :param cid: the attempt id of the hold.
    :param hold: USD that the step may spend, as a decimal string.
    :param save: writes the checkpoint.
    :param call: dispatches the step.
    :returns: the step handle.
    :raises ShimHTTPError: on CAO's 409, a halt or a divergence.
    """
    halt = None
    with ledger.attempt(cid, hold) as report:
        save()  # the open hold survives a crash
        try:
            handle = call()
        except ShimHTTPError as exc:
            if exc.status != 409:
                raise
            halt = exc
        idle = halt is not None or handle.replayed  # CAO ran nothing now
        if idle:
            report(0)
    if idle:
        save()  # the release survives a crash too
    if halt is not None:
        raise halt
    return handle


def _halt(exc: BaseException | None) -> ShimHTTPError | None:
    """Find CAO's 409 in an error, or among the errors that it was raised over.

    A checkout's cleanup runs while a 409 propagates, and an error of that cleanup carries the
    409 as its context.

    :param exc: the error.
    :returns: the 409, or ``None``.
    """
    while exc is not None:
        if isinstance(exc, ShimHTTPError) and exc.status == 409:
            return exc
        exc = exc.__context__
    return None


def _load(
    path: Path, run: dict
) -> tuple[EvolutionState, IslandArchive, ABMCTSController, int, str | None]:
    """Read the checkpoint that :func:`run_evolution` writes, and refuse anything else.

    :param path: the checkpoint file.
    :param run: the identity of this run, which the checkpoint must hold.
    :returns: the state, the archive, the controller, the generations since the best score
        last rose, and the accepted candidate whose staged diff may still wait to be published.
    :raises ValueError: if the file is not strict JSON, belongs to another run, or holds
        invalid content.
    """
    data = strict_json.loads(path.read_bytes())
    if type(data) is not dict or data.keys() != {"run", "state", "search", "pending"}:
        raise ValueError(f"{path}: not a checkpoint of this workflow")
    saved, search = data["run"], data["search"]
    if saved != run:
        keys = [key for key in run if type(saved) is not dict or saved.get(key) != run[key]]
        raise ValueError(
            f"{path}: saved for another {', '.join(keys) or 'run'}; use a new state_path"
        )
    if type(search) is not dict or search.keys() != {"archive", "controller", "stale"}:
        raise ValueError(f"{path}: invalid search checkpoint")
    state = EvolutionState.from_dict(data["state"], path)
    archive = IslandArchive.from_dict(search["archive"])
    controller = ABMCTSController.from_dict(search["controller"], archive.num_islands)
    stale = search["stale"]
    if type(stale) is not int or not 0 <= stale <= state.generation:
        raise ValueError(f"{path}: invalid plateau count {stale!r}")
    # Only the save that ends a generation names a candidate: one of that generation.
    last = [f"g{state.generation - 1}-i{island}" for island in range(archive.num_islands)]
    if data["pending"] not in [None, *last]:
        raise ValueError(f"{path}: invalid pending candidate {data['pending']!r}")
    return state, archive, controller, stale, data["pending"]


def run_evolution(
    inputs: dict, *, step_fn: Step | None = None, clock: Callable[[], float] = time.monotonic
) -> dict:
    """Run the evolution loop until a stopper fires, and summarise the run.

    The run pins the source repo's ``HEAD``: every checkout comes from that commit, the gate's
    baseline and the judge digests too, and the run stops if ``HEAD`` moves. A candidate's
    target diff is replayed alone on a clean checkout, where it is scored; a candidate that
    changed another tracked file or a judge fails. The public score is the bandit's reward, so
    it should lie in [0, 1]; a score outside that range is clamped.

    One checkpoint file at ``state_path`` holds the run's identity, its state, and its search:
    archive, controller and plateau count. It is written atomically before each agent step and
    after each eval charge, so an open hold or a charge survives a crash, and after each
    generation; its state and search always come from the same generation. A resumed run, one
    whose checkpoint exists, refuses a checkpoint of another CAO run, repo HEAD, target or
    evaluator before it dispatches anything. It bills a hold that a crash left open in full, as
    its spend is unknown, saves that, and then makes the same choice as the crashed run, so CAO
    can replay or halt the interrupted step. A dispatched step is billed its whole hold; a step
    that CAO replays, or refuses with a 409, is billed nothing. These mutator holds are all
    that ``max_usd`` caps and ``spent_usd`` counts: the one preflight step is not billed. The
    budget caps and islands of a resumed run come from the checkpoint. The counts in the
    summary cover this call; the generations, eval calls, spend and best score the whole run.

    A candidate's diff is scored from ``<state_path>.staged``. Only an accepted diff moves to
    ``<state_path>.patches``, once the save that ends its generation names it, so a resume can
    finish a move that a crash cut off. Nothing in the patch folder is deleted, and a first run
    refuses to start if the patch folder or the staged file holds files.

    :param inputs: the run inputs; a missing one takes its default from :data:`INPUTS`.
    :param step_fn: stand-in for the shim's ``step``, for tests.
    :param clock: monotonic clock of the wall-clock stopper.
    :returns: the summary, as JSON-compatible data.
    :raises ShimHTTPError: on a 409 from CAO, a halt or a divergence, for CAO to resolve; the
        checkpoint is saved first, and an error of a cleanup that ran meanwhile is its context.
    :raises ValueError: if the holdout command names a path in the repo, the checkpoint is
        invalid or belongs to another run, or a first run finds files of another run.
    :raises WorktreeError: if the source repo's ``HEAD`` moves during the run.
    """
    try:
        return _evolve(inputs, step_fn or step, clock)
    except Exception as exc:
        halt = _halt(exc)
        if halt is None or halt is exc:
            raise
        raise halt  # a cleanup error was raised over CAO's 409; it stays as the context


def _evolve(inputs: dict, agent_step: Step, clock: Callable[[], float]) -> dict:
    """Run the loop that :func:`run_evolution` describes; a 409 may come out under a cleanup error.

    :param inputs: the run inputs.
    :param agent_step: the shim's ``step``, or a stand-in.
    :param clock: monotonic clock of the wall-clock stopper.
    :returns: the summary.
    """
    start = clock()
    inputs = {name: decl["default"] for name, decl in INPUTS.items() if "default" in decl} | inputs
    inputs["target_file"] = target = _target(inputs["target_file"])  # as git names it
    hold = inputs["attempt_hold_usd"]
    path = Path(inputs["state_path"]).resolve()
    patches = path.with_name(path.name + ".patches")  # not the stem: run.json, run.state differ
    staged = path.with_name(path.name + ".staged")  # the diff in scoring
    public_cmd = shlex.split(inputs["public_eval_cmd"])
    holdout_cmd = shlex.split(inputs["holdout_eval_cmd"])
    public = BoundedEvaluator(public_cmd, EVAL_TIMEOUT_S)
    gate = HoldoutGate(BoundedEvaluator(holdout_cmd, EVAL_TIMEOUT_S))
    with WorktreeManager(Path(inputs["repo_dir"]), Path(inputs["work_base"])) as manager:
        repo, head = manager.repo, manager.head()
        judge_id, check_judge = _holdout(holdout_cmd, repo)
        run = {
            "run_id": os.environ.get("CAO_WORKFLOW_RUN_ID"),
            "repo": str(repo),
            "head": head,
            "target_file": target,
            "public_eval_cmd": inputs["public_eval_cmd"],
            # A digest: agents can read the checkpoint, and must not learn the hidden judge.
            "holdout_judge": judge_id,
        }
        if path.exists():
            state, archive, controller, stale, pending = _load(path, run)
        elif os.path.lexists(staged) or patches.is_dir() and any(patches.iterdir()):
            raise ValueError(
                f"there is no checkpoint {path}, yet {patches} or {staged} holds files; "
                "move them away, or use a new state_path"
            )
        else:
            pending = None
            state = EvolutionState(BudgetLedger(inputs["max_eval_calls"], inputs["max_usd"]))
            archive = IslandArchive(inputs["num_islands"], MAX_PER_ISLAND, inputs["migrate_every"])
            controller, stale = ABMCTSController(inputs["seed"]), 0
        # Checked before anything is written, so a refused start leaves no checkpoint. The judge
        # files that the public command names are protected; their digests come from a clean
        # checkout of the pinned commit, as repo_dir may hold uncommitted edits.
        with manager.candidate("manifest", head) as clean:
            if arg := _inside(holdout_cmd, clean):
                raise ValueError(f"holdout_eval_cmd names {arg}, which candidate checkouts hold")
            if (clean / target).is_dir():
                raise ValueError(f"target_file {target} is a folder in the pinned commit")
            judged = [
                a
                for a in public_cmd
                if not Path(a).is_absolute()
                and (clean / a).is_file()
                and str(PurePosixPath(a)) != target  # the target changes, so it is no judge
            ]
            if not judged:
                raise ValueError(
                    "public_eval_cmd names no judge file of the repo by a relative path, so the "
                    "run cannot protect it; name the judge script, such as eval_public.py"
                )
            manifest = EvaluatorManifest(clean, judged)

        def snapshot() -> dict:
            """Describe the search as it stands: archive, controller and plateau count."""
            return {
                "archive": archive.to_dict(),
                "controller": controller.to_dict(),
                "stale": stale,
            }

        # Taken at generation ends only: a draw moves the controller before the step's save.
        search = snapshot()

        def save() -> None:
            """Write the checkpoint: the run, the state now, the search of the last generation.

            It names an accepted candidate whose diff waits in the staged file, if one does.
            """
            doc = {"run": run, "state": state.to_dict(), "search": search, "pending": pending}
            strict_json.save(path, doc)

        for attempt_id, held in list(state.ledger.reserved.items()):
            state.ledger.settle(attempt_id, held)  # a crash left its spend unknown
        patches.mkdir(parents=True, exist_ok=True)
        if pending and staged.exists() and not (patches / f"{pending}.diff").exists():
            os.replace(staged, patches / f"{pending}.diff")  # a crash cut its publication off
        staged.unlink(missing_ok=True)  # an earlier drive of this run staged it, unaccepted
        pending = None
        save()
        task = (
            f"Improve {target} in this git checkout; `{inputs['public_eval_cmd']}` scores it "
            "from 0 to 1, higher is better. Change only that file, and do not commit. End your "
            "reply with one line that says what you changed. The diff of each accepted "
            f"candidate is in {patches}, as <candidate>.diff.\nA first review says:\n"
            + _preflight(agent_step, inputs, repo)
        )
        policy = StopPolicy(
            inputs["max_generations"], inputs["wall_clock_s"], inputs["plateau_generations"], hold
        )
        counts, causes = Counter[str](), Counter[str]()
        used = {inputs["preflight_provider"]}  # and each mutator provider once its step is sent
        while True:
            # Before every stop too: a drift in the last generation must not end in a summary.
            if manager.head() != head:
                raise WorktreeError(f"the source repo HEAD moved from {head}; start a new run")
            if reason := policy.check(state.generation, clock() - start, stale, state.ledger):
                break
            gen = state.generation
            sel = controller.select(gen % archive.num_islands, archive)
            cid, provider = f"g{gen}-i{sel.island}", _pick(inputs["mutator_providers"], gen)
            spent, fp, summary, result, decision = state.ledger.spent_usd, "", "", None, None
            try:
                with manager.candidate(cid, head) as work:
                    if sel.parent_id:
                        manager.apply(work, patches / f"{sel.parent_id}.diff")
                    used.add(provider)
                    mutate = partial(_mutate, agent_step, provider, inputs, gen, sel, task, work)
                    handle = _dispatch(state.ledger, cid, hold, save, mutate)
                    summary = (handle.output or "").strip().rpartition("\n")[2][:200]
                    manifest.verify(work)  # the agent may change no judge file
                    patch = manager.diff(work, target)
                if patch:  # replayed alone on a clean checkout, so only the target counts
                    staged.write_bytes(os.fsencode(patch))
                    with manager.candidate(f"{cid}-scored", head) as scored:
                        manager.apply(scored, staged)
                        fp = _fingerprint(scored, target)
                        if not archive.has_diff(fp):
                            manifest.verify(scored)
                            state.ledger.charge_eval_call()
                            save()  # a crash in a judge cannot hand the eval call back
                            result = public.run(scored)
                            if result.passed:
                                check_judge()  # the hidden judge is as it was
                                with manager.candidate(f"{cid}-base", head) as base:
                                    decision = gate.compare(base, scored)
                accepted = decision is not None and decision.accepted
                status = "skipped" if result is None else "accepted" if accepted else "rejected"
            except (ShimError, WorktreeError, EvaluationError, IntegrityError) as exc:
                if _halt(exc):
                    raise  # saved already; a halt or a divergence is for CAO and a person
                status, result, decision = "failed", None, None
                summary = f"{type(exc).__name__}: {exc}"[:200]
                causes[type(exc).__name__] += 1
                print(f"candidate {cid} failed: {summary}", file=sys.stderr)
            counts[status] += 1
            score = result.score if result else 0.0
            holdout = decision.candidate_mean if decision else None
            reward, best = min(max(score, 0.0), 1.0), state.best_score
            improved = status == "accepted" and (best is None or holdout > best)
            controller.update(sel.parent_id, sel.island, sel.action, reward, improved)
            metrics = {k: v for k, v in result.metrics.items() if finite(v)} if result else {}
            if status != "skipped":
                cost = str(state.ledger.spent_since(spent))  # 0 if the step was never dispatched
                fields = (cid, sel.parent_id, sel.island, score, holdout, fp)
                archive.add(Candidate(*fields, metrics, summary, status, cost))
            pending = cid if status == "accepted" else None  # only it is published
            state.best_score, stale = (holdout, 0) if improved else (best, stale + 1)
            state.generation += 1
            if state.generation % archive.migrate_every == 0:
                archive.migrate()
            search = snapshot()
            save()  # it names the accepted candidate, so a resume can finish the move below
            if pending:
                os.replace(staged, patches / f"{pending}.diff")
                pending = None
            staged.unlink(missing_ok=True)
    return {
        "stop_reason": reason,
        "generations": state.generation,
        "accepted_count": counts["accepted"],
        "skipped_dups": counts["skipped"],
        "failed_count": counts["failed"],
        "best_score": state.best_score,
        "eval_calls": state.ledger.eval_calls,
        "spent_usd": str(state.ledger.spent_usd),
        "archive_size": sum(map(len, archive.islands)),
        "providers_used": sorted(used),
        "failure_causes": dict(causes),
    }


def main() -> None:
    """Run the workflow on the run's inputs and print its summary for CAO."""
    emit_output(run_evolution(get_inputs()))


if __name__ == "__main__":
    main()
