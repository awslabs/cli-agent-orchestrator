"""Thompson-sampling AB-MCTS controller and GigaEvo-style stoppers of the evolution loop."""

import random
import sys
from dataclasses import dataclass, replace
from typing import Literal

from archive import Candidate, IslandArchive
from state import BudgetExceeded, BudgetLedger

# Jeffreys prior Beta(0.5, 0.5), the default of the Beta posterior in AB-MCTS (arXiv:2503.04412).
PRIOR = (0.5, 0.5)

Action = Literal["GEN", "CONT"]
StopReason = Literal["wall_clock", "max_generations", "plateau", "budget"]


@dataclass(frozen=True)
class Selection:
    """What the next attempt does.

    :param action: ``GEN`` makes a new candidate from the baseline; ``CONT`` refines the parent.
    :param parent_id: the accepted candidate to refine, or ``None`` for ``GEN``.
    :param island: island of the attempt.
    :param inspirations: elites to show the mutator, as :meth:`IslandArchive.sample_inspirations`
        picks them.
    """

    action: Action
    parent_id: str | None
    island: int
    inspirations: tuple[Candidate, ...]


def _arm(value: object) -> list[float]:
    """Check one saved posterior.

    :param value: the saved ``[alpha, beta]``.
    :returns: the posterior as two floats.
    :raises ValueError: unless it is a list of two positive finite numbers.
    """
    if type(value) is list and len(value) == 2:
        if all(type(x) in (int, float) and 0 < x <= sys.float_info.max for x in value):
            return [float(x) for x in value]
    raise ValueError(f"invalid posterior {value!r}")


def _island(key: str, num_islands: int) -> int:
    """Check one saved island key.

    :param key: the key, which JSON keeps as text.
    :param num_islands: islands of the run.
    :returns: the island.
    :raises ValueError: unless the key is the number of an island written as
        :meth:`ABMCTSController.to_dict` writes it, so ``"00"`` cannot pass for ``"0"``.
    """
    if key.isdecimal() and str(int(key)) == key and int(key) < num_islands:
        return int(key)
    raise ValueError(f"invalid island key {key!r}")


