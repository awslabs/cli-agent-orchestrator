"""The server starts the usage poller, waits for it on shutdown, and prunes usage daily."""

import asyncio
from test.api.test_lifespan_inbox import _FakeTask, _find_task, _patched_lifespan
from unittest.mock import MagicMock, patch

import pytest

from cli_agent_orchestrator.api import main
from cli_agent_orchestrator.services import data_foundation, event_store, memory_usage_receipt
from cli_agent_orchestrator.services.usage_reader import service


@pytest.mark.asyncio
async def test_lifespan_starts_the_poller_and_awaits_it_before_releasing_the_lock():
    tasks, events = [], []
    daemon = object()
    lock = MagicMock()
    lock.release.side_effect = lambda: events.append("lock released")
    real_await = _FakeTask.__await__

    def recorded_await(task):
        if task.source is daemon:
            events.append("cancelled and awaited" if task.cancel.called else "awaited")
        return real_await(task)

    with (
        _patched_lifespan(MagicMock(), tasks),
        patch.object(main.server_lock, "acquire_server_lock", return_value=lock),
        patch.object(service, "usage_poll_daemon", MagicMock(return_value=daemon)) as factory,
        patch.object(_FakeTask, "__await__", recorded_await),
    ):
        async with main.lifespan(main.app):
            factory.assert_called_once_with()
            task = _find_task(tasks, daemon)
            assert task is not None
            task.cancel.assert_not_called()
            assert events == []
    assert events == ["cancelled and awaited", "lock released"]


@pytest.mark.asyncio
async def test_the_daily_sweep_prunes_expired_usage(monkeypatch):
    async def stop(_seconds):
        raise asyncio.CancelledError

    monkeypatch.setattr(event_store, "sweep", MagicMock())
    monkeypatch.setattr(memory_usage_receipt, "sweep", MagicMock())
    monkeypatch.setattr(main.asyncio, "sleep", stop)
    with patch.object(data_foundation, "prune_expired_usage", return_value=0) as prune:
        with pytest.raises(asyncio.CancelledError):
            await main.sweep_events_daily()
    prune.assert_called_once_with()
