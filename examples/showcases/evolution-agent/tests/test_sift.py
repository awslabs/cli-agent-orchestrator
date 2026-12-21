"""Check SIFT's sparse comparisons, structured judgments and mechanical holdout boundary."""

import math
from collections import Counter

import pytest
import sift


def test_bradley_terry_recovers_an_order_from_mixed_orientations():
    """Wins, reverse losses and a draw recover a known ranking on the centered log scale."""
    data = [(0, 1, 1), (2, 1, 0), (0, 2, 1), (2, 0, 0.5)]
    strengths = sift.bradley_terry(3, data)
    assert len(strengths) == 3
    assert strengths[0] > strengths[1] > strengths[2]
    assert sum(strengths) == pytest.approx(0)
    reversed_data = [(j, i, 1 - s) for i, j, s in data]
    assert sift.bradley_terry(3, reversed_data) == pytest.approx(strengths)


def test_bradley_terry_single_win_matches_the_prior_adjusted_score_equation():
    """At the optimum the winner's expected wins, including the reference, equal its tally."""
    high, low = sift.bradley_terry(2, [(0, 1, 1)], prior=1)
    assert math.isfinite(high) and low == pytest.approx(-high)
    expected = 1 / (1 + math.exp(low - high)) + 1 / (1 + math.exp(-high))
    assert expected == pytest.approx(1.5)


@pytest.mark.parametrize("outcomes", [[], [(0, 1, 0.5), (1, 2, 0.5)]])
def test_bradley_terry_draws_and_isolated_items_are_neutral(outcomes):
    """Unequal numbers of draws and no observations both leave equal strengths."""
    assert sift.bradley_terry(4, outcomes) == pytest.approx([0.0] * 4)


def test_bradley_terry_balanced_wins_preserve_exact_ties():
    """A bias for position A cancels on reversal, even for items with different degrees."""
    outcomes = [(i, j, 1) for i, j in sift.pair_schedule(6)]
    assert sift.bradley_terry(6, outcomes) == [0.0] * 6


@pytest.mark.parametrize("prior", [0.5, 5e-324, 1.7e308])
def test_bradley_terry_stays_finite_for_a_disconnected_graph(prior):
    """An undefeated item and an unobserved one stay finite for any positive finite prior."""
    values = sift.bradley_terry(4, [(0, 1, 1), (0, 2, 1)], prior=prior)
    assert all(math.isfinite(s) for s in values)
    assert sum(values) == pytest.approx(0, abs=1e-10)
    if prior == 0.5:
        assert values[0] > values[3] > values[1] == values[2]


@pytest.mark.parametrize(
    "options",
    [
        {"n": 0},
        {"n": 1},
        {"n": 2.5},
        {"n": True},
        {"iterations": 0},
        {"iterations": 1.5},
        {"iterations": True},
        {"prior": 0},
        {"prior": -1},
        {"prior": math.inf},
        {"prior": math.nan},
        {"prior": True},
    ],
)
def test_bradley_terry_checks_model_parameters(options):
    """The model needs two or more items, whole iteration counts and a positive finite prior."""
    with pytest.raises(ValueError):
        sift.bradley_terry(**({"n": 2, "outcomes": []} | options))


@pytest.mark.parametrize(
    "outcome",
    [
        (-1, 1, 1),
        (0, 2, 0),
        (1, 1, 0.5),
        (False, 1, 1),
        (0, 1.0, 0),
        (0, 1, True),
        (0, 1, 0.1),
        (0, 1, math.nan),
        (0, 1, "1"),
    ],
)
def test_bradley_terry_refuses_bad_matches(outcome):
    """Each comparison involves two distinct indices and one win, loss or tie."""
    with pytest.raises(ValueError):
        sift.bradley_terry(2, [outcome])


@pytest.mark.parametrize("k", range(2, 11))
def test_schedule_connects_a_ring_and_asks_both_orders_once(k):
    """For two and three items the ring already exhausts all available pairs."""
    pairs = sift.pair_schedule(k, seed=31)
    assert pairs == sift.pair_schedule(k, seed=31)
    assert len(pairs) == 2 * min(k * (k - 1) // 2, k + k // 2)
    assert {(i, (i + 1) % k) for i in range(k)} <= set(pairs)
    assert all(0 <= a < k and 0 <= b < k and a != b for a, b in pairs)
    assert Counter(pairs) == {(b, a): 1 for a, b in pairs}


def test_schedule_changes_the_chords_with_the_seed():
    """Two seeds select different extra comparisons for ten items."""
    assert set(sift.pair_schedule(10, 1)) != set(sift.pair_schedule(10, 2))


@pytest.mark.parametrize("size", [1, 11, 2.0, True])
def test_schedule_refuses_sizes_outside_the_sparse_panel(size):
    """Only integer sizes from two through ten are supported."""
    with pytest.raises(ValueError):
        sift.pair_schedule(size)
