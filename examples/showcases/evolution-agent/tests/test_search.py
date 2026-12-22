"""Tests of the evolution search: island archive, AB-MCTS controller and workflow driver.

The workflow tests drive real git repos and the fixture judges; only the agent steps are stubbed.
"""

import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import evolution_workflow
import pytest
import strict_json
from archive import Candidate, IslandArchive, fingerprint
from controller import ABMCTSController, Selection, StopPolicy
from state import BudgetLedger, EvolutionState
from test_core import FIXTURE, GENUINE, OVERFIT, PUBLIC, git, init_repo
from worktree import WorktreeError, WorktreeManager

from cao_workflow import ShimError, ShimHTTPError
from cao_workflow.models import StepHandle
from cli_agent_orchestrator.constants import WORKFLOW_NAME_RE


def fp(text: str) -> str:
    """The fingerprint of target.py holding ``text``."""
    return fingerprint("target.py", "100644", text.encode())


def cand(cid, island=0, score=0.5, status="accepted", metrics=None, diff=None) -> Candidate:
    """A candidate whose fingerprint is that of target.py holding ``diff``, or its own id."""
    return Candidate(
        cid, None, island, score, None, fp(diff or cid), metrics or {}, cid, status, "0.25"
    )


def ids(candidates) -> set[str]:
    """The candidate ids in ``candidates``."""
    return {c.candidate_id for c in candidates}


# --- archive.py -----------------------------------------------------------------------


def test_fingerprint_is_the_same_for_text_with_lf_crlf_or_cr_line_endings():
    """The same text change with other line endings is a duplicate; other content is not."""
    lf = b"def is_prime(n):\n    return n > 1\n"
    crlf, cr = lf.replace(b"\n", b"\r\n"), lf.replace(b"\n", b"\r")
    assert fingerprint("target.py", "100644", crlf) == fingerprint("target.py", "100644", lf)
    assert fingerprint("target.py", "100644", cr) == fingerprint("target.py", "100644", lf)
    assert fingerprint("target.py", "100644", lf.replace(b"1", b"2")) != fp(lf.decode())


def test_fingerprint_keeps_binary_bytes_and_tells_paths_and_modes_apart():
    """Content with a NUL byte is hashed as it is; another path or mode is another change."""
    assert fingerprint("a.bin", "100644", b"\0\r\n") != fingerprint("a.bin", "100644", b"\0\n")
    assert fp("x\n") != fingerprint("other.py", "100644", b"x\n")
    assert fp("x\n") != fingerprint("target.py", "100755", b"x\n")
    assert fingerprint("target.py", "deleted", b"") != fp("")


def test_every_status_registers_its_diff_for_dedup():
    """Accepted, rejected and failed candidates all register their fingerprint for dedup."""
    archive = IslandArchive(num_islands=2, max_per_island=4, migrate_every=2)
    for i, status in enumerate(("accepted", "rejected", "failed")):
        archive.add(cand(f"c{i}", island=i % 2, status=status, diff=f"diff {i}"))
    assert all(archive.has_diff(fp(f"diff {i}")) for i in range(3))
    assert not archive.has_diff(fp("never seen"))


@pytest.mark.parametrize(
    "change",
    [
        {"island": 2},
        {"island": -1},
        {"island": True},
        {"status": "pending"},
        {"score": math.nan},
        {"score": math.inf},
        {"score": 10**400},
        {"score": "0.5"},
        {"score": True},
        {"holdout_score": -math.inf},
        {"metrics": {"speed": math.nan}},
        {"metrics": {7: 1.0}},
        {"candidate_id": 7},
        {"parent_id": 3},
        {"cost_usd": 0.25},
    ],
)
def test_add_refuses_an_invalid_candidate_and_registers_nothing(change):
    """An invalid candidate is refused, and the islands and seen fingerprints stay as they were."""
    archive = IslandArchive(num_islands=2, max_per_island=4, migrate_every=2)
    with pytest.raises(ValueError):
        archive.add(replace(cand("c"), **change))
    assert not archive.has_diff(cand("c").diff_sha256)
    assert archive.islands == [[], []]


def test_pareto_front_holds_the_non_dominated_accepted_candidates():
    """The front holds the accepted candidates that no other one beats on score and the metrics."""
    archive = IslandArchive(num_islands=1, max_per_island=8, migrate_every=2)
    for c in (
        cand("fast", score=0.9, metrics={"speed": 0.1}),
        cand("balanced", score=0.8, metrics={"speed": 0.5}),
        cand("dominated", score=0.7, metrics={"speed": 0.4}),
        cand("no-speed", score=0.85),  # a missing key counts as the worst value
        cand("rejected", score=1.0, metrics={"speed": 1.0}, status="rejected"),
    ):
        archive.add(c)
    assert ids(archive.pareto_front(0)) == {"fast"}
    assert ids(archive.pareto_front(0, ["speed"])) == {"fast", "balanced"}


def test_trimming_keeps_the_elite_and_drops_failed_then_rejected_then_weak_candidates():
    """A full island drops failed, then rejected, then weak candidates; their fingerprints stay."""
    archive = IslandArchive(num_islands=1, max_per_island=3, migrate_every=2)
    for c in (cand("best", score=0.9), cand("weak", score=0.2), cand("lost", 0, 0.0, "failed")):
        archive.add(c)
    archive.add(cand("overfit", score=0.95, status="rejected"))
    assert ids(archive.islands[0]) == {"best", "weak", "overfit"}
    archive.add(cand("good", score=0.6))
    assert ids(archive.islands[0]) == {"best", "weak", "good"}
    archive.add(cand("better", score=0.7))
    assert ids(archive.islands[0]) == {"best", "good", "better"}
    assert all(archive.has_diff(fp(c)) for c in ("lost", "overfit", "weak"))


def test_pareto_elites_stay_even_past_the_cap():
    """Candidates on the Pareto front stay, even when they hold the island above its cap."""
    archive = IslandArchive(num_islands=1, max_per_island=1, migrate_every=2)
    archive.add(cand("tie-a", score=0.9))
    archive.add(cand("tie-b", score=0.9))
    archive.add(cand("worse", score=0.1))
    assert ids(archive.islands[0]) == {"tie-a", "tie-b"}


def test_inspirations_are_the_top_elite_then_a_spread_of_the_rest():
    """Inspirations are the best accepted candidate, then others spread over the rank order."""
    archive = IslandArchive(num_islands=2, max_per_island=8, migrate_every=2)
    for i, score in enumerate((0.9, 0.8, 0.7, 0.6, 0.5)):
        archive.add(cand(f"e{i}", score=score))
    archive.add(cand("overfit", score=1.0, status="rejected"))
    archive.add(cand("elsewhere", island=1, score=1.0))

    def pick(**kwargs):
        """List the ids of the inspirations of island 0 for these arguments."""
        return [c.candidate_id for c in archive.sample_inspirations(0, **kwargs)]

    assert pick() == ["e0", "e4"]
    assert pick(exclude_id="e0", k=3) == ["e1", "e2", "e4"]
    assert pick(k=10) == ["e0", "e1", "e2", "e3", "e4"]
    assert pick(k=0) == [] and archive.sample_inspirations(1, exclude_id="elsewhere") == ()


