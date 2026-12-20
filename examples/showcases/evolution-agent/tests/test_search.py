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
    ],
)
def test_checkpoint_load_refuses_corrupt_data(corrupt):
    data = json.loads(json.dumps(sample_archive().to_dict()))
    corrupt(data)
    with pytest.raises(ValueError):
        IslandArchive.from_dict(data)
