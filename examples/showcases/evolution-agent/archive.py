"""Island archive of candidates: Pareto elites, dedup by content fingerprint, ring migration."""

import hashlib
import math
import os
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass, replace
from typing import Literal

STATUSES = ("accepted", "rejected", "failed")


def fingerprint(path: str, mode: str, content: bytes) -> str:
    """Fingerprint a file as a candidate left it, so that the same change is evaluated only once.

    Text, content without a NUL byte, is hashed with its CRLF and CR line endings as LF, so a
    change that differs only in its line endings counts as the same change. Binary content is
    hashed as it is. A diff could not serve: its blob ids and its hunks change with the line
    endings.

    :param path: the file's path in the repo.
    :param mode: its git mode, such as ``100644``, or ``deleted``.
    :param content: its bytes; the link text for a symlink.
    :returns: the SHA-256 hex digest.
    """
    if b"\0" not in content:
        content = content.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    return hashlib.sha256(b"\0".join([os.fsencode(path), mode.encode(), content])).hexdigest()


def diff_fingerprint(diff_text: str) -> str:
    """Fingerprint a candidate's diff, so that the same change is evaluated only once.

    CRLF and CR line endings become LF first, so a change that differs only in its line
    endings counts as the same change. Bytes that git output carries as surrogate escapes
    are hashed as the original bytes.

    :param diff_text: the diff against the baseline.
    :returns: the SHA-256 hex digest.
    """
    text = diff_text.replace("\r\n", "\n").replace("\r", "\n")
    return hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()


@dataclass(frozen=True)
class Candidate:
    """One attempt of the evolution loop, scored or not.

    :param candidate_id: id of the attempt; a migrant keeps the id of its original.
    :param parent_id: the candidate it refined, or ``None`` for one made from the baseline.
    :param island: island that holds it.
    :param score: public evaluator score, higher is better; 0 if it was never scored.
    :param holdout_score: holdout mean if the holdout gate ran, else ``None``.
    :param diff_sha256: :func:`diff_fingerprint` of its diff against the baseline.
    :param metrics: numeric metrics from the public evaluator.
    :param patch_summary: one line about the change.
    :param status: ``accepted`` by the holdout gate, ``rejected``, or ``failed`` without a score.
    :param cost_usd: USD billed for the attempt, as a decimal string.
    """

    candidate_id: str
    parent_id: str | None
    island: int
    score: float
    holdout_score: float | None
    diff_sha256: str
    metrics: dict[str, float]
    patch_summary: str
    status: Literal["accepted", "rejected", "failed"]
    cost_usd: str


def finite(value: object) -> bool:
    """Tell whether ``value`` is an int or float within the float range; a bool is not.

    :param value: value to check.
    :returns: ``True`` for a finite number.
    """
    return type(value) in (int, float) and abs(value) <= sys.float_info.max