def test_ring_migration_copies_each_best_elite_once_and_skips_known_diffs():
    """Each island's best goes to the next island once, unless that island has its fingerprint."""
    archive = IslandArchive(num_islands=3, max_per_island=8, migrate_every=2)
    archive.add(cand("a", island=0, score=0.9))
    archive.add(cand("a-weak", island=0, score=0.1))
    archive.add(cand("b", island=1, score=0.5))
    archive.add(cand("b-overfit", island=1, score=1.0, status="rejected"))
    archive.add(cand("c", island=2, score=0.3, diff="b"))  # island 2 already holds b's diff
    assert archive.migrate() == 2  # a to island 1, c to island 0; b stays out of island 2
    assert ids(archive.islands[0]) == {"a", "a-weak", "c"}
    assert ids(archive.islands[1]) == {"b", "b-overfit", "a"}
    assert ids(archive.islands[2]) == {"c"}
    migrant = next(c for c in archive.islands[1] if c.candidate_id == "a")
    assert migrant == replace(archive.islands[0][0], island=1)
    assert IslandArchive(num_islands=1, max_per_island=8, migrate_every=2).migrate() == 0


def test_migration_counts_only_the_copies_that_the_next_island_keeps():
    """A copy that trimming drops at once from a full island is not counted as moved."""
    archive = IslandArchive(num_islands=2, max_per_island=1, migrate_every=2)
    archive.add(cand("weak", island=0, score=0.4))
    archive.add(cand("strong", island=1, score=0.9))
    assert archive.migrate() == 1  # weak's copy loses island 1 to strong at once
    assert ids(archive.islands[0]) == ids(archive.islands[1]) == {"strong"}


def sample_archive() -> IslandArchive:
    """An archive with every status, a parent link, a holdout score and a trimmed-away diff."""
    archive = IslandArchive(num_islands=2, max_per_island=2, migrate_every=3)
    archive.add(replace(cand("root", score=0.7), holdout_score=0.8, metrics={"correct": 35.0}))
    archive.add(replace(cand("child", island=1, score=0.9), parent_id="root", holdout_score=1.0))
    archive.add(cand("lost", island=1, score=0.0, status="failed"))
    archive.add(cand("trimmed", island=1, score=0.1, status="rejected"))
    return archive


def test_checkpoint_round_trips_through_strict_json():
    """An archive survives to_dict, strict JSON and from_dict, its seen fingerprints too."""
    archive = sample_archive()
    data = strict_json.loads(json.dumps(archive.to_dict()).encode())
    loaded = IslandArchive.from_dict(data)
    assert loaded.to_dict() == archive.to_dict()
    assert loaded.has_diff(fp("trimmed"))
    assert loaded.islands[1][0].parent_id == "root"


@pytest.mark.parametrize(
    "corrupt",
    [
        lambda d: d.update(surprise=1),
        lambda d: d.pop("seen"),
        lambda d: d.update(max_per_island=0),
        lambda d: d.update(num_islands=3),
        lambda d: d.update(seen=[7]),
        lambda d: d["islands"].append([]),
        lambda d: d["islands"][0][0].update(surprise=1),
        lambda d: d["islands"][0][0].pop("metrics"),
        lambda d: d["islands"][0][0].update(status="pending"),
        lambda d: d["islands"][0][0].update(score=None),
        lambda d: d["islands"][0].append(d["islands"][1][0]),  # listed under the wrong island
        lambda d: d.update(islands=[{}, []]),
        lambda d: d["seen"].clear(),  # to_dict lists the diff of every candidate it holds
    ],
)
def test_checkpoint_load_refuses_corrupt_data(corrupt):
    """from_dict refuses each kind of corrupt archive data with a ValueError."""
    data = json.loads(json.dumps(sample_archive().to_dict()))
    corrupt(data)
    with pytest.raises(ValueError):
        IslandArchive.from_dict(data)


def test_checkpoint_load_refuses_seen_entries_that_are_not_text_even_in_an_empty_archive():
    """An empty archive writes back any sorted list, so the types of seen are checked first."""
    data = IslandArchive(num_islands=1, max_per_island=8, migrate_every=2).to_dict()
    with pytest.raises(ValueError, match="seen"):
        IslandArchive.from_dict(data | {"seen": [7]})


# --- controller.py --------------------------------------------------------------------


def two_elites() -> IslandArchive:
    """One island with two accepted candidates, a and b."""
    archive = IslandArchive(num_islands=1, max_per_island=8, migrate_every=2)
    archive.add(cand("a", score=0.6))
    archive.add(cand("b", score=0.3))
    return archive


def picks(controller: ABMCTSController, archive: IslandArchive, n: int) -> list[tuple]:
    """Run ``n`` selections on island 0, each followed by a failed update."""
    out = []
    for _ in range(n):
        sel = controller.select(0, archive)
        controller.update(sel.parent_id, 0, sel.action, 0.0, improved=False)
        out.append((sel.action, sel.parent_id))
    return out


def test_thompson_selection_repeats_for_a_seed_and_pits_gen_against_cont():
    """One seed repeats its draws, another seed differs, and GEN and CONT arms are both drawn."""
    archive = two_elites()
    first, again, other = (picks(ABMCTSController(seed), archive, 30) for seed in (7, 7, 8))
    assert first == again
    assert first != other
    assert {pick for pick in first} == {("GEN", None), ("CONT", "a"), ("CONT", "b")}


def test_selection_carries_inspirations_without_its_parent():
    """A selection brings k inspirations from its island, and never its parent among them."""
    archive = two_elites()
    archive.add(cand("c", score=0.2))
    controller = ABMCTSController(seed=0)
    for _ in range(20):
        sel = controller.select(0, archive, inspiration_k=2)
        assert sel.island == 0 and len(sel.inspirations) == 2
        assert (sel.action == "GEN") == (sel.parent_id is None)
        assert sel.parent_id not in ids(sel.inspirations)


def test_an_attempt_without_improvement_counts_as_a_failure_of_its_arm():
    """A high reward without an improvement counts as a failure, so that arm is drawn less."""
    archive = two_elites()
    rewarded, penalised = ABMCTSController(seed=3), ABMCTSController(seed=3)
    for controller, improved in ((rewarded, True), (penalised, False)):
        controller.select(0, archive)  # opens the CONT arm of a at Beta(0.5 + 0.6, 0.5 + 0.4)
        for _ in range(20):
            controller.update("a", 0, "CONT", 0.9, improved=improved)
    assert rewarded.cont_arms["a"] == pytest.approx([1.1 + 18, 0.9 + 2])
    assert penalised.cont_arms["a"] == pytest.approx([1.1, 0.9 + 20])
    chosen = {
        c: [c.select(0, archive).parent_id for _ in range(50)].count("a")
        for c in (rewarded, penalised)
    }
    assert chosen[rewarded] > 30 > 10 > chosen[penalised]


def test_failed_gen_attempts_hand_the_island_to_cont():
    """After many failed GEN attempts, an island draws CONT almost every time."""
    archive = two_elites()
    controller = ABMCTSController(seed=4)
    for _ in range(30):
        controller.update(None, 0, "GEN", 0.0, improved=False)
    assert controller.gen_arms[0] == [0.5, 30.5]
    assert [controller.select(0, archive).action for _ in range(50)].count("CONT") >= 45


@pytest.mark.parametrize("score", [-0.1, 1.5, math.nan])
def test_update_refuses_a_score_outside_zero_to_one(score):
    """update refuses a reward below 0, above 1, or NaN."""
    with pytest.raises(ValueError):
        ABMCTSController(seed=0).update(None, 0, "GEN", score, improved=True)


def test_controller_checkpoint_resumes_the_same_draws():
    """A controller restored from its checkpoint makes the same draws as the original."""
    archive = two_elites()
    controller = ABMCTSController(seed=5)
    picks(controller, archive, 4)
    resumed = ABMCTSController.from_dict(
        strict_json.loads(json.dumps(controller.to_dict()).encode()), num_islands=1
    )
    assert picks(resumed, archive, 10) == picks(controller, archive, 10)


def test_controller_checkpoint_is_a_copy_that_later_draws_and_updates_leave_alone():
    """A checkpoint taken before a draw still describes the controller as it was then."""
    archive = two_elites()
    controller = ABMCTSController(seed=5)
    picks(controller, archive, 2)
    saved = controller.to_dict()
    before = json.dumps(saved)
    picks(controller, archive, 3)
    controller.update("a", 0, "CONT", 1.0, improved=True)
    assert json.dumps(saved) == before


