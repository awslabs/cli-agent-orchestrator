"""Idle-timeout sweep scheduling and lifespan wiring (#89), without real sleeps."""

import asyncio
from test.api.test_lifespan_inbox import _find_task, _patched_lifespan
from unittest.mock import MagicMock, patch

import pytest

from cli_agent_orchestrator.api import main
from cli_agent_orchestrator.services import cleanup_service


@pytest.mark.asyncio
async def test_idle_sweep_runs_before_sleep_and_survives_a_failed_pass(monkeypatch):
    events = []
    registry = object()

    async def thread(fn, passed_registry):
        assert fn is cleanup_service.sweep_idle_terminals and passed_registry is registry
        events.append("pass")
        if len(events) == 1:
            raise RuntimeError("failed pass")

    async def sleep(delay):
        assert delay == cleanup_service.IDLE_SWEEP_INTERVAL_SECONDS == 60
        events.append("sleep")
        if len(events) > 6:
            pytest.fail("daemon swallowed cancellation")
        if len(events) >= 4:
            raise asyncio.CancelledError

    monkeypatch.setattr(main.asyncio, "to_thread", thread)
    monkeypatch.setattr(main.asyncio, "sleep", sleep)
    with patch.object(main.logger, "exception") as error:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(main.idle_timeout_sweep_daemon(registry), timeout=1)
    assert events == ["pass", "sleep", "pass", "sleep"]
    error.assert_called_once_with("Idle-timeout sweep error")


@pytest.mark.asyncio
async def test_lifespan_starts_idle_sweep_reports_posture_and_cancels_it():
    tasks = []
    daemon = object()
    with (
        _patched_lifespan(MagicMock(), tasks),
        patch.object(cleanup_service, "log_idle_timeout_posture") as posture,
        patch.object(main, "idle_timeout_sweep_daemon", MagicMock(return_value=daemon)) as factory,
    ):
        async with main.lifespan(main.app):
            posture.assert_called_once_with()
            factory.assert_called_once_with(main.app.state.plugin_registry)
            task = _find_task(tasks, daemon)
            assert task is not None
            task.cancel.assert_not_called()
        task.cancel.assert_called_once_with()
