"""Tests for the herdr inbox-watcher branch of the FastAPI lifespan.

After the event-driven refactor (#273), the tmux backend delivers inbox messages
through the in-process FIFO -> EventBus pipeline (StatusMonitor / LogWriter /
InboxService consumers started unconditionally in the lifespan), so there is no
longer a tmux ``PollingObserver`` watchdog branch. The lifespan starts an extra
watcher ONLY for the herdr backend:

- HerdrBackend -> HerdrInboxService (socket events), scheduled as an asyncio task
- anything else -> nothing extra (the EventBus consumers above handle it)

These tests pin the herdr startup wiring and its matching shutdown teardown.
Everything external is mocked, so no herdr socket, database, or real background
task is created. The exception is the test with a busy delivery lock: it delivers
for real, from a database of its own.

Mocking notes:
- ``asyncio.create_task`` is replaced with a fake that returns a ``_FakeTask``.
  A real task can't be created from ``MagicMock().start()`` (not a coroutine),
  and we need to spy on ``.cancel()`` while still being awaitable for the
  ``await task`` in shutdown. ``_FakeTask`` raises ``CancelledError`` once
  cancelled, exercising the ``except asyncio.CancelledError`` branch.
- ``MagicMock(spec=HerdrBackend)`` satisfies ``isinstance(backend, HerdrBackend)``.
"""

import asyncio
import threading
from contextlib import ExitStack, contextmanager
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest

from cli_agent_orchestrator.api.main import app, lifespan
from cli_agent_orchestrator.backends.herdr_app_backend import HerdrAppBackend
from cli_agent_orchestrator.backends.herdr_backend import HerdrBackend
from cli_agent_orchestrator.clients.database import create_inbox_message, create_terminal
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.plugins import PluginRegistry
from cli_agent_orchestrator.services import herdr_inbox_service
from cli_agent_orchestrator.services import inbox_service as inbox_module

# --- Test doubles -------------------------------------------------------


class _FakeTask:
    """Stand-in for asyncio.Task: awaitable and records ``cancel()`` calls.

    Mirrors the one behavior shutdown depends on: awaiting a task that has been
    cancelled raises ``CancelledError``. ``source`` keeps the original argument
    passed to ``create_task`` so a specific task can be located in assertions.
    """

    def __init__(self, source: object) -> None:
        self.source = source
        # Close real coroutines so Python does not warn "never awaited".
        if asyncio.iscoroutine(source):
            source.close()
        self.cancel = MagicMock(name="cancel")

    def __await__(self):
        async def _body() -> None:
            if self.cancel.called:
                raise asyncio.CancelledError()
            return None

        return _body().__await__()


def _make_fake_create_task(tasks: list) -> object:
    """Build a ``create_task`` replacement that records every created task."""

    def _fake_create_task(coro, *_args, **_kwargs) -> _FakeTask:
        task = _FakeTask(coro)
        tasks.append(task)
        return task

    return _fake_create_task


def _find_task(tasks: list, source: object) -> "_FakeTask | None":
    """Return the recorded task created from ``source``, or None."""
    for task in tasks:
        if task.source is source:
            return task
    return None


async def _fake_flow_daemon() -> None:
    """Replacement for flow_daemon so create_task gets a closeable coroutine."""


async def _fake_opencode_daemon(registry: object) -> None:
    """Replacement for opencode_inbox_delivery_daemon (takes a registry arg)."""
    del registry


@contextmanager
def _patched_lifespan(backend: object, tasks: list):
    """Patch every external dependency the lifespan touches at startup/shutdown.

    Yields a namespace of the mocks tests assert against.
    """
    with ExitStack() as stack:

        def patch_main(name: str, **kwargs):
            return stack.enter_context(patch(f"cli_agent_orchestrator.api.main.{name}", **kwargs))

        # Intercept task creation so no real background tasks run.
        stack.enter_context(patch("asyncio.create_task", _make_fake_create_task(tasks)))

        # No-op the side-effecting startup calls.
        patch_main("setup_logging")
        patch_main("init_db")
        stack.enter_context(
            patch(
                "cli_agent_orchestrator.services.memory_reconciliation.reconcile_memory_startup",
                return_value=None,
            )
        )
        patch_main("cleanup_old_data")
        patch_main("flow_daemon", new=_fake_flow_daemon)
        patch_main("opencode_inbox_delivery_daemon", new=_fake_opencode_daemon)

        namespace = SimpleNamespace(
            get_backend=patch_main("get_backend", return_value=backend),
            herdr_cls=patch_main("HerdrInboxService"),
            herdr_app_cls=patch_main("HerdrAppInboxService"),
            set_svc=patch_main("set_herdr_inbox_service"),
            load=stack.enter_context(patch.object(PluginRegistry, "load", new_callable=AsyncMock)),
            teardown=stack.enter_context(
                patch.object(PluginRegistry, "teardown", new_callable=AsyncMock)
            ),
        )
        yield namespace