@pytest.mark.parametrize(
    "corrupt",
    [
        lambda d: d.update(surprise=1),
        lambda d: d.pop("rng"),
        lambda d: d["gen_arms"].update({"0": [0.5]}),
        lambda d: d["gen_arms"].update({"x": [0.5, 0.5]}),
        lambda d: d["gen_arms"].update({"00": [0.5, 0.5]}),  # would collide with island 0
        lambda d: d["gen_arms"].update({"-1": [0.5, 0.5]}),
        lambda d: d["gen_arms"].update({"1": [0.5, 0.5]}),  # the run has one island
        lambda d: d["cont_arms"].update(a=[0.5, -1.0]),
        lambda d: d["cont_arms"].update(a=[0.5, 10**400]),
        lambda d: d.update(rng=[3, [1, 2], None]),
    ],
)
def test_controller_checkpoint_load_refuses_corrupt_data(corrupt):
    """from_dict refuses each kind of corrupt controller data with a ValueError."""
    controller = ABMCTSController(seed=5)
    picks(controller, two_elites(), 3)
    data = json.loads(json.dumps(controller.to_dict()))
    corrupt(data)
    with pytest.raises(ValueError):
        ABMCTSController.from_dict(data, num_islands=1)


POLICY = StopPolicy(
    max_generations=10, wall_clock_s=60, plateau_generations=4, attempt_hold_usd="0.25"
)


@pytest.mark.parametrize(
    "generation, elapsed_s, stale, ledger, reason",
    [
        (0, 60.0, 0, {}, "wall_clock"),
        (10, 0.0, 0, {}, "max_generations"),
        (3, 0.0, 4, {}, "plateau"),
        (3, 0.0, 0, {"eval_calls": 5}, "budget"),
        (3, 0.0, 0, {"spent_usd": "0.75000000001"}, "budget"),
        (3, 0.0, 0, {"reserved": {"open": "0.76"}}, "budget"),  # an open hold counts
        (3, 0.0, 0, {"spent_usd": "0.75", "eval_calls": 4}, None),  # both fit exactly
    ],
)
def test_stop_policy_names_the_stopper_that_fires(generation, elapsed_s, stale, ledger, reason):
    """check names the stopper that fires, or None, and spends nothing."""
    budget = BudgetLedger(max_eval_calls=5, max_usd="1.00", **ledger)
    before = replace(budget, reserved=dict(budget.reserved))
    assert POLICY.check(generation, elapsed_s, stale, budget) == reason
    assert budget == before  # checking spends nothing


# --- evolution_workflow.py ------------------------------------------------------------

BRIEF = "is_prime calls every odd number prime."
REPLAYED = object()  # an action: CAO replays the step's stored result, and nothing runs


def halt() -> ShimHTTPError:
    """A fresh 409 from CAO: the run halts until a person decides."""
    return ShimHTTPError(409, '{"detail": {"kind": "decision_required"}}')


class Agents:
    """Stand-in for the shim's ``step``: records each call and plays one action per generation.

    :param actions: what each generation's mutator does: code to write to target.py, a callable
        that gets the checkout, ``None`` to change nothing, an exception to raise, or
        :data:`REPLAYED`.
    """

    def __init__(self, actions: list) -> None:
        """Keep the actions; the class lists the parameters."""
        self.actions, self.calls = actions, []

    def __call__(self, provider, agent, prompt, *, recovery, step_id, timeout, working_directory):
        """Record the call, then answer the preflight or play the generation's action."""
        checkout = Path(working_directory)
        call = {"provider": provider, "agent": agent, "prompt": prompt, "recovery": recovery}
        self.calls.append(call | {"step_id": step_id, "seen": (checkout / "target.py").read_text()})
        assert re.fullmatch(WORKFLOW_NAME_RE, step_id) and timeout > 0
        if step_id == "preflight":
            return StepHandle(step_id, "t-0", BRIEF, "completed")
        action = self.actions[int(re.fullmatch(r"mutate_g(\d+)_i\d+", step_id)[1])]
        if isinstance(action, Exception):
            raise action
        if callable(action):
            action(checkout)
        elif isinstance(action, str):
            (checkout / "target.py").write_text(action)
        output = f"Read the brief.\nRewrote is_prime in {step_id}."
        return StepHandle(step_id, "t-1", output, "done", replayed=action is REPLAYED)

    def mutations(self) -> list[dict]:
        """The recorded mutator calls, in order."""
        return [call for call in self.calls if call["step_id"] != "preflight"]


def committer(repo: Path):
    """An action that commits to the source repo while the agent works, as a person might."""

    def commit(checkout):
        """Commit a new file to ``repo``, not to the checkout."""
        (repo / "notes.txt").write_text("moved on\n")
        git(repo, "add", "notes.txt")
        git(repo, "commit", "-qm", "moved on")

    return commit


def run_inputs(tmp_path: Path, repo: Path, **changes) -> dict:
    """Inputs of a run on the fixture repo, with its files and worktrees under ``tmp_path``."""
    return {
        "repo_dir": str(repo),
        "work_base": str(tmp_path / "wt"),
        "state_path": str(tmp_path / "run" / "state.json"),
        "target_file": "target.py",
        "public_eval_cmd": shlex.join([sys.executable, "-I", "eval_public.py"]),
        "holdout_eval_cmd": shlex.join([sys.executable, "-I", str(FIXTURE / "eval_holdout.py")]),
        "max_generations": 7,
        "max_eval_calls": 10,
        "max_usd": "5.00",
        "attempt_hold_usd": "0.25",
        "num_islands": 2,
        "migrate_every": 2,
        "seed": 1,
        **changes,
    }


def copy_judges(folder: Path) -> Path:
    """Copy the fixture's holdout judge and the public judge that it loads into ``folder``."""
    folder.mkdir(parents=True)
    for name in ("eval_holdout.py", "eval_public.py"):
        shutil.copy(FIXTURE / name, folder / name)
    return folder


def checkpoint(root: Path, name: str = "state.json") -> tuple[EvolutionState, IslandArchive, int]:
    """The state, archive and plateau count that the run under ``root`` saved last."""
    data = strict_json.loads((root / "run" / name).read_bytes())
    search = data["search"]
    archive = IslandArchive.from_dict(search["archive"])
    return EvolutionState.from_dict(data["state"]), archive, search["stale"]


def edit_search(root: Path, **changes) -> None:
    """Change fields of the search that the run under ``root`` saved."""
    path = root / "run" / "state.json"
    data = json.loads(path.read_text())
    data["search"].update(changes)
    path.write_text(json.dumps(data))


def calls(agents: Agents, root: Path) -> list[tuple]:
    """The mutator calls as (step id, prompt, target seen), with the run folder masked."""
    masked = (c["prompt"].replace(str(root), "<root>") for c in agents.mutations())
    return [(c["step_id"], p, c["seen"]) for c, p in zip(agents.mutations(), masked)]


