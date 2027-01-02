"""cao-server looks after the telemetry receiver in the background (#2197)."""

import asyncio
import threading
from test.api.test_lifespan_inbox import _find_task, _patched_lifespan
from unittest.mock import MagicMock, patch

import pytest

from cli_agent_orchestrator.api import main
from cli_agent_orchestrator.telemetry import launch


@pytest.mark.asyncio
async def test_the_rounds_start_with_the_server_and_end_with_it():
    tasks, daemon = [], object()
    with (
        _patched_lifespan(MagicMock(), tasks),
        patch.object(main, "telemetry_daemon", MagicMock(return_value=daemon)),
    ):
        async with main.lifespan(main.app):
            task = _find_task(tasks, daemon)
            task.cancel.assert_not_called()
        task.cancel.assert_called_once_with()


@pytest.mark.asyncio
async def test_a_round_runs_at_once_beside_the_event_loop_and_a_failure_does_not_end_them(
    monkeypatch,
):
    threads, again = [], threading.Event()

    def look_after(live_terminals):
        threads.append(threading.current_thread())
        if len(threads) > 1:
            again.set()
        raise OSError("full")

    monkeypatch.setattr(launch, "look_after", look_after)
    monkeypatch.setattr(launch, "LOOK_AFTER_SECONDS", 0.01)
    task = asyncio.create_task(main.telemetry_daemon())
    assert await asyncio.to_thread(again.wait, 10)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert threading.main_thread() not in threads