class ABMCTSController:
    """Choose between a new candidate and a refinement by Thompson sampling, as AB-MCTS does.

    Each island has a GEN arm, and each accepted candidate a CONT arm. Every arm has a Beta
    posterior over scores in [0, 1], starting at :data:`PRIOR`; a CONT arm starts with its
    candidate's score, clamped to [0, 1], as one observation. :meth:`select` draws once from
    each arm of the island and takes the highest draw. The draws come from one
    ``random.Random`` seeded once, so a seed repeats the run.

    :param seed: seed of the random generator.
    """

    def __init__(self, seed: int) -> None:
        """Start every arm at the prior; the class lists the parameters."""
        self.rng = random.Random(seed)
        self.gen_arms: dict[int, list[float]] = {}
        self.cont_arms: dict[str, list[float]] = {}

    def select(self, island: int, archive: IslandArchive, inspiration_k: int = 2) -> Selection:
        """Pick the GEN arm of the island or the CONT arm of one of its accepted candidates.

        :param island: island of the next attempt.
        :param archive: archive that holds the island's candidates.
        :param inspiration_k: most inspirations to attach.
        :returns: the selection, with inspirations other than the parent.
        """
        arms = [("GEN", None, self.gen_arms.setdefault(island, list(PRIOR)))]
        for c in archive.elites(island):
            score = min(max(c.score, 0.0), 1.0)
            start = [PRIOR[0] + score, PRIOR[1] + 1.0 - score]
            arms.append(("CONT", c.candidate_id, self.cont_arms.setdefault(c.candidate_id, start)))
        draws = [self.rng.betavariate(alpha, beta) for _, _, (alpha, beta) in arms]
        action, parent_id, _ = arms[draws.index(max(draws))]
        inspirations = archive.sample_inspirations(island, parent_id, inspiration_k)
        return Selection(action, parent_id, island, inspirations)

    def update(
        self, node_id: str | None, island: int, action: Action, score_01: float, improved: bool
    ) -> None:
        """Count the outcome of an attempt in the posterior of its arm.

        An attempt that improved adds its score to alpha and the rest to beta. One that did
        not improve, a failed one included, adds 1 to beta, whatever its score.

        :param node_id: the refined candidate for ``CONT``; ignored for ``GEN``.
        :param island: island of the attempt.
        :param action: the action that :meth:`select` chose.
        :param score_01: the attempt's score in [0, 1].
        :param improved: whether the attempt improved on the best so far.
        :raises ValueError: if ``score_01`` is outside [0, 1].
        :raises KeyError: for ``CONT`` on a candidate that :meth:`select` never offered.
        """
        if not 0.0 <= score_01 <= 1.0:
            raise ValueError(f"score_01 must be within [0, 1], not {score_01!r}")
        if action == "GEN":
            arm = self.gen_arms.setdefault(island, list(PRIOR))
        else:
            arm = self.cont_arms[node_id]
        reward = score_01 if improved else 0.0
        arm[0] += reward
        arm[1] += 1.0 - reward

    def to_dict(self) -> dict:
        """Describe the posteriors and the random state as JSON-compatible data.

        :returns: the checkpoint data, a copy that later draws and updates leave unchanged;
            :meth:`from_dict` resumes the same draws from it.
        """
        version, internal, gauss = self.rng.getstate()
        return {
            "gen_arms": {str(island): list(arm) for island, arm in self.gen_arms.items()},
            "cont_arms": {node: list(arm) for node, arm in self.cont_arms.items()},
            "rng": [version, list(internal), gauss],
        }

    @classmethod
    def from_dict(cls, data: dict, num_islands: int) -> "ABMCTSController":
        """Rebuild a controller that :meth:`to_dict` described, and refuse anything else.

        :param data: the checkpoint data.
        :param num_islands: islands of the run; every GEN arm must belong to one.
        :returns: the controller, which continues the saved draws.
        :raises ValueError: if a key is missing or extra, an island key is not as
            :meth:`to_dict` writes an island of the run, a posterior is invalid, or the random
            state does not load.
        """
        if type(data) is not dict or data.keys() != {"gen_arms", "cont_arms", "rng"}:
            raise ValueError("a controller checkpoint needs exactly gen_arms, cont_arms and rng")
        controller = cls(seed=0)
        try:
            version, internal, gauss = data["rng"]
            controller.rng.setstate((version, tuple(internal), gauss))
            gen_arms = data["gen_arms"].items()
            controller.gen_arms = {_island(i, num_islands): _arm(arm) for i, arm in gen_arms}
            controller.cont_arms = {str(c): _arm(arm) for c, arm in data["cont_arms"].items()}
        except (AttributeError, TypeError, ValueError) as exc:
            raise ValueError(f"invalid controller checkpoint: {exc}") from None
        return controller


@dataclass(frozen=True)
class StopPolicy:
    """GigaEvo-style stoppers, checked before each generation.

    :param max_generations: generations of the whole run.
    :param wall_clock_s: seconds that one drive of the workflow may run. It is a soft limit:
        it is checked only before each generation, so a generation that started runs to its end.
    :param plateau_generations: generations without a new best score that end the run.
    :param attempt_hold_usd: USD that one attempt holds, as a decimal string.
    """

    max_generations: int
    wall_clock_s: float
    plateau_generations: int
    attempt_hold_usd: str

    def check(
        self, generation: int, elapsed_s: float, stale_generations: int, ledger: BudgetLedger
    ) -> StopReason | None:
        """Name the first stopper that fires, in the order of the fields, then the budget.

        The budget stops the run unless both another eval call and another hold of
        ``attempt_hold_usd`` fit. A copy of the ledger tries them, so the ledger's own exact
        rules decide and the ledger is left unchanged.

        :param generation: generations completed.
        :param elapsed_s: seconds since this drive started.
        :param stale_generations: generations since the best score last rose.
        :param ledger: the run's budget.
        :returns: the stop reason, or ``None`` to run another generation.
        """
        if elapsed_s >= self.wall_clock_s:
            return "wall_clock"
        if generation >= self.max_generations:
            return "max_generations"
        if stale_generations >= self.plateau_generations:
            return "plateau"
        probe = replace(ledger, reserved=dict(ledger.reserved))
        try:
            probe.charge_eval_call()
            probe.reserve("", self.attempt_hold_usd)  # the workflow never uses an empty attempt id
        except BudgetExceeded:
            return "budget"
        return None