def test_a_run_skips_repeats_rejects_overfit_bills_failures_and_accepts_a_real_fix(tmp_path):
    """Seven generations with every outcome, checked in the summary, calls, archive and files."""
    repo = init_repo(tmp_path / "src")
    baseline = (repo / "target.py").read_text()
    agents = Agents([OVERFIT, OVERFIT, ShimError("terminal lost"), GENUINE, None, None, None])
    inputs = run_inputs(tmp_path, repo, mutator_agents="dev-a,dev-b,dev-c")
    summary = evolution_workflow.run_evolution(inputs, step_fn=agents)

    assert summary == {
        "stop_reason": "max_generations",
        "generations": 7,
        "accepted_count": 1,  # the real fix of generation 3
        "skipped_dups": 4,  # generation 1 repeats 0's diff; 4 to 6 add nothing new
        "failed_count": 1,  # the shim error of generation 2
        "best_score": 1.0,
        "eval_calls": 2,  # only generations 0 and 3 reached the public evaluator
        "spent_usd": "1.75",  # each dispatched step is billed its whole hold, the failed one too
        "archive_size": 4,  # 0 rejected, 2 failed, 3 accepted, 3 migrated to island 0
        "providers_used": ["claude_code", "codex"],
        "failure_causes": {"ShimError": 1},
    }
    preflight, mutations = agents.calls[0], agents.mutations()
    assert len(agents.calls) == 8 and preflight["step_id"] == "preflight"
    assert (preflight["provider"], preflight["recovery"]) == ("claude_code", "idempotent")
    assert [c["step_id"] for c in mutations] == [f"mutate_g{g}_i{g % 2}" for g in range(7)]
    assert {c["recovery"] for c in mutations} == {"manual"}
    assert [c["provider"] for c in mutations] == ["claude_code", "codex"] * 3 + ["claude_code"]
    assert [c["agent"] for c in mutations] == ["dev-a", "dev-b", "dev-c"] * 2 + ["dev-a"]
    assert all(BRIEF in c["prompt"] and "scores it from 0 to 1" in c["prompt"] for c in mutations)
    # A refinement starts from the accepted fix; every other attempt from the baseline.
    refined = [c for c in mutations if "already holds candidate g3-i1" in c["prompt"]]
    assert refined and all(c["seen"] == GENUINE for c in refined)
    assert all(c["seen"] == baseline for c in mutations if c not in refined)

    state, archive, _ = checkpoint(tmp_path)
    assert (state.generation, state.best_score, state.ledger.reserved) == (7, 1.0, {})
    by_id = {c.candidate_id: c for members in archive.islands for c in members}
    assert by_id["g0-i0"].status == "rejected" and by_id["g0-i0"].score == 1.0  # overfit
    assert by_id["g0-i0"].holdout_score < 1.0 and by_id["g2-i0"].status == "failed"
    assert by_id["g3-i1"].status == "accepted" and by_id["g3-i1"].holdout_score == 1.0
    assert by_id["g3-i1"].patch_summary == "Rewrote is_prime in mutate_g3_i1."
    assert {c.cost_usd for c in by_id.values()} == {"0.25"}
    assert sorted(os.listdir(tmp_path / "run")) == ["state.json", "state.json.patches"]
    assert os.listdir(tmp_path / "run" / "state.json.patches") == ["g3-i1.diff"]
    assert os.listdir(tmp_path / "wt") == []  # every candidate worktree is gone
    with WorktreeManager(repo, tmp_path / "check") as manager:
        with manager.candidate("replay") as checkout:
            manager.apply(checkout, tmp_path / "run" / "state.json.patches" / "g3-i1.diff")
            assert (checkout / "target.py").read_text() == GENUINE


def test_a_cao_halt_is_billed_nothing_and_saved_before_it_propagates(tmp_path):
    """A 409 releases the open hold, a repeated halt adds nothing, and a resume repeats the step."""
    repo = init_repo(tmp_path / "src")
    inputs = run_inputs(tmp_path, repo, max_generations=2)
    for _ in range(2):  # a halt, then the same halt again on a resume
        stop = halt()
        halted = Agents([stop])
        with pytest.raises(ShimHTTPError) as raised:
            evolution_workflow.run_evolution(inputs, step_fn=halted)
        assert raised.value is stop
        state = checkpoint(tmp_path)[0]
        assert (state.generation, state.ledger.reserved, state.ledger.spent_usd) == (0, {}, 0)
    resumed = Agents([None, REPLAYED])  # a person allowed the rerun; CAO replays step 2
    summary = evolution_workflow.run_evolution(inputs, step_fn=resumed)
    assert calls(resumed, tmp_path)[0] == calls(halted, tmp_path)[0]
    assert (summary["generations"], summary["spent_usd"]) == (2, "0.25")  # the rerun alone
    assert str(checkpoint(tmp_path)[0].ledger.spent_usd) == summary["spent_usd"]


def test_a_crash_hold_is_billed_once_and_saved_even_if_the_resume_stops_at_once(tmp_path):
    """The hold that a crash left open is billed in full on resume, saved, and not billed again."""
    repo = init_repo(tmp_path / "src")
    inputs = run_inputs(tmp_path, repo, max_usd="0.25")  # room for one hold
    with pytest.raises(RuntimeError):  # no handler in the workflow catches it: a crash
        evolution_workflow.run_evolution(inputs, step_fn=Agents([RuntimeError("killed")]))
    assert checkpoint(tmp_path)[0].ledger.reserved == {"g0-i0": Decimal("0.25")}
    for _ in range(2):
        summary = evolution_workflow.run_evolution(inputs, step_fn=Agents([]))
        ledger = checkpoint(tmp_path)[0].ledger
        assert (summary["stop_reason"], summary["generations"]) == ("budget", 0)
        assert (summary["spent_usd"], str(ledger.spent_usd), ledger.reserved) == (
            "0.25",
            "0.25",
            {},
        )


def test_a_replay_is_saved_as_free_before_the_diff_so_a_crash_there_bills_nothing(
    tmp_path, monkeypatch
):
    """After a skip decision CAO replays the step: its release is saved before the diff runs."""
    repo = init_repo(tmp_path / "src")
    inputs = run_inputs(tmp_path, repo, max_generations=1, max_usd="0.50")
    real_diff, crashes = WorktreeManager.diff, [True] * 3

    def diff(manager, path, target):
        """Die in git diff the first three times, as a killed driver would."""
        if crashes and crashes.pop():
            raise RuntimeError("killed in git diff")
        return real_diff(manager, path, target)

    monkeypatch.setattr(WorktreeManager, "diff", diff)
    with pytest.raises(RuntimeError):  # the step ran, and the driver died before its save
        evolution_workflow.run_evolution(inputs, step_fn=Agents([GENUINE]))
    for _ in range(2):  # a person chose skip: CAO replays the step, and the driver dies again
        with pytest.raises(RuntimeError):
            evolution_workflow.run_evolution(inputs, step_fn=Agents([REPLAYED]))
        ledger = checkpoint(tmp_path)[0].ledger
        assert (ledger.reserved, ledger.spent_usd) == ({}, Decimal("0.25"))
    agents = Agents([GENUINE])
    summary = evolution_workflow.run_evolution(inputs, step_fn=agents)
    assert (len(agents.mutations()), summary["spent_usd"]) == (1, "0.50")  # the next one fits


def test_the_eval_charge_is_saved_before_the_judges_run(tmp_path, monkeypatch):
    """A crash in the holdout gate leaves the eval call billed, so a resume cannot run another."""
    repo = init_repo(tmp_path / "src")
    inputs = run_inputs(tmp_path, repo, max_eval_calls=1)

    def crash(gate, baseline, candidate):
        """Die in the holdout gate, as a killed process would."""
        raise RuntimeError("killed in the holdout gate")

    monkeypatch.setattr(evolution_workflow.HoldoutGate, "compare", crash)
    with pytest.raises(RuntimeError):
        evolution_workflow.run_evolution(inputs, step_fn=Agents([GENUINE]))
    assert checkpoint(tmp_path)[0].ledger.eval_calls == 1
    patches = tmp_path / "run" / "state.json.patches"
    assert os.listdir(patches) == []  # the diff in scoring was never accepted
    resumed = Agents([REPLAYED])
    summary = evolution_workflow.run_evolution(inputs, step_fn=resumed)
    assert (summary["stop_reason"], summary["eval_calls"], resumed.mutations()) == ("budget", 1, [])
    assert sorted(os.listdir(tmp_path / "run")) == ["state.json", "state.json.patches"]
    assert os.listdir(patches) == []


