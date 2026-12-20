"""Evolution agent as a CAO script workflow: a preflight brief, then mutate, score and gate.

``cao workflow run evolution_workflow`` drives it. One preflight agent step reads the target and
writes a brief. Each generation then asks a mutator agent, the providers taking turns, to change
``target_file`` in a fresh git worktree. The AB-MCTS controller decides whether an attempt starts
from the baseline (GEN) or refines an accepted candidate (CONT), and the island archive skips
diffs it has seen. A candidate is accepted only if the public evaluator passes it and the hidden
holdout gate finds a gain larger than noise; its diff is then kept as a patch file.

The run saves its state after every generation, so ``cao workflow resume`` goes on from there.
"""

import os
import shlex
import sys
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

from cao_workflow import ShimError, emit_output, get_inputs, step

# cao workflow run executes a copy of this file from a scratch folder, so the kit_dir input names
# the folder of the sibling modules. A direct run finds them next to this file.
KIT_DIR = get_inputs().get("kit_dir") or str(Path(__file__).resolve().parent)
if KIT_DIR not in sys.path:
    sys.path.insert(0, KIT_DIR)

import strict_json
from archive import Candidate, IslandArchive, diff_fingerprint, finite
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
    "preflight_provider": {"type": "string", "required": False, "default": "mistral_vibe"},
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


def _mutate(step: Step, inputs: dict, gen: int, sel: Selection, task: str, cwd: Path) -> str:
    """Ask the generation's mutator agent to change the target in a candidate checkout.

    The prompt is the task, then the parent if the attempt refines one, then the inspirations.
    It depends only on saved data, so a resumed run writes the same prompt again.

    :param step: the shim's ``step``, or a stand-in.
    :param inputs: the run inputs; the providers and agents take turns by generation.
    :param gen: the generation.
    :param sel: the controller's selection.
    :param task: what every mutator is asked to do, with the preflight brief.
    :param cwd: the candidate checkout, where the agent works.
    :returns: the last line of the agent's reply, at most 200 characters.
    """
    if sel.parent_id:
        task += f"\nThe checkout already holds candidate {sel.parent_id}. Refine it."
    for c in sel.inspirations:
        task += f"\nCandidate {c.candidate_id} scored {c.score:.4f}: {c.patch_summary}"
    handle = step(
        _pick(inputs["mutator_providers"], gen),
        _pick(inputs["mutator_agents"], gen),
        task,
        recovery="manual",  # its checkout is gone afterwards, so a re-run needs a person
        step_id=f"mutate_g{gen}_i{sel.island}",
        timeout=float(inputs["mutator_timeout_s"]),
        working_directory=str(cwd),
    )
    return (handle.output or "").strip().rpartition("\n")[2][:200]


def _load_search(path: Path) -> tuple[IslandArchive, ABMCTSController, int]:
    """Read the search checkpoint that :func:`run_evolution` writes, and refuse anything else.

    :param path: the search checkpoint file.
    :returns: the archive, the controller, and the generations since the best score last rose.
    :raises ValueError: if the file is not strict JSON or its content is invalid.
    """
    data = strict_json.loads(path.read_bytes())
    if type(data) is not dict or data.keys() != {"archive", "controller", "stale"}:
        raise ValueError(f"{path}: invalid search checkpoint")
    archive = IslandArchive.from_dict(data["archive"])
    controller = ABMCTSController.from_dict(data["controller"], archive.num_islands)
    return archive, controller, data["stale"]


