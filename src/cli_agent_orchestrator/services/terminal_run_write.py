"""Bounded best-effort terminal run-state persistence."""

import logging
import time
from typing import Any, Optional

from cli_agent_orchestrator.services import workflow_journal

# A retry starts only while this much time, counted from the first attempt, has not
# passed. One attempt can wait out the journal's busy timeout on a locked database, and
# the script cancel route waits for this write before it answers `cao workflow cancel`,
# whose HTTP timeout is MCP_REQUEST_TIMEOUT. Without the budget a locked journal could
# cost three full waits here (#1651). Fast transient failures still get every attempt.
_RETRY_BUDGET_SECONDS = 1.0


def write_terminal_run_state(
    run_id: str,
    state: str,
    finished_at: Optional[str],
    logger: logging.Logger,
    *metadata: Any,
) -> None:
    """Retry an unconditional terminal write without propagating journal failures."""
    started = time.monotonic()
    for attempt in range(3):
        try:
            workflow_journal.update_run_state(run_id, state, finished_at, *metadata)
            return
        except Exception as exc:  # noqa: BLE001 — terminal settlement is best-effort
            delay = 0.01 * (attempt + 1)
            out_of_budget = time.monotonic() - started + delay > _RETRY_BUDGET_SECONDS
            if attempt == 2 or out_of_budget:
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
                time.sleep(delay)
    return None