def test_a_publication_cut_off_after_the_generation_save_is_finished_by_the_resume(
    tmp_path, monkeypatch
):
    """The saved generation names its accepted candidate, so a resume moves the staged diff."""
    repo = init_repo(tmp_path / "src")
    inputs = run_inputs(tmp_path, repo, num_islands=1)
    real, crashes = strict_json.save, [True]

    def save(path, data):
        """Write the checkpoint, then die once, right after the first generation's last write."""
        real(path, data)
        if data["state"]["generation"] == 1 and crashes and crashes.pop():
            raise RuntimeError("killed before the diff was published")

    monkeypatch.setattr(strict_json, "save", save)
    with pytest.raises(RuntimeError):
        evolution_workflow.run_evolution(inputs | {"max_generations": 1}, step_fn=Agents([GENUINE]))
    patches = tmp_path / "run" / "state.json.patches"
    assert os.listdir(patches) == []
    draw = ABMCTSController.select

    def refine(controller, island, archive, inspiration_k=2):
        """Draw as usual, then refine g0-i0, whose diff the cut-off drive never published."""
        draw(controller, island, archive, inspiration_k)
        return Selection("CONT", "g0-i0", island, ())

    monkeypatch.setattr(ABMCTSController, "select", refine)
    agents = Agents([None, None])
    summary = evolution_workflow.run_evolution(inputs | {"max_generations": 2}, step_fn=agents)
    assert ([c["seen"] for c in agents.mutations()], summary["failure_causes"]) == ([GENUINE], {})
    assert sorted(os.listdir(tmp_path / "run")) == ["state.json", "state.json.patches"]
    assert os.listdir(patches) == ["g0-i0.diff"]


@pytest.mark.parametrize("stray", ["state.json.patches/g0-i0.diff", "state.json.staged"])
def test_a_start_without_a_checkpoint_refuses_files_that_another_run_left(tmp_path, stray):
    """A patch or a staged diff with no checkpoint is another run's: no step runs, it stays."""
    repo, left = init_repo(tmp_path / "src"), tmp_path / "run" / stray
    left.parent.mkdir(parents=True)
    left.write_bytes(b"another run's diff\n")
    agents = Agents([None])  # a first generation that changes nothing once removed g0-i0.diff
    for _ in range(2):  # the refused start wrote nothing that the second one would resume
        with pytest.raises(ValueError, match="no checkpoint"):
            inputs = run_inputs(tmp_path, repo, max_generations=1)
            evolution_workflow.run_evolution(inputs, step_fn=agents)
    assert agents.calls == [] and left.read_bytes() == b"another run's diff\n"
    assert not (tmp_path / "run" / "state.json").exists()


@pytest.mark.parametrize("pending", ["../escape", "g5-i0", ["g0-i0"]])
def test_a_checkpoint_that_names_another_waiting_diff_is_refused(tmp_path, pending):
    """Only the last generation's candidate may wait to be published, so no path leaves .patches."""
    repo = init_repo(tmp_path / "src")
    inputs = run_inputs(tmp_path, repo, max_generations=1)
    evolution_workflow.run_evolution(inputs, step_fn=Agents([GENUINE]))
    path = tmp_path / "run" / "state.json"
    path.write_text(json.dumps(json.loads(path.read_text()) | {"pending": pending}))
    agents = Agents([None, None])
    with pytest.raises(ValueError, match="invalid pending"):
        evolution_workflow.run_evolution(inputs | {"max_generations": 2}, step_fn=agents)
    assert agents.calls == []


@pytest.mark.parametrize("lost", ["g0-i0", "g1-i1"])  # generation 1 ends with a migration
def test_a_failed_checkpoint_write_leaves_one_generation_that_a_resume_redoes(
    tmp_path, monkeypatch, lost
):
    """The resume chooses, dedups and scores as an unbroken run; the redone attempt bills again.

    Its hold and eval call were spent, and saved, before the generation's last write failed.
    """
    actions, repo = [GENUINE, OVERFIT, None, None], init_repo(tmp_path / "src")
    whole = Agents(actions)
    evolution_workflow.run_evolution(
        run_inputs(tmp_path / "a", repo, max_generations=4), step_fn=whole
    )
    inputs, real, failed = run_inputs(tmp_path / "b", repo, max_generations=4), strict_json.save, []

    def fail_once(path, data):
        """Fail the first write of a search that holds the lost generation's candidate."""
        archive = data["search"]["archive"] if "search" in data else data.get("archive")
        if not failed and archive and lost in json.dumps(archive):
            failed.append(path)
            raise OSError("disk full")
        real(path, data)

    monkeypatch.setattr(strict_json, "save", fail_once)
    with pytest.raises(OSError):
        evolution_workflow.run_evolution(inputs, step_fn=Agents(actions))
    resumed = Agents(actions)
    evolution_workflow.run_evolution(inputs, step_fn=resumed)
    assert calls(resumed, tmp_path / "b") == calls(whole, tmp_path / "a")[int(lost[1]) :]
    (state, archive, stale), (expected, unbroken, plateau) = (
        checkpoint(tmp_path / "b"),
        checkpoint(tmp_path / "a"),
    )
    assert (archive.to_dict(), stale, state.best_score) == (
        unbroken.to_dict(),
        plateau,
        expected.best_score,
    )
    assert state.ledger.spent_usd == expected.ledger.spent_usd + Decimal("0.25")
    assert state.ledger.eval_calls == expected.ledger.eval_calls + 1


def test_a_halt_after_a_contested_draw_resumes_with_the_choices_of_an_unbroken_run(tmp_path):
    """Halted at generation 2, where an accepted candidate competes, the resume decides alike."""
    actions, repo = [GENUINE, None, None, None, None], init_repo(tmp_path / "src")
    whole = Agents(actions)
    evolution_workflow.run_evolution(
        run_inputs(tmp_path / "a", repo, max_generations=5), step_fn=whole
    )
    inputs = run_inputs(tmp_path / "b", repo, max_generations=5)
    with pytest.raises(ShimHTTPError):
        evolution_workflow.run_evolution(inputs, step_fn=Agents([*actions[:2], halt()]))
    resumed = Agents(actions)
    evolution_workflow.run_evolution(inputs, step_fn=resumed)
    assert calls(resumed, tmp_path / "b") == calls(whole, tmp_path / "a")[2:]
    (state, archive, stale), (expected, unbroken, plateau) = (
        checkpoint(tmp_path / "b"),
        checkpoint(tmp_path / "a"),
    )
    assert (archive.to_dict(), stale) == (unbroken.to_dict(), plateau)
    assert state == expected  # a halt is billed nothing, so even the ledgers match


def test_a_cao_halt_survives_a_failing_cleanup_and_ends_the_run(tmp_path):
    """A cleanup error raised over a 409 stays attached as its context; nothing runs after."""
    repo = init_repo(tmp_path / "src")
    stop = halt()

    def tamper_then_halt(checkout):
        """Change the shared repo config, so the checkout's exit check fails, then halt."""
        git(repo, "remote", "add", "rogue", "https://example.invalid/r.git")
        raise stop

    agents = Agents([tamper_then_halt, None])
    with pytest.raises(ShimHTTPError) as raised:
        evolution_workflow.run_evolution(
            run_inputs(tmp_path, repo, max_generations=2), step_fn=agents
        )
    assert raised.value is stop and isinstance(raised.value.__context__, WorktreeError)
    assert len(agents.mutations()) == 1
    state = checkpoint(tmp_path)[0]
    assert (state.generation, state.ledger.reserved, state.ledger.spent_usd) == (0, {}, 0)