class IslandArchive:
    """Candidates on islands, with dedup over every diff ever added and ring migration.

    :param num_islands: number of islands.
    :param max_per_island: candidates kept on one island; Pareto elites may pass it.
    :param migrate_every: generations between two calls of :meth:`migrate`, for the caller.
    :raises ValueError: if a parameter is not an int >= 1.
    """

    def __init__(self, num_islands: int, max_per_island: int, migrate_every: int) -> None:
        """Make an empty archive; the class lists the parameters."""
        sizes = (num_islands, max_per_island, migrate_every)
        if not all(type(n) is int and n >= 1 for n in sizes):
            raise ValueError(f"archive sizes must be ints >= 1, not {sizes}")
        self.num_islands, self.max_per_island, self.migrate_every = sizes
        self.islands: list[list[Candidate]] = [[] for _ in range(num_islands)]
        self._seen: set[str] = set()

    def has_diff(self, diff_sha256: str) -> bool:
        """Tell whether a diff was added before, with any status, even if trimmed since.

        :param diff_sha256: :func:`diff_fingerprint` of the diff.
        :returns: ``True`` if the archive has seen it.
        """
        return diff_sha256 in self._seen

    def add(self, candidate: Candidate) -> None:
        """Add a candidate, register its diff, and trim its island to ``max_per_island``.

        Trimming never drops a Pareto elite (:meth:`pareto_front` without secondary keys).
        It drops failed and rejected candidates first, then the accepted ones with the
        lowest score.

        :param candidate: the candidate.
        :raises ValueError: if the island is out of range, the status is unknown, a score or
            metric is not a finite number, or a field has the wrong type; nothing is added.
        """
        c = candidate
        scores = [c.score] + ([] if c.holdout_score is None else [c.holdout_score])
        texts = (c.candidate_id, c.diff_sha256, c.patch_summary, c.cost_usd)
        valid = (
            type(c.island) is int
            and 0 <= c.island < self.num_islands
            and c.status in STATUSES
            and type(c.metrics) is dict
            and all(map(finite, [*scores, *c.metrics.values()]))
            and all(type(text) is str for text in (*texts, *c.metrics))
            and (c.parent_id is None or type(c.parent_id) is str)
        )
        if not valid:
            raise ValueError(f"invalid candidate {c!r}")
        self._seen.add(c.diff_sha256)
        members = self.islands[c.island]
        members.append(c)
        elites = {id(e) for e in self.pareto_front(c.island)}
        others = [m for m in members if id(m) not in elites]
        others.sort(key=lambda m: (m.status == "accepted", m.score))
        drop = {id(m) for m in others[: max(len(members) - self.max_per_island, 0)]}
        members[:] = [m for m in members if id(m) not in drop]

    def elites(self, island: int) -> list[Candidate]:
        """List the accepted candidates of an island, oldest first.

        :param island: the island.
        :returns: its accepted candidates.
        """
        return [c for c in self.islands[island] if c.status == "accepted"]

    def pareto_front(self, island: int, secondary_keys: Sequence[str] = ()) -> list[Candidate]:
        """List the accepted candidates of an island that no other accepted candidate dominates.

        One candidate dominates another if it is at least as good on every objective and
        better on one. The objectives are ``score`` and each secondary key of ``metrics``,
        all higher-is-better; a candidate without a key has the worst value for it.

        :param island: the island.
        :param secondary_keys: metric names to compare after the score.
        :returns: the non-dominated candidates, oldest first.
        """
        elites = self.elites(island)
        points = [(c.score, *(c.metrics.get(k, -math.inf) for k in secondary_keys)) for c in elites]
        return [
            c
            for c, p in zip(elites, points)
            if not any(q != p and all(a >= b for a, b in zip(q, p)) for q in points)
        ]

    def sample_inspirations(
        self, island: int, exclude_id: str | None = None, k: int = 2
    ) -> tuple[Candidate, ...]:
        """Pick elites to show a mutator: the best one, then a spread of the others.

        A deterministic take on ShinkaEvolve's top-k plus archive inspirations: the
        accepted candidate with the top score first, then candidates evenly spaced over the
        rest of the ranking, down to the lowest, so the prompt shows the best idea and
        different ones.

        :param island: island to pick from.
        :param exclude_id: candidate to leave out, such as the parent being refined.
        :param k: most candidates to pick.
        :returns: at most ``k`` accepted candidates, best first.
        """
        ranked = sorted(
            (c for c in self.elites(island) if c.candidate_id != exclude_id), key=lambda c: -c.score
        )
        if k < 1 or not ranked:
            return ()
        rest, n = ranked[1:], min(k - 1, len(ranked) - 1)
        return (ranked[0], *(rest[(i + 1) * len(rest) // n - 1] for i in range(n)))

    def migrate(self) -> int:
        """Copy the best accepted candidate of each island to the next one in a ring.

        The bests are taken before any copy, so one call moves a candidate one island at
        most. A copy is skipped if its diff is already on the next island.

        :returns: the number of copies that the next island keeps; trimming a full island can
            drop a copy at once.
        """
        bests = [
            max(self.elites(i), key=lambda c: c.score, default=None)
            for i in range(self.num_islands)
        ]
        moved = 0
        for i, best in enumerate(bests):
            to = (i + 1) % self.num_islands
            if best is None or any(c.diff_sha256 == best.diff_sha256 for c in self.islands[to]):
                continue
            migrant = replace(best, island=to)
            self.add(migrant)
            moved += any(c is migrant for c in self.islands[to])
        return moved

    def to_dict(self) -> dict:
        """Describe the archive as JSON-compatible data for a checkpoint.

        :returns: the sizes, the candidates of each island, and every diff seen.
        """
        return {
            "num_islands": self.num_islands,
            "max_per_island": self.max_per_island,
            "migrate_every": self.migrate_every,
            "islands": [[asdict(c) for c in members] for members in self.islands],
            "seen": sorted(self._seen),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "IslandArchive":
        """Rebuild an archive that :meth:`to_dict` described, and refuse anything else.

        Adding the candidates again in their order rebuilds the same islands, so the data
        must equal what :meth:`to_dict` of the rebuilt archive returns.

        :param data: the checkpoint data.
        :returns: the archive.
        :raises ValueError: unless the data is exactly what :meth:`to_dict` writes for some
            archive.
        """
        try:
            archive = cls(data["num_islands"], data["max_per_island"], data["migrate_every"])
            for members in data["islands"]:
                for row in members:
                    archive.add(Candidate(**row))
            seen = data["seen"]
            # Checked here: to_dict writes an empty archive's seen back as it came, any types.
            if type(seen) is not list or not all(type(s) is str for s in seen):
                raise ValueError("seen must be a list of fingerprints")
            archive._seen.update(seen)
            same = archive.to_dict() == data
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"invalid archive checkpoint: {exc}") from None
        if not same:
            raise ValueError("an archive checkpoint must be exactly what to_dict writes")
        return archive
