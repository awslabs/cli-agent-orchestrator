"""Sparse Bradley-Terry judgments for target triage and close passing holdout results."""

import math
import random
from collections.abc import Sequence
from itertools import combinations


def _finite(value: object) -> bool:
    """Check for a finite numeric score, excluding booleans."""
    return type(value) in (int, float) and math.isfinite(value)


def _logadd(a: float, b: float) -> float:
    """Compute log(exp(a) + exp(b)) without exponentiating a large positive strength."""
    return max(a, b) + math.log1p(math.exp(-abs(a - b)))


def bradley_terry(
    n: int,
    outcomes: Sequence[tuple[int, int, float]],
    *,
    iterations: int = 200,
    prior: float = 0.5,
) -> list[float]:
    """Fit Bradley-Terry strengths by Hunter's MM update in log space.

    :param n: number of items, at least two.
    :param outcomes: triples of two indices and the first item's result (1, 0.5 or 0).
    :param iterations: number of simultaneous updates.
    :param prior: positive weight of a draw against a unit-strength reference per item.
    :returns: mean-centered log strengths in input order.
    :raises ValueError: for invalid parameters, indices or results.
    """
    if type(n) is not int or n < 2 or type(iterations) is not int or iterations < 1:
        raise ValueError("need at least two items and one iteration")
    if not _finite(prior) or prior <= 0:
        raise ValueError("prior must be positive and finite")
    wins = [0.0] * n
    opponents: list[list[int]] = [[] for _ in range(n)]
    for i, j, score in outcomes:
        if i == j or not all(type(p) is int and 0 <= p < n for p in (i, j)):
            raise ValueError("a match needs two distinct item indices")
        if type(score) not in (int, float) or score not in (0, 0.5, 1):
            raise ValueError("score must be 0, 0.5 or 1")
        wins[i] += score
        wins[j] += 1 - score
        opponents[i].append(j)
        opponents[j].append(i)

    # At equal strengths each expected score is one half. Preserve this fixed point exactly.
    if all(2 * wins[i] == len(row) for i, row in enumerate(opponents)):
        return [0.0] * n

    # MM divides each win total by the sum of reciprocal pair strengths.
    # Keeping both totals in logs also handles a prior too small to halve as a float.
    log_prior = math.log(prior)
    half = log_prior - math.log(2)
    numerators = [_logadd(half, math.log(w)) if w else half for w in wins]
    logs = [0.0] * n
    for _ in range(iterations):
        updated = []
        for i, row in enumerate(opponents):
            denom = log_prior - _logadd(logs[i], 0.0)
            for j in row:
                denom = _logadd(denom, -_logadd(logs[i], logs[j]))
            updated.append(numerators[i] - denom)
        logs = updated
    center = math.fsum(logs) / n
    return [x - center for x in logs]


def pair_schedule(k: int, seed: int = 0) -> list[tuple[int, int]]:
    """Visit each ring edge and up to half as many random chords in both directions.

    :param k: number of items.
    :param seed: seed for a private random generator.
    :returns: adjacent forward and reverse queries, without duplicates.
    :raises ValueError: unless there are two to ten items.
    """
    if type(k) is not int or not 2 <= k <= 10:
        raise ValueError("SIFT needs 2 to 10 items")
    ring = {(i, i + 1) for i in range(k - 1)} | {(0, k - 1)}
    chords = sorted(set(combinations(range(k), 2)) - ring)
    edges = sorted(ring) + random.Random(seed).sample(chords, min(k // 2, len(chords)))
    return [pair for a, b in edges for pair in ((a, b), (b, a))]