def test_a_checkpoint_serves_only_its_own_run_and_evaluation(tmp_path, monkeypatch):
    """Another CAO run, target or hidden judge on one state path is refused before preflight."""
    repo = init_repo(tmp_path / "src")
    monkeypatch.setenv("CAO_WORKFLOW_RUN_ID", "run-a")
    evolution_workflow.run_evolution(
        run_inputs(tmp_path, repo, max_generations=1), step_fn=Agents([None])
    )
    holdout = shlex.join([sys.executable, str(FIXTURE / "eval_holdout.py")])
    for run_id, change, field in (
        ("run-b", {}, "run_id"),
        ("run-a", {"target_file": "eval_public.py"}, "target_file"),
        ("run-a", {"holdout_eval_cmd": holdout}, "holdout_judge"),
    ):
        monkeypatch.setenv("CAO_WORKFLOW_RUN_ID", run_id)
        stranger = Agents([None, None])
        with pytest.raises(ValueError, match=f"another {field}"):
            inputs = run_inputs(tmp_path, repo, max_generations=2, **change)
            evolution_workflow.run_evolution(inputs, step_fn=stranger)
        assert stranger.calls == []
    monkeypatch.setenv("CAO_WORKFLOW_RUN_ID", "run-a")
    resumed = Agents([None, None])
    summary = evolution_workflow.run_evolution(
        run_inputs(tmp_path, repo, max_generations=2), step_fn=resumed
    )
    assert summary["generations"] == 2
    assert [c["step_id"] for c in resumed.mutations()] == ["mutate_g1_i1"]


def test_state_files_that_share_a_stem_keep_their_own_search_and_patches(tmp_path):
    """run.json and run.state are two runs: neither reads the other's search or patches."""
    repo = init_repo(tmp_path / "src")
    for name in ("run.json", "run.state"):
        inputs = run_inputs(tmp_path, repo, state_path=str(tmp_path / "run" / name))
        summary = evolution_workflow.run_evolution(
            inputs | {"max_generations": 1}, step_fn=Agents([GENUINE])
        )
        assert summary["accepted_count"] == 1  # a shared search would skip the fix as a repeat
        assert os.listdir(tmp_path / "run" / f"{name}.patches") == ["g0-i0.diff"]


@pytest.mark.parametrize("stale", [-1, True, "0", 2])  # 2 is past the generations done
def test_a_corrupt_plateau_count_is_refused_before_any_step(tmp_path, stale):
    """The plateau count must be an int from 0 to the generations done."""
    repo = init_repo(tmp_path / "src")
    evolution_workflow.run_evolution(
        run_inputs(tmp_path, repo, max_generations=1), step_fn=Agents([None])
    )
    edit_search(tmp_path, stale=stale)
    agents = Agents([None, None])
    with pytest.raises(ValueError, match="plateau"):
        evolution_workflow.run_evolution(
            run_inputs(tmp_path, repo, max_generations=2), step_fn=agents
        )
    assert agents.calls == []


def test_an_attempt_that_never_reaches_its_agent_costs_nothing_and_names_no_provider(
    tmp_path, monkeypatch
):
    """A taken checkout path or a lost parent patch stops an attempt before its step."""
    repo = init_repo(tmp_path / "src")
    inputs = run_inputs(tmp_path, repo, num_islands=1, preflight_provider="kiro_cli")
    (tmp_path / "wt" / "g0-i0").mkdir(parents=True)  # left behind, say, by a killed run
    summary = evolution_workflow.run_evolution(
        inputs | {"max_generations": 1}, step_fn=Agents([GENUINE])
    )
    assert (summary["failed_count"], summary["providers_used"]) == (1, ["kiro_cli"])
    (tmp_path / "wt" / "g0-i0").rmdir()
    evolution_workflow.run_evolution(
        inputs | {"max_generations": 2}, step_fn=Agents([None, GENUINE])
    )
    (tmp_path / "run" / "state.json.patches" / "g1-i0.diff").unlink()
    draw = ABMCTSController.select

    def refine(controller, island, archive, inspiration_k=2):
        """Draw as usual, then refine g1-i0, whose patch is gone."""
        draw(controller, island, archive, inspiration_k)
        return Selection("CONT", "g1-i0", island, ())

    monkeypatch.setattr(ABMCTSController, "select", refine)
    summary = evolution_workflow.run_evolution(
        inputs | {"max_generations": 3}, step_fn=Agents([None] * 3)
    )
    assert (summary["failed_count"], summary["providers_used"]) == (1, ["kiro_cli"])
    by_id = {c.candidate_id: c for c in checkpoint(tmp_path)[1].islands[0]}
    assert Decimal(by_id["g0-i0"].cost_usd) == Decimal(by_id["g2-i0"].cost_usd) == 0
    assert by_id["g1-i0"].cost_usd == "0.25"


@pytest.mark.parametrize("dirty", ["target.py", "eval_public.py"])
def test_uncommitted_edits_in_repo_dir_shape_neither_the_baseline_nor_the_judge(tmp_path, dirty):
    """The gate baseline and the judge digests come from a clean checkout of the pinned commit."""
    repo = init_repo(tmp_path / "src")
    committed, path = (repo / "target.py").read_text(), repo / dirty
    path.write_text(GENUINE if dirty == "target.py" else path.read_text() + "# a local note\n")
    agents = Agents([GENUINE])
    inputs = run_inputs(tmp_path, repo, max_generations=1)
    summary = evolution_workflow.run_evolution(inputs, step_fn=agents)
    assert summary["accepted_count"] == 1  # the fix beats the committed code, not the local edit
    assert agents.mutations()[0]["seen"] == committed


def test_the_run_stops_when_the_source_head_moves_and_a_resume_refuses_it(tmp_path):
    """Checkouts keep the pinned commit; a moved HEAD ends the run, and a resume refuses it."""
    repo = init_repo(tmp_path / "src")
    agents = Agents([committer(repo), None])
    inputs = run_inputs(tmp_path, repo, max_generations=2)
    with pytest.raises(WorktreeError, match="HEAD moved"):
        evolution_workflow.run_evolution(inputs, step_fn=agents)
    assert len(agents.mutations()) == 1 and checkpoint(tmp_path)[0].generation == 1
    with pytest.raises(ValueError, match="another head"):
        evolution_workflow.run_evolution(inputs, step_fn=Agents([None, None]))


@pytest.mark.parametrize("stop", [{"max_generations": 1}, {"max_usd": "0.25"}])
def test_a_head_that_moves_in_the_last_generation_ends_the_run_with_an_error(tmp_path, stop):
    """The pinned HEAD is checked before every stop, so a drift never ends in a normal summary."""
    repo = init_repo(tmp_path / "src")
    agents = Agents([committer(repo), None])
    with pytest.raises(WorktreeError, match="HEAD moved"):
        evolution_workflow.run_evolution(run_inputs(tmp_path, repo, **stop), step_fn=agents)
    assert len(agents.mutations()) == 1


def test_the_archive_records_the_exact_amount_billed(tmp_path):
    """A hold past the default decimal precision is archived to the last digit that is billed."""
    repo, hold = init_repo(tmp_path / "src"), "1000000000000000000000000000000.000000000001"
    inputs = run_inputs(tmp_path, repo, max_generations=1, max_usd=hold, attempt_hold_usd=hold)
    evolution_workflow.run_evolution(inputs, step_fn=Agents([GENUINE]))
    state, archive, _ = checkpoint(tmp_path)
    assert Decimal(archive.islands[0][0].cost_usd) == state.ledger.spent_usd == Decimal(hold)