class TestLifespanInboxWiring:
    """Startup + shutdown wiring for the herdr inbox watcher."""

    @pytest.mark.asyncio
    async def test_herdr_backend_starts_service_and_sets_registry(self) -> None:
        """Herdr backend builds the service, registers it, and schedules start()."""
        # Arrange
        tasks: list = []
        backend = MagicMock(spec=HerdrBackend)
        backend.herdr_session = "cao"

        # Act
        with _patched_lifespan(backend, tasks) as mocks:
            async with lifespan(app):
                # Assert (startup)
                mocks.herdr_cls.assert_called_once_with(
                    herdr_session="cao",
                    delivery_callback=ANY,
                )
                # The delivery callback must be a callable closure.
                callback = mocks.herdr_cls.call_args.kwargs["delivery_callback"]
                assert callable(callback)

                svc = mocks.herdr_cls.return_value
                mocks.set_svc.assert_called_once_with(svc)

                # svc.start() was scheduled as a task.
                svc.start.assert_called_once()
                assert _find_task(tasks, svc.start.return_value) is not None

    @pytest.mark.asyncio
    async def test_herdr_delivery_callback_forwards_trigger_source(self) -> None:
        """The callback forwards its source so delivery log lines carry the
        trigger tag — docs/herdr.md promises a dead event path is visible in
        the logs, and the live smoke's verdict reads that tag."""
        tasks: list = []
        backend = MagicMock(spec=HerdrBackend)
        backend.herdr_session = "cao"
        with _patched_lifespan(backend, tasks) as mocks:
            async with lifespan(app):
                callback = mocks.herdr_cls.call_args.kwargs["delivery_callback"]
                with patch(
                    "cli_agent_orchestrator.api.main.inbox_service.deliver_pending",
                    return_value=1,
                ) as deliver:
                    assert callback("tid1", "herdr-event") == 1
                deliver.assert_called_once_with(
                    "tid1",
                    registry=ANY,
                    source="herdr-event",
                    wait_for_lock=False,
                    deferred_pane_hold_check=mocks.herdr_cls.return_value.schedule_pane_hold_check,
                )

    @pytest.mark.asyncio
    async def test_a_herdr_event_does_not_wait_for_a_worker_that_is_being_closed(
        self, isolated_memory_db, monkeypatch
    ) -> None:
        """The event runs on the API's loop, and a teardown can hold the delivery lock for seconds.

        The lock is free again only after another callback of the loop has run. The settle
        retry then types the waiting message. Real: the herdr service, the delivery and the
        database. Replaced: the status, the paste and the retry interval.
        """
        create_terminal("worker", "cao-s", "w1", "claude_code")
        create_inbox_message("boss", "worker", "report")
        backend = MagicMock(spec=HerdrBackend, herdr_session="cao")
        monitor = MagicMock()
        monitor.get_status.return_value = TerminalStatus.IDLE
        paste = MagicMock(return_value=0)
        monkeypatch.setattr("cli_agent_orchestrator.backends.registry._backend", backend)
        monkeypatch.setattr(inbox_module, "status_monitor", monitor)
        monkeypatch.setattr(inbox_module.terminal_service, "dispatch_input", paste)
        monkeypatch.setattr(herdr_inbox_service, "_SETTLE_RETRY_INTERVAL", 0)
        locked, other_callback = threading.Event(), threading.Event()
        ran_in_time = []

        def close_worker() -> None:
            with inbox_module.inbox_service.hold_delivery_if_idle("worker"):
                locked.set()
                ran_in_time.append(other_callback.wait(5))

        closing = threading.Thread(target=close_worker)
        with _patched_lifespan(backend, []) as mocks:
            async with lifespan(app):
                callback = mocks.herdr_cls.call_args.kwargs["delivery_callback"]

                def deliver(terminal_id: str, source: str) -> int:
                    if source == "herdr-settle":  # in a thread, so the loop goes on
                        closing.join()
                    return callback(terminal_id, source)

                service = herdr_inbox_service.HerdrInboxService(delivery_callback=deliver)
                service._loop = asyncio.get_running_loop()
                service.register_terminal("worker", "w1:p1")
                closing.start()
                assert locked.wait(5)
                service._loop.call_soon(other_callback.set)
                await service._dispatch_event(
                    {
                        "event": "pane.agent_status_changed",
                        "data": {"pane_id": "w1:p1", "agent_status": "idle"},
                    }
                )
                await asyncio.gather(*service._settle_tasks.values())

        assert ran_in_time == [True]
        paste.assert_called_once()
        assert paste.call_args.args == ("worker", "report")

    @pytest.mark.asyncio
    async def test_tmux_backend_skips_herdr_service(self) -> None:
        """Non-herdr backend starts no extra herdr watcher.

        The tmux path relies on the EventBus consumers started unconditionally
        earlier in the lifespan; no HerdrInboxService is constructed.
        """
        # Arrange
        tasks: list = []
        backend = MagicMock()  # not a HerdrBackend instance

        # Act
        with _patched_lifespan(backend, tasks) as mocks:
            async with lifespan(app):
                # Assert (startup): the herdr path must not run.
                mocks.herdr_cls.assert_not_called()
                mocks.set_svc.assert_not_called()

    @pytest.mark.asyncio
    async def test_herdr_shutdown_cancels_task_and_clears_registry(self) -> None:
        """On exit the herdr path cancels its task and clears the registry."""
        # Arrange
        tasks: list = []
        backend = MagicMock(spec=HerdrBackend)
        backend.herdr_session = "cao"

        # Act
        with _patched_lifespan(backend, tasks) as mocks:
            async with lifespan(app):
                svc = mocks.herdr_cls.return_value
            # Assert (shutdown — after context exit)
            herdr_task = _find_task(tasks, svc.start.return_value)
            assert herdr_task is not None
            herdr_task.cancel.assert_called_once()
            # Registry is cleared back to None on shutdown.
            mocks.set_svc.assert_any_call(None)

    @pytest.mark.asyncio
    async def test_tmux_shutdown_has_no_herdr_task(self) -> None:
        """On exit the tmux path has no herdr task to cancel."""
        # Arrange
        tasks: list = []
        backend = MagicMock()  # not a HerdrBackend instance

        # Act
        with _patched_lifespan(backend, tasks) as mocks:
            async with lifespan(app):
                pass
            # Assert (shutdown — after context exit): no herdr task was created.
            mocks.herdr_cls.assert_not_called()
            assert _find_task(tasks, mocks.herdr_cls.return_value.start.return_value) is None

    @pytest.mark.asyncio
    async def test_incomplete_deferred_recovery_starts_retry_task_and_cancels_it(self) -> None:
        """A transient startup DB failure schedules bounded recovery retry wiring."""

        tasks: list = []
        backend = MagicMock()  # tmux-like: no extra Herdr service needed here
        retry_called = MagicMock(name="retry_called")
        retry_sources: list = []

        async def fake_retry() -> None:
            retry_called()

        def retry_factory():
            source = fake_retry()
            retry_sources.append(source)
            return source

        retry_mock = MagicMock(name="retry_recovery", side_effect=retry_factory)

        with (
            patch(
                "cli_agent_orchestrator.api.main.terminal_service."
                "recover_interrupted_deferred_init_external_owners",
                new_callable=AsyncMock,
                return_value=False,
            ) as recover,
            patch(
                "cli_agent_orchestrator.api.main.terminal_service."
                "retry_interrupted_deferred_init_external_owners",
                new=retry_mock,
            ),
            _patched_lifespan(backend, tasks),
        ):
            async with lifespan(app):
                recover.assert_awaited_once_with()
                retry_mock.assert_called_once_with()
                assert len(retry_sources) == 1
                retry_task = _find_task(tasks, retry_sources[0])
                assert retry_task is not None
                retry_task.cancel.assert_not_called()

            retry_task.cancel.assert_called_once()
            # The fake create_task closes rather than runs the coroutine.
            retry_called.assert_not_called()


