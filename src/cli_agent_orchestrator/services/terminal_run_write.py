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
) -> None:
    """Retry an unconditional terminal write without propagating journal failures."""
    for attempt in range(3):
        try:
            workflow_journal.update_run_state(run_id, state, finished_at, *metadata)
            return
        except Exception as exc:  # noqa: BLE001 — terminal settlement is best-effort
            if attempt == 2:
                logger.error(
                    "terminal journal write failed for run '%s' state '%s': %s", run_id, state, exc
                )
                return None
            else:
                logger.warning(
                    "terminal journal write attempt %d of 3 for run '%s' state '%s' "
                    "failed, retrying: %s",
                    attempt + 1,
                    run_id,
                    state,
                    exc,
                )
                time.sleep(0.01 * (attempt + 1))
    return None