@pytest.mark.parametrize("spelling", ["target.py", "./target.py"])
def test_a_change_to_a_tracked_file_beside_the_target_fails_the_candidate(tmp_path, spelling):
    """Only the target may change, however it is spelled: another tracked edit fails first."""
    repo = init_repo(tmp_path / "src")
    (repo / "helper.py").write_text("LIMIT = 7\n")
    git(repo, "add", "helper.py")
    git(repo, "commit", "-qm", "a helper")

    def widen(checkout):
        """Fix the target, and change a helper too."""
        (checkout / "target.py").write_text(GENUINE)
        (checkout / "helper.py").write_text("LIMIT = 8\n")

    inputs = run_inputs(tmp_path, repo, max_generations=1, target_file=spelling)
    summary = evolution_workflow.run_evolution(inputs, step_fn=Agents([widen]))
    assert (summary["failure_causes"], summary["eval_calls"]) == ({"WorktreeError": 1}, 0)


def add_package(repo: Path) -> None:
    """Commit a folder ``pkg`` with one module to the fixture repo."""
    (repo / "pkg").mkdir()
    (repo / "pkg" / "mod.py").write_text("VALUE = 1\n")
    git(repo, "add", "pkg")
    git(repo, "commit", "-qm", "a package")


@pytest.mark.parametrize("spelling", ["target.py", "./target.py", ".//target.py"])
def test_any_spelling_of_the_target_path_names_the_file_that_git_names(tmp_path, spelling):
    """A target written with ./ or a repeated slash is the same file, so its fix is accepted."""
    repo = init_repo(tmp_path / "src")
    inputs = run_inputs(tmp_path, repo, max_generations=1, target_file=spelling)
    summary = evolution_workflow.run_evolution(inputs, step_fn=Agents([GENUINE]))
    assert (summary["accepted_count"], summary["failure_causes"]) == (1, {})


def test_a_nested_target_with_a_redundant_slash_is_diffed_and_scored(tmp_path):
    """pkg//./mod.py names pkg/mod.py: its change reaches the judge, and fails no diff check."""
    repo = init_repo(tmp_path / "src")
    add_package(repo)

    def edit(checkout):
        """Change the nested target alone."""
        (checkout / "pkg" / "mod.py").write_text("VALUE = 2\n")

    inputs = run_inputs(tmp_path, repo, max_generations=1, target_file="pkg//./mod.py")
    summary = evolution_workflow.run_evolution(inputs, step_fn=Agents([edit]))
    assert (summary["failure_causes"], summary["eval_calls"]) == ({}, 1)


@pytest.mark.parametrize(
    "target", ["", ".", "../target.py", "/tmp/target.py", "pkg/../mod.py", "pkg"]
)
def test_an_invalid_target_is_refused_before_any_step(tmp_path, target):
    """An empty, absolute or escaping path, or a folder of the repo, is refused with no write."""
    repo = init_repo(tmp_path / "src")
    add_package(repo)
    agents = Agents([GENUINE])
    with pytest.raises(ValueError, match="target_file"):
        inputs = run_inputs(tmp_path, repo, target_file=target)
        evolution_workflow.run_evolution(inputs, step_fn=agents)
    assert agents.calls == [] and not (tmp_path / "run").exists()


def test_the_target_named_in_the_public_command_is_not_a_protected_judge_file(tmp_path):
    """A public command that names the target too still lets the target change and be scored."""
    repo = init_repo(tmp_path / "src")
    public = shlex.join([sys.executable, "-I", "eval_public.py", "./target.py"])
    inputs = run_inputs(tmp_path, repo, max_generations=1, public_eval_cmd=public)
    summary = evolution_workflow.run_evolution(inputs, step_fn=Agents([GENUINE]))
    assert (summary["accepted_count"], summary["failure_causes"]) == (1, {})


def test_a_public_command_that_names_no_judge_file_is_refused_before_any_step(tmp_path):
    """With no judge file of the repo to protect, as for python3 -m judge, the run never starts."""
    repo = init_repo(tmp_path / "src")
    agents = Agents([GENUINE])
    with pytest.raises(ValueError, match="names no judge file"):
        public = shlex.join([sys.executable, "-m", "judge"])
        evolution_workflow.run_evolution(
            run_inputs(tmp_path, repo, public_eval_cmd=public), step_fn=agents
        )
    assert agents.calls == [] and not (tmp_path / "run").exists()


def test_scoring_replays_the_target_diff_alone_on_a_clean_checkout(tmp_path):
    """A target that needs a file the agent made, which git ignores, fails on the clean replay."""
    repo = init_repo(tmp_path / "src")
    (repo / ".gitignore").write_text("data.txt\n")
    git(repo, "add", ".gitignore")
    git(repo, "commit", "-qm", "ignore generated data")
    primes = [n for n in range(1100) if n > 1 and all(n % d for d in range(2, int(n**0.5) + 1))]
    reads_data = "PRIMES = set(map(int, open('data.txt').read().split()))\n\n\ndef is_prime(n):\n"

    def generate(checkout):
        """Write a lookup table, and a target that reads it."""
        (checkout / "data.txt").write_text(" ".join(map(str, primes)))
        (checkout / "target.py").write_text(reads_data + "    return n in PRIMES\n")

    inputs = run_inputs(tmp_path, repo, max_generations=1)
    summary = evolution_workflow.run_evolution(inputs, step_fn=Agents([generate]))
    assert (summary["accepted_count"], summary["eval_calls"]) == (0, 1)
    assert checkpoint(tmp_path)[1].islands[0][0].score == 0.0  # it could not read data.txt


def test_the_same_fix_with_crlf_endings_is_a_repeat_and_bytecode_is_left_out(tmp_path):
    """LF and CRLF copies of one fix cost one eval; __pycache__ is not part of a change."""
    repo = init_repo(tmp_path / "src")

    def fix_and_judge(checkout):
        """Write the fix, then run the public judge there, which leaves __pycache__ behind."""
        (checkout / "target.py").write_text(GENUINE)
        subprocess.run(PUBLIC, cwd=checkout, check=True, capture_output=True)
        assert (checkout / "__pycache__").is_dir()

    crlf = GENUINE.replace("\n", "\r\n")
    agents = Agents([fix_and_judge, crlf, OVERFIT])
    inputs = run_inputs(tmp_path, repo, max_generations=3)
    summary = evolution_workflow.run_evolution(inputs, step_fn=agents)
    assert (summary["eval_calls"], summary["skipped_dups"]) == (2, 1)  # the overfit still runs
    patch = (tmp_path / "run" / "state.json.patches" / "g0-i0.diff").read_text()
    assert "target.py" in patch and "pycache" not in patch


@pytest.mark.parametrize("where", ["absolute", "relative", "committed"])
def test_a_holdout_judge_inside_the_repo_is_refused_before_any_step(tmp_path, where):
    """A judge that candidates could read is refused: by path, from the cwd, or in the commit."""
    repo = init_repo(tmp_path / "src")
    shutil.copy(FIXTURE / "eval_holdout.py", repo / "hidden.py")  # untracked, yet in the repo
    if where == "committed":  # each checkout holds it, though the working tree lost it
        git(repo, "add", "hidden.py")
        git(repo, "commit", "-qm", "a hidden judge")
        (repo / "hidden.py").unlink()
    judge = str(repo / "hidden.py") if where == "absolute" else "hidden.py"
    holdout = shlex.join([sys.executable, "-I", judge])
    agents = Agents([GENUINE])
    with pytest.raises(ValueError, match="hidden.py"):
        inputs = run_inputs(tmp_path, repo, holdout_eval_cmd=holdout)
        evolution_workflow.run_evolution(inputs, step_fn=agents)
    assert agents.calls == []


