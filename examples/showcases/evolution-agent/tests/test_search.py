"""Tests for the evolution search: the island archive, the AB-MCTS controller and the workflow driver.

The workflow tests drive real git repos and the fixture judges; only the agent steps are stubbed.
"""

import hashlib
import json
import math
import os
from dataclasses import replace

import pytest
import strict_json
from archive import Candidate, IslandArchive, diff_fingerprint
from controller import ABMCTSController, StopPolicy
from state import BudgetLedger


def cand(cid, island=0, score=0.5, status="accepted", metrics=None, diff=None) -> Candidate:
    """A candidate whose diff fingerprint is that of ``diff``, or of its own id."""
    fingerprint = diff_fingerprint(diff or cid)
    return Candidate(
        cid, None, island, score, None, fingerprint, metrics or {}, cid, status, "0.25"
    )


def ids(candidates) -> set[str]:
    """The candidate ids in ``candidates``."""
    return {c.candidate_id for c in candidates}


# --- archive.py -----------------------------------------------------------------------


def test_fingerprint_is_the_same_for_lf_crlf_and_cr_line_endings():
    lf = "--- a/target.py\n+++ b/target.py\n@@ -1 +1 @@\n-old\n+new\n"
    crlf, cr = lf.replace("\n", "\r\n"), lf.replace("\n", "\r")
    assert diff_fingerprint(lf) == diff_fingerprint(crlf) == diff_fingerprint(cr)
    assert diff_fingerprint(lf) == hashlib.sha256(lf.encode()).hexdigest()
    assert diff_fingerprint(lf) != diff_fingerprint(lf.replace("+new", "+other"))


def test_fingerprint_hashes_undecodable_diff_bytes_as_they_were():
    raw = b"+caf\xe9\n"  # Latin-1 text: git output carries it as a surrogate escape
    assert diff_fingerprint(os.fsdecode(raw)) == hashlib.sha256(raw).hexdigest()


def test_every_status_registers_its_diff_for_dedup():
    archive = IslandArchive(num_islands=2, max_per_island=4, migrate_every=2)
    for i, status in enumerate(("accepted", "rejected", "failed")):
        archive.add(cand(f"c{i}", island=i % 2, status=status, diff=f"diff {i}"))
    assert all(archive.has_diff(diff_fingerprint(f"diff {i}")) for i in range(3))
    assert not archive.has_diff(diff_fingerprint("never seen"))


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
    archive = IslandArchive(num_islands=2, max_per_island=4, migrate_every=2)
    with pytest.raises(ValueError):
        archive.add(replace(cand("c"), **change))
    assert not archive.has_diff(cand("c").diff_sha256)
    assert archive.islands == [[], []]


def test_pareto_front_holds_the_non_dominated_accepted_candidates():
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
    archive = IslandArchive(num_islands=1, max_per_island=3, migrate_every=2)
    for c in (cand("best", score=0.9), cand("weak", score=0.2), cand("lost", 0, 0.0, "failed")):
        archive.add(c)
    archive.add(cand("overfit", score=0.95, status="rejected"))
    assert ids(archive.islands[0]) == {"best", "weak", "overfit"}
    archive.add(cand("good", score=0.6))
    assert ids(archive.islands[0]) == {"best", "weak", "good"}
    archive.add(cand("better", score=0.7))
    assert ids(archive.islands[0]) == {"best", "good", "better"}
    assert all(archive.has_diff(diff_fingerprint(c)) for c in ("lost", "overfit", "weak"))


def test_pareto_elites_stay_even_past_the_cap():
    archive = IslandArchive(num_islands=1, max_per_island=1, migrate_every=2)
    archive.add(cand("tie-a", score=0.9))
    archive.add(cand("tie-b", score=0.9))
    archive.add(cand("worse", score=0.1))
    assert ids(archive.islands[0]) == {"tie-a", "tie-b"}


def test_inspirations_are_the_top_elite_then_a_spread_of_the_rest():
    archive = IslandArchive(num_islands=2, max_per_island=8, migrate_every=2)
    for i, score in enumerate((0.9, 0.8, 0.7, 0.6, 0.5)):
        archive.add(cand(f"e{i}", score=score))
    archive.add(cand("overfit", score=1.0, status="rejected"))
    archive.add(cand("elsewhere", island=1, score=1.0))

    def pick(**kwargs):
        return [c.candidate_id for c in archive.sample_inspirations(0, **kwargs)]

    assert pick() == ["e0", "e4"]
    assert pick(exclude_id="e0", k=3) == ["e1", "e2", "e4"]
    assert pick(k=10) == ["e0", "e1", "e2", "e3", "e4"]
    assert pick(k=0) == [] and archive.sample_inspirations(1, exclude_id="elsewhere") == ()


