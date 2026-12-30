"""Data Foundation P0: ``spawn_edges`` retention.

``spawn_edges`` rows are written for every launch, like ``launch_records``
(see ``docs/design/data-foundation-p0.md``). Their retention is
``data_foundation.spawn_edges.retention_days``; the edge of a launch that has
not ended is never pruned. Lifecycle events live in the ``cao_events`` journal
(``services/event_store.py``), not here.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from cli_agent_orchestrator.services.config_service import ConfigService

logger = logging.getLogger(__name__)

SPAWN_EDGES_RETENTION_KEY = "data_foundation.spawn_edges.retention_days"

DEFAULT_SPAWN_EDGES_RETENTION_DAYS = 90


def _retention_days(key: str, default: int) -> int:
    try:
        value = ConfigService.get(key, default=default)
    except Exception:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        logger.warning("Ignoring invalid %s=%r; using %d", key, value, default)
        return default
    return value


def spawn_edges_retention_days() -> int:
    """Days ended launches' lineage edges are kept; ``0`` keeps them forever."""
    return _retention_days(SPAWN_EDGES_RETENTION_KEY, DEFAULT_SPAWN_EDGES_RETENTION_DAYS)


def _cutoff(days: int) -> Optional[datetime]:
    """Rows older than this expire; ``None`` keeps all. Never raises.

    A window past the calendar's start (``retention_days=10000000``) saturates to
    the earliest datetime, so nothing expires instead of the sweep raising.
    """
    if days == 0:
        return None
    try:
        return datetime.now(timezone.utc) - timedelta(days=days)
    except OverflowError:
        return datetime.min.replace(tzinfo=timezone.utc)


def prune_expired_spawn_edges() -> int:
    """Delete ended launches' edges past their retention window. Never raises.

    An edge that another kept edge names as its parent stays (see
    ``database.prune_spawn_edges``).
    """
    cutoff = _cutoff(spawn_edges_retention_days())
    if cutoff is None:
        return 0
    try:
        from cli_agent_orchestrator.clients import database

        return database.prune_spawn_edges(cutoff)
    except Exception as e:
        logger.warning(f"Spawn edge prune failed: {e}")
        return 0