def test_a_holdout_judge_that_changes_during_the_run_fails_the_gate(tmp_path):
    """The holdout files that the command names are hashed at the start and checked per gate."""
    repo, judges = init_repo(tmp_path / "src"), copy_judges(tmp_path / "judges")

    def fix_and_tamper(checkout):
        """Write the fix, and change the hidden judge, which runs as the same user."""
        (checkout / "target.py").write_text(GENUINE)
        with (judges / "eval_holdout.py").open("a") as judge:
            judge.write("# tampered\n")

    holdout = shlex.join([sys.executable, "-I", str(judges / "eval_holdout.py")])
    inputs = run_inputs(tmp_path, repo, max_generations=1, holdout_eval_cmd=holdout)
    summary = evolution_workflow.run_evolution(inputs, step_fn=Agents([fix_and_tamper]))
    assert (summary["accepted_count"], summary["failure_causes"]) == (0, {"IntegrityError": 1})


def test_a_resume_refuses_a_holdout_judge_that_changed_behind_the_same_command(tmp_path):
    """The checkpoint binds the judge files' digests, so an edit between drives stops a resume."""
    repo, judges = init_repo(tmp_path / "src"), copy_judges(tmp_path / "judges")
    holdout = shlex.join([sys.executable, "-I", str(judges / "eval_holdout.py")])
    inputs = run_inputs(tmp_path, repo, holdout_eval_cmd=holdout)
    evolution_workflow.run_evolution(inputs | {"max_generations": 1}, step_fn=Agents([None]))
    with (judges / "eval_holdout.py").open("a") as judge:
        judge.write("# a new release\n")
    agents = Agents([None, None])
    with pytest.raises(ValueError, match="another holdout_judge"):
        evolution_workflow.run_evolution(inputs | {"max_generations": 2}, step_fn=agents)
    assert agents.calls == []
    assert str(judges) not in (tmp_path / "run" / "state.json").read_text()  # a digest only


def test_a_holdout_judge_link_that_points_elsewhere_during_the_run_fails_the_gate(tmp_path):
    """Each check resolves the judge argument again, so a moved link cannot swap the judge."""
    repo, judges = init_repo(tmp_path / "src"), tmp_path / "judges"
    for release in ("v1", "v2"):  # the same bytes: only the link changes
        copy_judges(judges / release)
    (judges / "current").symlink_to("v1")

    def fix_and_relink(checkout):
        """Write the fix, and point current at v2, as a release script might."""
        (checkout / "target.py").write_text(GENUINE)
        (judges / "next").symlink_to("v2")
        os.replace(judges / "next", judges / "current")

    holdout = shlex.join([sys.executable, "-I", str(judges / "current" / "eval_holdout.py")])
    inputs = run_inputs(tmp_path, repo, max_generations=1, holdout_eval_cmd=holdout)
    summary = evolution_workflow.run_evolution(inputs, step_fn=Agents([fix_and_relink]))
    assert (summary["accepted_count"], summary["failure_causes"]) == (0, {"IntegrityError": 1})
    assert str(judges) not in checkpoint(tmp_path)[1].islands[0][0].patch_summary


def test_a_holdout_command_that_names_no_absolute_file_still_runs_its_gate(tmp_path, monkeypatch):
    """With no file to pin, such as a judge found on PATH, the run starts and the gate runs it."""
    repo = init_repo(tmp_path / "src")
    monkeypatch.setenv("PATH", f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}")
    holdout = shlex.join([Path(sys.executable).name, "-I", "-c", "raise SystemExit(3)"])
    inputs = run_inputs(tmp_path, repo, max_generations=1, holdout_eval_cmd=holdout)
    summary = evolution_workflow.run_evolution(inputs, step_fn=Agents([GENUINE]))
    assert summary["failure_causes"] == {"EvaluationError": 1}


def test_failure_causes_reach_the_archive_stderr_and_summary(tmp_path, capsys):
    """An edited judge, a lost agent and a failing holdout are told apart; none keeps a patch."""
    repo = init_repo(tmp_path / "src")

    def edit_judge(checkout):
        """Fix the target, and make the public judge print a verdict of its own."""
        (checkout / "target.py").write_text(GENUINE)
        (checkout / "eval_public.py").write_text("print('forged')\n")

    failing_holdout = shlex.join([sys.executable, "-I", "-c", "raise SystemExit(3)"])
    inputs = run_inputs(tmp_path, repo, max_generations=3, holdout_eval_cmd=failing_holdout)
    agents = Agents([edit_judge, ShimError("terminal lost"), GENUINE])
    summary = evolution_workflow.run_evolution(inputs, step_fn=agents)
    causes = {"IntegrityError": 1, "ShimError": 1, "EvaluationError": 1}
    assert (summary["failure_causes"], summary["failed_count"]) == (causes, 3)
    assert summary["eval_calls"] == 1  # only the plain fix reached the public judge
    err = capsys.readouterr().err
    by_id = {c.candidate_id: c for members in checkpoint(tmp_path)[1].islands for c in members}
    for cid, cause in zip(("g0-i0", "g1-i1", "g2-i0"), causes):
        assert by_id[cid].patch_summary.startswith(f"{cause}: ")
        assert f"candidate {cid} failed: {cause}: " in err
    assert os.listdir(tmp_path / "run" / "state.json.patches") == []


def test_only_finite_numbers_among_the_metrics_reach_the_archive(tmp_path):
    """Text, bool and nested metrics from a public judge are dropped; numbers are kept."""
    repo = init_repo(tmp_path / "src")
    metrics = {"correct": 25, "ratio": 0.5, "label": "half", "flag": True, "nested": {"a": 1}}
    verdict = {"score": 0.5, "passed": False, "metrics": metrics}
    (repo / "eval_mixed.py").write_text(f"import json\nprint(json.dumps({verdict!r}))\n")
    git(repo, "add", "eval_mixed.py")
    git(repo, "commit", "-qm", "a judge with mixed metrics")
    public = shlex.join([sys.executable, "-I", "eval_mixed.py"])
    inputs = run_inputs(tmp_path, repo, max_generations=1, public_eval_cmd=public)
    evolution_workflow.run_evolution(inputs, step_fn=Agents([GENUINE]))
    candidate = checkpoint(tmp_path)[1].islands[0][0]
    assert (candidate.status, candidate.metrics) == ("rejected", {"correct": 25, "ratio": 0.5})


@pytest.mark.parametrize(
    "changes, reason, generations",
    [
        ({"plateau_generations": 2}, "plateau", 2),
        ({"max_eval_calls": 0}, "budget", 0),
        ({"max_usd": "0.50"}, "budget", 2),
        ({"wall_clock_s": 0}, "wall_clock", 0),
    ],
)
def test_each_stopper_ends_a_run(tmp_path, changes, reason, generations):
    """Each stopper ends a run with its own reason, after the generations it allows."""
    repo = init_repo(tmp_path / "src")
    inputs = run_inputs(tmp_path, repo, max_generations=5, **changes)
    summary = evolution_workflow.run_evolution(inputs, step_fn=Agents([None] * 5))
    assert (summary["stop_reason"], summary["generations"]) == (reason, generations)


def test_main_reads_the_inputs_and_prints_the_summary_for_cao(tmp_path, monkeypatch, capsys):
    """main reads CAO_WORKFLOW_INPUTS and prints the summary as the CAO output line."""
    repo = init_repo(tmp_path / "src")
    inputs = run_inputs(tmp_path, repo, max_generations=1)
    monkeypatch.setenv("CAO_WORKFLOW_INPUTS", json.dumps(inputs))
    monkeypatch.setattr(evolution_workflow, "step", Agents([GENUINE]))
    evolution_workflow.main()
    line = capsys.readouterr().out.strip().splitlines()[-1]
    summary = json.loads(line.removeprefix("CAO_WORKFLOW_OUTPUT:"))
    assert line.startswith("CAO_WORKFLOW_OUTPUT:")
    assert (summary["accepted_count"], summary["best_score"]) == (1, 1.0)
