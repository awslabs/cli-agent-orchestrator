"""Bounded best-effort terminal run-state persistence."""

import logging
import time
from typing import Any, Optional

from cli_agent_orchestrator.services import workflow_journal


def write_terminal_run_state(
    run_id: str,
    state: str,
    finished_at: Optional[str],
    logger: logging.Logger,
    *metadata: Any,
) -> Optional[bool]:
    """Retry a guarded terminal write without propagating journal failures."""
    for attempt in range(3):
        try:
            return workflow_journal.settle_run_state_if_running(
                run_id, state, finished_at, *metadata
            )
        except Exception as exc:  # noqa: BLE001 — terminal settlement is best-effort
            if attempt == 2:
                logger.error(
                    "terminal journal write failed for run '%s' state '%s': %s", run_id, state, exc
                )
                return None
            else:
                time.sleep(0.01 * (attempt + 1))
    return None
