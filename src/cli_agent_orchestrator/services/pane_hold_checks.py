"""Background clear-pane checks for the two herdr event readers (#2126)."""

import asyncio
import logging
from typing import Callable, Dict, Optional, Set

logger = logging.getLogger(__name__)


def _end_pane_hold_if_clear(terminal_id: str) -> bool:
    # Imported here to avoid a cycle: terminal_service uses both inbox services.
    from cli_agent_orchestrator.services.terminal_service import end_pane_hold_if_clear

    return end_pane_hold_if_clear(terminal_id)


class PaneHoldChecks:
    """Runs ``end_pane_hold_if_clear`` off the event stream, one per terminal at a time.

    One reader serves the events of every terminal, and a hung pane read lasts
    until the backend's timeout, so the reader must not wait for it. Task state is
    touched only on the event loop; ``forget`` alone may be called from any thread.

    ``on_released(terminal_id)`` runs on a worker thread after a check that left the
    terminal without a hold. The herdr TUI service delivers there what the hold kept back.
    """

    def __init__(self, on_released: Optional[Callable[[str], None]] = None) -> None:
        self._on_released = on_released
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._running: Dict[str, "asyncio.Task[None]"] = {}
        self._again: Set[str] = set()

    def schedule(self, terminal_id: str) -> None:
        """Check the terminal's pane now, or once more after the check that is running."""
        self._loop = asyncio.get_running_loop()
        if terminal_id in self._running:
            # The running read may be older than this event's screen.
            self._again.add(terminal_id)
            return
        self._running[terminal_id] = self._loop.create_task(self._run(terminal_id))

    async def _run(self, terminal_id: str) -> None:
        try:
            while True:
                self._again.discard(terminal_id)
                try:
                    released = await asyncio.to_thread(_end_pane_hold_if_clear, terminal_id)
                    if released and self._on_released is not None:
                        await asyncio.to_thread(self._on_released, terminal_id)
                except Exception as exc:  # noqa: BLE001 - only the hold's end depends on it
                    logger.warning("Clear-pane check failed for %s: %s", terminal_id, exc)
                if terminal_id not in self._again:
                    return
        finally:
            if self._running.get(terminal_id) is asyncio.current_task():
                del self._running[terminal_id]

    def forget(self, terminal_id: str) -> None:
        """Cancel the check of a terminal that is going away; callable from any thread.

        A pane read that has started cannot be interrupted. Its thread ends with the
        read, and finds no hold to end once the terminal is torn down.
        """
        loop = self._loop
        if loop is None:
            return  # nothing was ever scheduled
        try:
            loop.call_soon_threadsafe(self._cancel, terminal_id)
        except RuntimeError:  # loop closed: its tasks are gone with it
            pass

    def _cancel(self, terminal_id: str) -> None:
        self._again.discard(terminal_id)
        task = self._running.pop(terminal_id, None)
        if task is not None:
            task.cancel()

    def cancel_all(self) -> None:
        """Cancel every check (service shutdown; event loop only)."""
        for terminal_id in list(self._running):
            self._cancel(terminal_id)

    async def drain(self) -> None:
        """Wait for every check in flight (tests; reruns included)."""
        while self._running:
            await asyncio.gather(*list(self._running.values()), return_exceptions=True)