def run_evolution(
    inputs: dict, *, step_fn: Step | None = None, clock: Callable[[], float] = time.monotonic
) -> dict:
    """Run the evolution loop until a stopper fires, and summarise the run.

    After each generation the state file is saved, then the search checkpoint next to it:
    archive, controller and plateau count. The state file is also saved before each agent
    step, so an open hold survives a crash. A resumed run, one whose state file exists, bills
    a hold that a crash left open in full, as its spend is unknown, and then makes the same
    choice as the crashed run, so CAO can replay or halt the interrupted step. A run without
    a search checkpoint, which only a run that ended no generation lacks, searches afresh.
    The budget caps and islands of a resumed run come from the saved files. The counts in the
    summary cover this call; the generations, eval calls, spend and best score the whole run.

    :param inputs: the run inputs; a missing one takes its default from :data:`INPUTS`.
    :param step_fn: stand-in for the shim's ``step``, for tests.
    :param clock: monotonic clock of the wall-clock stopper.
    :returns: the summary, as JSON-compatible data.
    :raises ShimHTTPError: on a 409 from CAO, a halt or a divergence, for CAO to resolve.
    """
    start = clock()
    inputs = {name: decl["default"] for name, decl in INPUTS.items() if "default" in decl} | inputs
    agent_step = step_fn or step
    repo, state_path = Path(inputs["repo_dir"]).resolve(), Path(inputs["state_path"]).resolve()
    search_path = state_path.with_suffix(".search.json")
    patches = state_path.with_suffix(".patches")
    patches.mkdir(parents=True, exist_ok=True)
    task = (
        f"Improve {inputs['target_file']} in this git checkout; `{inputs['public_eval_cmd']}` "
        "scores it, higher is better. Change only that file, and do not commit. End your reply "
        "with one line that says what you changed. The diff of each accepted candidate is in "
        f"{patches}, as <candidate>.diff.\nA first review says:\n"
        + _preflight(agent_step, inputs, repo)
    )
    public_cmd = shlex.split(inputs["public_eval_cmd"])
    # The judge files that the public command names are protected, with digests from repo.
    judged = [arg for arg in public_cmd if not Path(arg).is_absolute() and (repo / arg).is_file()]
    manifest = EvaluatorManifest(repo, judged)
    public = BoundedEvaluator(public_cmd, EVAL_TIMEOUT_S)
    gate = HoldoutGate(BoundedEvaluator(shlex.split(inputs["holdout_eval_cmd"]), EVAL_TIMEOUT_S))
    hold = inputs["attempt_hold_usd"]
    ledger = BudgetLedger(inputs["max_eval_calls"], inputs["max_usd"])
    state = EvolutionState.load(state_path) if state_path.exists() else EvolutionState(ledger)
    if search_path.exists():
        archive, controller, stale = _load_search(search_path)
    else:
        archive = IslandArchive(inputs["num_islands"], MAX_PER_ISLAND, inputs["migrate_every"])
        controller, stale = ABMCTSController(inputs["seed"]), 0
    for attempt_id, held in list(state.ledger.reserved.items()):
        state.ledger.settle(attempt_id, held)
    stoppers = (inputs["max_generations"], inputs["wall_clock_s"], inputs["plateau_generations"])
    policy, first, counts = StopPolicy(*stoppers, hold), state.generation, Counter[str]()
    with WorktreeManager(repo, Path(inputs["work_base"])) as manager:
        while not (reason := policy.check(state.generation, clock() - start, stale, state.ledger)):
            gen = state.generation
            sel = controller.select(gen % archive.num_islands, archive)
            cid, diff, summary, result, decision = f"g{gen}-i{sel.island}", "", "", None, None
            try:
                with manager.candidate(cid) as checkout, state.ledger.attempt(cid, hold):
                    state.save(state_path)  # the open hold survives a crash
                    if sel.parent_id:
                        manager.apply(checkout, patches / f"{sel.parent_id}.diff")
                    summary = _mutate(agent_step, inputs, gen, sel, task, checkout)
                    diff = manager.diff(checkout, inputs["target_file"])
                    if diff and not archive.has_diff(diff_fingerprint(diff)):
                        manifest.verify(checkout)
                        state.ledger.charge_eval_call()
                        result = public.run(checkout)
                        decision = gate.compare(repo, checkout) if result.passed else None
                accepted = decision is not None and decision.accepted
                status = "skipped" if result is None else "accepted" if accepted else "rejected"
            except (ShimError, WorktreeError, EvaluationError, IntegrityError) as exc:
                if getattr(exc, "status", None) == 409:
                    raise  # a halt or a divergence is for CAO and a person to resolve
                status, result, decision = "failed", None, None
            counts[status] += 1
            score = result.score if result else 0.0
            holdout = decision.candidate_mean if decision else None
            reward, best = min(max(score, 0.0), 1.0), state.best_score
            improved = status == "accepted" and (best is None or holdout > best)
            controller.update(sel.parent_id, sel.island, sel.action, reward, improved)
            metrics = {k: v for k, v in result.metrics.items() if finite(v)} if result else {}
            if status != "skipped":
                head = (cid, sel.parent_id, sel.island, score, holdout, diff_fingerprint(diff))
                archive.add(Candidate(*head, metrics, summary, status, hold))
            if status == "accepted":
                (patches / f"{cid}.diff").write_bytes(os.fsencode(diff))
            state.best_score, stale = (holdout, 0) if improved else (best, stale + 1)
            state.generation += 1
            if state.generation % archive.migrate_every == 0:
                archive.migrate()
            state.save(state_path)  # first, so a crash before the next save loses no spend
            search = dict(archive=archive.to_dict(), controller=controller.to_dict(), stale=stale)
            strict_json.save(search_path, search)
    mutators = {_pick(inputs["mutator_providers"], g) for g in range(first, state.generation)}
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
        "providers_used": sorted({inputs["preflight_provider"], *mutators}),
    }


def main() -> None:
    """Run the workflow on the run's inputs and print its summary for CAO."""
    emit_output(run_evolution(get_inputs()))


if __name__ == "__main__":
    main()