def test_ring_migration_copies_each_best_elite_once_and_skips_known_diffs():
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


def sample_archive() -> IslandArchive:
    """An archive with every status, a parent link, a holdout score and a trimmed-away diff."""
    archive = IslandArchive(num_islands=2, max_per_island=2, migrate_every=3)
    archive.add(replace(cand("root", score=0.7), holdout_score=0.8, metrics={"correct": 35.0}))
    archive.add(replace(cand("child", island=1, score=0.9), parent_id="root", holdout_score=1.0))
    archive.add(cand("lost", island=1, score=0.0, status="failed"))
    archive.add(cand("trimmed", island=1, score=0.1, status="rejected"))
    return archive


def test_checkpoint_round_trips_through_strict_json():
    archive = sample_archive()
    data = strict_json.loads(json.dumps(archive.to_dict()).encode())
    loaded = IslandArchive.from_dict(data)
    assert loaded.to_dict() == archive.to_dict()
    assert loaded.has_diff(diff_fingerprint("trimmed"))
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
    data = json.loads(json.dumps(sample_archive().to_dict()))
    corrupt(data)
    with pytest.raises(ValueError):
        IslandArchive.from_dict(data)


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
    archive = two_elites()
    first, again, other = (picks(ABMCTSController(seed), archive, 30) for seed in (7, 7, 8))
    assert first == again
    assert first != other
    assert {pick for pick in first} == {("GEN", None), ("CONT", "a"), ("CONT", "b")}


def test_selection_carries_inspirations_without_its_parent():
    archive = two_elites()
    archive.add(cand("c", score=0.2))
    controller = ABMCTSController(seed=0)
    for _ in range(20):
        sel = controller.select(0, archive, inspiration_k=2)
        assert sel.island == 0 and len(sel.inspirations) == 2
        assert (sel.action == "GEN") == (sel.parent_id is None)
        assert sel.parent_id not in ids(sel.inspirations)


def test_an_attempt_without_improvement_counts_as_a_failure_of_its_arm():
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
    archive = two_elites()
    controller = ABMCTSController(seed=4)
    for _ in range(30):
        controller.update(None, 0, "GEN", 0.0, improved=False)
    assert controller.gen_arms[0] == [0.5, 30.5]
    assert [controller.select(0, archive).action for _ in range(50)].count("CONT") >= 45


@pytest.mark.parametrize("score", [-0.1, 1.5, math.nan])
def test_update_refuses_a_score_outside_zero_to_one(score):
    with pytest.raises(ValueError):
        ABMCTSController(seed=0).update(None, 0, "GEN", score, improved=True)


def test_controller_checkpoint_resumes_the_same_draws():
    archive = two_elites()
    controller = ABMCTSController(seed=5)
    picks(controller, archive, 4)
    resumed = ABMCTSController.from_dict(
        strict_json.loads(json.dumps(controller.to_dict()).encode())
    )
    assert picks(resumed, archive, 10) == picks(controller, archive, 10)


@pytest.mark.parametrize(
    "corrupt",
    [
        lambda d: d.update(surprise=1),
        lambda d: d.pop("rng"),
        lambda d: d["gen_arms"].update({"0": [0.5]}),
        lambda d: d["gen_arms"].update({"x": [0.5, 0.5]}),
        lambda d: d["cont_arms"].update(a=[0.5, -1.0]),
        lambda d: d["cont_arms"].update(a=[0.5, 10**400]),
        lambda d: d.update(rng=[3, [1, 2], None]),
    ],
)
def test_controller_checkpoint_load_refuses_corrupt_data(corrupt):
    controller = ABMCTSController(seed=5)
    picks(controller, two_elites(), 3)
    data = json.loads(json.dumps(controller.to_dict()))
    corrupt(data)
    with pytest.raises(ValueError):
        ABMCTSController.from_dict(data)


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
    budget = BudgetLedger(max_eval_calls=5, max_usd="1.00", **ledger)
    before = replace(budget, reserved=dict(budget.reserved))
    assert POLICY.check(generation, elapsed_s, stale, budget) == reason
    assert budget == before  # checking spends nothing