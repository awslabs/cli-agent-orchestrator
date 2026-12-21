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
) -> bool:
    """Retry an unconditional terminal write without propagating journal failures.

    Returns ``False`` when all three attempts failed. The caller marks its live
    record with that outcome, so the status route can report the record's terminal
    state rather than a row that no attempt reached.
    """
    for attempt in range(3):
        try:
            workflow_journal.update_run_state(run_id, state, finished_at, *metadata)
            return True
        except Exception as exc:  # noqa: BLE001 — terminal settlement is best-effort
            if attempt == 2:
                logger.error(
                    "terminal journal write failed for run '%s' state '%s': %s", run_id, state, exc
                )
            else:
                time.sleep(0.01 * (attempt + 1))
    return False