class TestLifespanHerdrAppWiring:
    """Startup + shutdown wiring for the herdr-app (herdr-core) inbox."""

    @pytest.mark.asyncio
    async def test_herdr_app_backend_starts_and_stops_service(self) -> None:
        tasks: list = []
        backend = MagicMock(spec=HerdrAppBackend)
        with _patched_lifespan(backend, tasks) as mocks:
            async with lifespan(app):
                mocks.herdr_app_cls.assert_called_once_with(backend, ANY)
                assert callable(mocks.herdr_app_cls.call_args.args[1])
                mocks.herdr_cls.assert_not_called()
                svc = mocks.herdr_app_cls.return_value
                mocks.set_svc.assert_called_once_with(svc)
                svc.start.assert_called_once()
                task = _find_task(tasks, svc.start.return_value)
                assert task is not None
                task.cancel.assert_not_called()
            task.cancel.assert_called_once()
            mocks.set_svc.assert_called_with(None)

    @pytest.mark.asyncio
    async def test_delivery_callback_delivers_pending(self) -> None:
        tasks: list = []
        backend = MagicMock(spec=HerdrAppBackend)
        with (
            _patched_lifespan(backend, tasks) as mocks,
            patch("cli_agent_orchestrator.api.main.inbox_service") as inbox,
        ):
            async with lifespan(app):
                callback = mocks.herdr_app_cls.call_args.args[1]
                callback("aaaa0001")
                inbox.deliver_pending.assert_called_once_with("aaaa0001", registry=ANY)

    @pytest.mark.asyncio
    async def test_tmux_and_herdr_backends_skip_herdr_app_service(self) -> None:
        for backend in (MagicMock(), MagicMock(spec=HerdrBackend)):
            if isinstance(backend, HerdrBackend):
                backend.herdr_session = "cao"
            tasks: list = []
            with _patched_lifespan(backend, tasks) as mocks:
                async with lifespan(app):
                    mocks.herdr_app_cls.assert_not_called()
