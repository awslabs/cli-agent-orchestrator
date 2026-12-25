"""Shared recall metrics for fixture evaluation and staged memory maintenance."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any


def first_rank(keys: Sequence[str], gold: set[str]) -> int | None:
    return next((position for position, key in enumerate(keys, 1) if key in gold), None)


def precision_at(ranks: Sequence[int | None], limit: int) -> float:
    if not ranks:
        raise ValueError("cannot score without gold probes")
    return sum(rank is not None and rank <= limit for rank in ranks) / len(ranks)


async def score_recall(
    service: Any,
    probes: Sequence[tuple[str, str]],
    *,
    scope: str,
    context: dict[str, str],
    sort_by: str,
    multihop_probes: Sequence[tuple[str, tuple[str, ...]]] = (),
) -> dict[str, float]:
    """Use real recall with frozen (query, gold key) probes; never record access."""
    if not probes:
        raise ValueError("cannot score without gold probes")
    ranks = []
    for query, gold in probes:
        results = await service.recall(
            query=query,
            scope=scope,
            terminal_context=context,
            scan_all=True,
            record_access=False,
            search_mode="bm25" if sort_by == "bm25" else "hybrid",
            sort_by="recency",
            limit=5,
        )
        ranks.append(first_rank([note.key for note in results if not note.is_related], {gold}))
    metrics = {"p1": precision_at(ranks, 1), "p3": precision_at(ranks, 3)}
    if multihop_probes:
        hits = 0
        for query, targets in multihop_probes:
            results = await service.recall(
                query=query,
                scope=scope,
                terminal_context=context,
                scan_all=True,
                record_access=False,
                sort_by="recency",
                limit=5,
                include_related=True,
                search_mode="bm25" if sort_by == "bm25" else "hybrid",
            )
            hits += set(targets) <= {note.key for note in results}
        metrics["multihop_full"] = hits / len(multihop_probes)
    return metrics
