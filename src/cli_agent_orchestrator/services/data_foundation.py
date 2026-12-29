"""Data Foundation P0: ``spawn_edges`` and ``agent_usage`` settings and retention.

``spawn_edges`` rows are written for every launch, like ``launch_records``
(see ``docs/design/data-foundation-p0.md``). Their retention is
``data_foundation.spawn_edges.retention_days``; the edge of a launch that has
not ended is never pruned. ``agent_usage`` rows are kept for
``data_foundation.usage.retention_days`` after their launch ended. Lifecycle
events live in the ``cao_events`` journal
(``services/event_store.py``), not here.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional

from cli_agent_orchestrator.services.config_service import ConfigService

logger = logging.getLogger(__name__)

SPAWN_EDGES_RETENTION_KEY = "data_foundation.spawn_edges.retention_days"

DEFAULT_SPAWN_EDGES_RETENTION_DAYS = 90

USAGE_RETENTION_KEY = "data_foundation.usage.retention_days"
USAGE_POLL_KEY = "data_foundation.usage.poll_seconds"

DEFAULT_USAGE_RETENTION_DAYS = 90
DEFAULT_USAGE_POLL_SECONDS = 30


# The last invalid value logged per key: the usage poller reads its settings on every pass.
_logged_invalid: Dict[str, str] = {}


def _non_negative_int(key: str, default: int) -> int:
    try:
        value = ConfigService.get(key, default=default)
    except Exception:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        if _logged_invalid.get(key) != repr(value):
            _logged_invalid[key] = repr(value)
            logger.warning("Ignoring invalid %s=%r; using %d", key, value, default)
        return default
    _logged_invalid.pop(key, None)
    return value


def spawn_edges_retention_days() -> int:
    """Days ended launches' lineage edges are kept; ``0`` keeps them forever."""
    return _non_negative_int(SPAWN_EDGES_RETENTION_KEY, DEFAULT_SPAWN_EDGES_RETENTION_DAYS)


def usage_retention_days() -> int:
    """Days usage rows are kept after their launch ended; ``0`` keeps them forever."""
    return _non_negative_int(USAGE_RETENTION_KEY, DEFAULT_USAGE_RETENTION_DAYS)


def usage_cutoff() -> Optional[datetime]:
    """Usage of launches that ended before this is expired; ``None`` keeps all."""
    return _cutoff(usage_retention_days())


def usage_poll_seconds() -> int:
    """Seconds between transcript reads; ``0`` turns reading off."""
    return _non_negative_int(USAGE_POLL_KEY, DEFAULT_USAGE_POLL_SECONDS)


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


def prune_expired_usage() -> int:
    """Delete ended launches' usage past its retention window. Never raises."""
    cutoff = usage_cutoff()
    if cutoff is None:
        return 0
    try:
        from cli_agent_orchestrator.clients import database

        return database.prune_agent_usage(cutoff)
    except Exception as e:
        logger.warning(f"Usage prune failed: {e}")
        return 0
