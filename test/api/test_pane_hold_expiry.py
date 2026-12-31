"""How long a pane-check hold lasts, and what a refusal nobody retries leaves behind (#2126).

The real app, database, inbox, delivery, status and Claude Code detection run. Only the herdr
pane and the clock that times a hold are simulated.
"""

import ast
import asyncio
import os
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cli_agent_orchestrator.clients import database as db
from cli_agent_orchestrator.models.inbox import MessageStatus, OrchestrationType
from cli_agent_orchestrator.models.terminal import TerminalInputBlockedError, TerminalStatus
from cli_agent_orchestrator.services import cleanup_service
from cli_agent_orchestrator.services import inbox_service as inbox_module
from cli_agent_orchestrator.services import terminal_service as ts
from cli_agent_orchestrator.services.herdr_app_inbox_service import HerdrAppInboxService
from cli_agent_orchestrator.services.herdr_inbox_service import HerdrInboxService
from cli_agent_orchestrator.services.inbox_service import inbox_service

FIXTURES = Path(__file__).parent.parent / "providers" / "fixtures"
DIALOG = (FIXTURES / "claude_code_896_herdr_single_question.txt").read_text(encoding="utf-8")
READY = (FIXTURES / "claude_code_896_herdr_idle.txt").read_text(encoding="utf-8")

WORKER, SENDER = "abcdef12", "abcdef34"
HELD = f"Native-status pane check held input to {WORKER}"
RELEASED = f"Native-status pane check released {WORKER}"
LASTS = f"Native-status pane check has held input to {WORKER} for "
# What the first refusal of a held inbox message writes, and at which level.
HOLD_LINES = {
    HELD: "INFO",
    f"Failed to send input to terminal {WORKER}": "ERROR",
    f"Terminal {WORKER} cannot take input yet": "WARNING",
}


class Herdr:
    """The simulated pane: what is on screen, what herdr reports, what was typed; and the clock."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.backend = MagicMock()
        self.backend.supports_event_inbox.return_value = True
        self.backend.event_inbox_confirms_submit.return_value = False
        self.shows(DIALOG)
        self.reports(TerminalStatus.IDLE)

    def shows(self, screen: str) -> None:
        self.backend.get_history.return_value = screen

    def reports(self, status: TerminalStatus) -> None:
        self.backend.get_native_status.return_value = status

    @property
    def typed(self) -> list:
        return [c.args[2] for c in self.backend.send_keys.call_args_list]

    def sweeps(self, minutes: float, every: float = 30) -> None:
        """Let ``minutes`` pass with a reconciliation sweep every 30 seconds, as on a server."""
        for _ in range(int(minutes * 60 / every)):
            self.now += every
            inbox_service.reconcile_orphaned_messages()


@pytest.fixture
def herdr(isolated_memory_db, monkeypatch, caplog):
    pane = Herdr()
    monkeypatch.setattr("cli_agent_orchestrator.backends.registry._backend", pane.backend)
    monkeypatch.setattr(ts, "_monotonic", lambda: pane.now, raising=False)
    # A message is due for the sweep at once: its age is wall-clock time in the database.
    monkeypatch.setattr(inbox_module, "INBOX_RECONCILE_GRACE_SECONDS", -1)
    for terminal_id in (WORKER, SENDER):
        db.create_terminal(terminal_id, "cao-hold", f"developer-{terminal_id}", "claude_code")
    ts._pane_check_holding.clear()
    caplog.set_level("DEBUG")
    yield pane
    ts._pane_check_holding.clear()
    for terminal_id in (WORKER, SENDER):
        ts.provider_manager.cleanup_provider(terminal_id)
        inbox_service._typed_unconfirmed_at.pop(terminal_id, None)


def _send(client, text: str) -> dict:
    reply = client.post(
        f"/terminals/{WORKER}/inbox/messages", params={"sender_id": SENDER, "message": text}
    )
    assert reply.status_code == 200, reply.text
    return reply.json()


def _refused_input(client, orchestration_type: str) -> None:
    reply = client.post(
        f"/terminals/{WORKER}/input",
        params={
            "sender_id": SENDER,
            "message": "do the task",
            "orchestration_type": orchestration_type,
        },
    )
    assert reply.status_code == 409, reply.text
    assert "a dialog is open on screen" in reply.json()["detail"]


def _statuses() -> list:
    return [m.status for m in db.get_inbox_messages(WORKER, limit=10)]


def _levels(caplog, text: str) -> list:
    return [r.levelname for r in caplog.records if text in r.getMessage()]


def _assert_logged_as_a_new_hold(caplog) -> None:
    for line, level in HOLD_LINES.items():
        assert _levels(caplog, line) == [level], line


class TestAHoldThatLasts:
    def test_one_warning_after_ten_minutes_and_no_delivery(self, client, herdr, caplog):
        assert _send(client, "first")["delivery"] == "queued"
        herdr.sweeps(9.5)
        assert _levels(caplog, LASTS) == []

        herdr.sweeps(0.5)
        assert _levels(caplog, LASTS) == ["WARNING"]
        (warning,) = [r.getMessage() for r in caplog.records if LASTS in r.getMessage()]
        assert f"{LASTS}10 minutes" in warning
        assert "Look at the pane" in warning
        assert "type into it" in warning
        assert "wait until CAO reads a screen there without a dialog" in warning

        herdr.sweeps(60)
        assert _levels(caplog, LASTS) == ["WARNING"]
        assert herdr.typed == []
        assert _statuses() == [MessageStatus.PENDING]

        # Once the dialog is gone the message is typed, as before.
        herdr.shows(READY)
        herdr.sweeps(0.5)
        assert _levels(caplog, RELEASED) == ["INFO"]
        assert len(herdr.typed) == 1 and "first" in herdr.typed[0]
        assert _statuses() == [MessageStatus.DELIVERED]

    def test_each_hold_is_timed_from_its_own_start(self, client, herdr, caplog):
        _send(client, "first")
        herdr.sweeps(12)
        herdr.shows(READY)
        herdr.sweeps(0.5)
        assert _statuses() == [MessageStatus.DELIVERED]

        caplog.clear()
        herdr.now += 60
        herdr.shows(DIALOG)
        # The provider is in the turn it was just given; herdr says that turn is over.
        herdr.reports(TerminalStatus.COMPLETED)
        ts.provider_manager.cleanup_provider(WORKER)
        inbox_service._typed_unconfirmed_at.clear()
        _send(client, "second")
        _assert_logged_as_a_new_hold(caplog)
        herdr.sweeps(9.5)
        assert _levels(caplog, LASTS) == []
        herdr.sweeps(0.5)
        assert _levels(caplog, LASTS) == ["WARNING"]

    def test_slow_sweeps_do_not_restart_a_hold(self, client, herdr, caplog):
        """A sweep waits for every receiver, so hung status reads stretch the period."""
        _send(client, "first")
        caplog.clear()
        herdr.sweeps(120, every=150)
        assert _levels(caplog, LASTS) == ["WARNING"]
        for line in HOLD_LINES:
            assert _levels(caplog, line) == ["DEBUG"] * 48, line

    @pytest.mark.parametrize("busy", [False, True])
    def test_slow_reads_in_a_retry_do_not_restart_its_hold(self, client, herdr, caplog, busy):
        """One retry can take longer than the stale window: herdr CLI calls have long timeouts."""
        _send(client, "first")
        caplog.clear()

        def slow(value):
            def read(*_args, **_kwargs):
                herdr.now += 70
                return value

            return read

        herdr.backend.get_native_status.side_effect = slow(TerminalStatus.IDLE)
        herdr.backend.get_history.side_effect = slow(DIALOG)
        herdr.sweeps(20)
        assert _levels(caplog, LASTS) == ["WARNING"]
        for line in HOLD_LINES:
            assert _levels(caplog, line) == ["DEBUG"] * 40, line

        # The answered dialog is seen to be gone by an equally slow retry.
        reported = TerminalStatus.PROCESSING if busy else TerminalStatus.IDLE
        herdr.backend.get_native_status.side_effect = slow(reported)
        herdr.backend.get_history.side_effect = slow(READY)
        herdr.sweeps(0.5)
        assert _levels(caplog, RELEASED) == ["INFO"]
        assert len(herdr.typed) == (0 if busy else 1)

    def test_a_missed_delivery_lock_does_not_end_the_running_retry(self, herdr):
        """Only the attempt that acquired the delivery lock may end the retry mark."""
        db.create_inbox_message(SENDER, WORKER, "first")
        assert inbox_service.deliver_pending(WORKER) == inbox_module.DELIVERY_DEFERRED
        assert WORKER in ts._pane_check_holding

        retry_started, finish_retry = threading.Event(), threading.Event()
        results = []
        errors = []

        def slow_status(*_args, **_kwargs):
            retry_started.set()
            assert finish_retry.wait(30)
            return TerminalStatus.PROCESSING

        def retry() -> None:
            try:
                results.append(inbox_service.deliver_pending(WORKER))
            except Exception as exc:  # pragma: no cover - asserted below
                errors.append(exc)

        herdr.backend.get_native_status.side_effect = slow_status
        attempt_a = threading.Thread(target=retry)
        attempt_a.start()
        try:
            assert retry_started.wait(10)
            assert (
                inbox_service.deliver_pending(WORKER, wait_for_lock=False)
                == inbox_module.DELIVERY_DEFERRED
            )
            herdr.now += ts._PANE_HOLD_STALE_SECONDS + 1
            hold = ts._pane_check_holding[WORKER]
            assert hold.retrying
            assert not hold.expired(herdr.now)
        finally:
            finish_retry.set()
            attempt_a.join(10)

        assert not attempt_a.is_alive()
        assert errors == []
        assert results == [inbox_module.DELIVERY_DEFERRED]

    def test_an_assign_refused_between_slow_sweeps_does_not_restart_a_hold(
        self, client, herdr, caplog
    ):
        _send(client, "first")
        caplog.clear()
        for _ in range(6):
            herdr.now += 130
            _refused_input(client, "assign")
            herdr.sweeps(0.5)
        assert _levels(caplog, LASTS) == ["WARNING"]
        # The assigns are lost sends, each logged in full; the retries are repeats.
        assert _levels(caplog, HELD) == ["INFO", "DEBUG"] * 6

    @pytest.mark.parametrize(
        "status", [TerminalStatus.PROCESSING, TerminalStatus.WAITING_USER_ANSWER]
    )
    @pytest.mark.parametrize("screen", [DIALOG, "", RuntimeError("socket closed")])
    def test_one_warning_while_the_agent_reads_as_busy(self, client, herdr, caplog, status, screen):
        """No retry gets as far as the pane check then, but each one reads the pane."""
        _send(client, "first")
        herdr.sweeps(5)
        herdr.reports(status)
        if screen != DIALOG:
            _unreadable(herdr, screen)
        herdr.sweeps(4.5)
        assert _levels(caplog, LASTS) == []
        herdr.sweeps(0.5)
        assert _levels(caplog, f"{LASTS}10 minutes") == ["WARNING"]
        (warning,) = [r.getMessage() for r in caplog.records if LASTS in r.getMessage()]
        assert ("now cannot be read" in warning) == (screen != DIALOG)

        herdr.sweeps(10)
        herdr.reports(TerminalStatus.IDLE)
        herdr.sweeps(10)
        assert _levels(caplog, LASTS) == ["WARNING"]
        assert herdr.typed == []
        assert _statuses() == [MessageStatus.PENDING]

    def test_no_warning_for_a_hold_that_keeps_no_message_back(
        self, client, herdr, caplog, monkeypatch
    ):
        """A refused direct input is not retried, so nothing waits for its hold to end."""
        monkeypatch.setattr(ts, "INBOX_HOLD_WARNING_MINUTES", 0.5)
        _refused_input(client, "send_message")
        herdr.now += 60
        ts.end_pane_hold_if_clear(WORKER)
        assert _levels(caplog, LASTS) == []

    def test_the_minutes_can_be_changed(self, client, herdr, caplog, monkeypatch):
        monkeypatch.setattr(ts, "INBOX_HOLD_WARNING_MINUTES", 2.5, raising=False)
        _send(client, "first")
        herdr.sweeps(2)
        assert _levels(caplog, LASTS) == []
        herdr.sweeps(0.5)
        assert _levels(caplog, f"{LASTS}2.5 minutes") == ["WARNING"]

    def test_under_a_minute_is_given_in_seconds(self, client, herdr, caplog, monkeypatch):
        monkeypatch.setattr(ts, "INBOX_HOLD_WARNING_MINUTES", 0.02)
        _send(client, "first")
        herdr.sweeps(0.5)
        assert _levels(caplog, f"{LASTS}30 seconds: ") == ["WARNING"]

    @pytest.mark.parametrize(
        "value, minutes",
        [(None, 10.0), ("3", 3.0), ("0", 10.0), ("-1", 10.0), ("nan", 10.0), ("soon", 10.0)],
    )
    def test_environment_variable(self, value, minutes):
        env = {k: v for k, v in os.environ.items() if k != "CAO_INBOX_HOLD_WARNING_MINUTES"}
        if value is not None:
            env["CAO_INBOX_HOLD_WARNING_MINUTES"] = value
        code = (
            "from cli_agent_orchestrator import constants;"
            "print(constants.INBOX_HOLD_WARNING_MINUTES)"
        )
        done = subprocess.run(
            [sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60
        )
        assert done.returncode == 0, done.stderr
        assert float(done.stdout) == minutes


def _works(herdr) -> None:
    """The dialog is answered and the agent works: a clear screen that herdr reports as working."""
    herdr.shows(READY)
    herdr.reports(TerminalStatus.PROCESSING)


def _asks(herdr) -> None:
    herdr.shows(DIALOG)
    herdr.reports(TerminalStatus.IDLE)


def _event_reader(backend: str, deliver):
    """A herdr event service with both terminals mapped, and a function that feeds it one event."""
    if backend == "herdr":
        service = HerdrInboxService(socket_path="/nonexistent", delivery_callback=deliver)
    else:
        service = HerdrAppInboxService(MagicMock(home_label="h"), deliver)
    for terminal_id in (WORKER, SENDER):
        service.register_terminal(terminal_id, f"pane-{terminal_id}")

    async def event(terminal_id: str, state: str) -> None:
        pane = f"pane-{terminal_id}"
        if backend == "herdr":
            data = {"pane_id": pane, "agent_status": state}
            await service._dispatch_event({"event": "pane.agent_status_changed", "data": data})
        else:
            data = {"status": {"state": state}}
            params = {"seq": 1, "type": "status", "terminal": pane, "data": data}
            await service.handle({"method": "event", "params": params})

    return service, event


class _HungRead:
    """A pane read that hangs until the test lets it end."""

    def __init__(self, herdr) -> None:
        self.started, self.end = threading.Event(), threading.Event()
        self.reads = 0
        self.timed_out = False
        herdr.backend.get_history.side_effect = self._read

    def _read(self, *_args, **_kwargs) -> str:
        self.reads += 1
        self.started.set()
        if not self.end.wait(10):
            self.timed_out = True
        return DIALOG

    async def __aenter__(self) -> "_HungRead":
        return self

    async def __aexit__(self, *_exc) -> None:
        self.end.set()  # inside the loop: asyncio.run waits for its threads


@pytest.mark.parametrize("backend", ["herdr", "herdr-app"])
class TestAHungReadInTheEventReader:
    """One reader serves every terminal, so it must not wait for one terminal's pane (#2126)."""

    def test_other_terminals_are_still_served(self, client, herdr, backend):
        _send(client, "first")
        hung = _HungRead(herdr)
        delivered = threading.Event()

        def deliver(terminal_id, *_source):
            if terminal_id == SENDER:
                delivered.set()
            return 0

        async def go() -> bool:
            service, event = _event_reader(backend, deliver)

            async def stream() -> None:
                await event(WORKER, "working")
                await event(SENDER, "idle")

            reader = asyncio.create_task(stream())
            assert await asyncio.to_thread(hung.started.wait, 10)
            served = await asyncio.to_thread(delivered.wait, 2)
            hung.end.set()
            await reader
            return served

        assert asyncio.run(go()), "the other terminal's idle event waited for the hung read"

    def test_one_read_at_a_time_and_one_more_for_later_events(self, client, herdr, backend):
        _send(client, "first")
        hung = _HungRead(herdr)

        async def go() -> None:
            service, event = _event_reader(backend, MagicMock(return_value=0))
            async with hung:
                await asyncio.wait_for(event(WORKER, "working"), 5)
                assert await asyncio.to_thread(hung.started.wait, 10)
                for _ in range(5):
                    await asyncio.wait_for(event(WORKER, "working"), 5)
                assert hung.reads == 1
            await service._hold_checks.drain()
            assert hung.reads == 2
            assert service._hold_checks._running == {}

        asyncio.run(go())

    @pytest.mark.parametrize("ending", ["terminal teardown", "service shutdown"])
    def test_the_check_is_cancelled(self, client, herdr, monkeypatch, backend, ending):
        _send(client, "first")
        hung = _HungRead(herdr)

        async def forever() -> None:
            await asyncio.Event().wait()

        async def go() -> None:
            service, event = _event_reader(backend, MagicMock(return_value=0))
            for step in ("_startup_db_cleanup", "_socket_loop", "_follow"):
                if hasattr(service, step):
                    wait = forever if step != "_startup_db_cleanup" else AsyncMock()
                    monkeypatch.setattr(service, step, wait)
            running = asyncio.create_task(service.start())
            await asyncio.sleep(0)
            async with hung:
                await asyncio.wait_for(event(WORKER, "working"), 5)
                assert await asyncio.to_thread(hung.started.wait, 10)
                (check,) = service._hold_checks._running.values()
                if ending == "terminal teardown":
                    # As in the API, which tears a terminal down on a worker thread.
                    await asyncio.to_thread(service.unregister_terminal, WORKER)
                else:
                    running.cancel()
                await asyncio.wait([check], timeout=5)
                assert check.cancelled()
                assert service._hold_checks._running == {}
            running.cancel()

        asyncio.run(go())


class TestADeferredDeliveryCheckInTheHerdrEventReader:
    """A delivery must not read a held pane on herdr's event loop, whatever the status."""

    @staticmethod
    def _start_hold() -> None:
        db.create_inbox_message(SENDER, WORKER, "first")
        assert inbox_service.deliver_pending(WORKER) == inbox_module.DELIVERY_DEFERRED
        assert WORKER in ts._pane_check_holding

    @staticmethod
    def _service() -> HerdrInboxService:
        service: HerdrInboxService

        def deliver(terminal_id: str, source: str) -> int:
            return inbox_service.deliver_pending(
                terminal_id,
                source=source,
                wait_for_lock=False,
                deferred_pane_hold_check=service.schedule_pane_hold_check,
            )

        service = HerdrInboxService(socket_path="/nonexistent", delivery_callback=deliver)
        for terminal_id in (WORKER, SENDER):
            service.register_terminal(terminal_id, f"pane-{terminal_id}")
        return service

    @staticmethod
    async def _idle(service: HerdrInboxService, terminal_id: str) -> None:
        data = {"pane_id": f"pane-{terminal_id}", "agent_status": "idle"}
        await service._dispatch_event({"event": "pane.agent_status_changed", "data": data})

    @pytest.mark.parametrize(
        "status, eager",
        [
            (TerminalStatus.PROCESSING, False),
            (TerminalStatus.PROCESSING, True),
            (TerminalStatus.IDLE, False),
            (TerminalStatus.COMPLETED, False),
            (None, False),  # herdr does not know the agent: the status itself is read off the pane
        ],
    )
    def test_blocking_read_runs_later_off_the_calling_thread(
        self, herdr, monkeypatch, status, eager
    ):
        self._start_hold()
        monkeypatch.setattr(inbox_module, "EAGER_INBOX_DELIVERY", eager)
        herdr.reports(status)
        started, release = threading.Event(), threading.Event()
        read_threads = []
        ended_reads = []

        def read(*_args, **_kwargs):
            read_threads.append(threading.get_ident())
            started.set()
            ended_reads.append(release.wait(10))
            return DIALOG

        herdr.backend.get_history.side_effect = read

        async def go() -> None:
            service = self._service()
            service._loop = asyncio.get_running_loop()
            calling_thread = threading.get_ident()
            try:
                result = service._deliver(WORKER, "herdr-event")
                assert result == inbox_module.DELIVERY_DEFERRED
                assert ended_reads == [], "the delivery waited for the pane read"
                assert await asyncio.to_thread(started.wait, 10)
                assert calling_thread not in read_threads
            finally:
                release.set()
                await service._hold_checks.drain()

        asyncio.run(go())
        assert herdr.typed == []

    @pytest.mark.parametrize("status", [TerminalStatus.IDLE, TerminalStatus.COMPLETED])
    def test_another_terminal_is_served_while_the_read_hangs(self, herdr, status):
        self._start_hold()
        db.create_inbox_message(WORKER, SENDER, "for the other one")
        herdr.reports(status)
        started, release = threading.Event(), threading.Event()
        ended_reads = []

        def read(_session, window, **_kwargs):
            if window != f"developer-{WORKER}":
                return READY
            started.set()
            ended_reads.append(release.wait(10))
            return DIALOG

        herdr.backend.get_history.side_effect = read

        async def go() -> None:
            service = self._service()
            service._loop = asyncio.get_running_loop()
            try:
                await self._idle(service, WORKER)
                assert await asyncio.to_thread(started.wait, 10)
                await self._idle(service, SENDER)
                assert ended_reads == [], "the other terminal's event waited for the hung read"
                (typed,) = herdr.typed
                assert "for the other one" in typed
            finally:
                release.set()
                service._cancel_settle_retries()
                await service._hold_checks.drain()

        asyncio.run(go())
        assert _statuses() == [MessageStatus.PENDING]

    @pytest.mark.parametrize("status", [TerminalStatus.IDLE, TerminalStatus.COMPLETED])
    @pytest.mark.parametrize("caller", ["event loop", "worker thread"])
    def test_a_clear_read_releases_the_hold_and_delivers_once(self, herdr, caplog, status, caller):
        self._start_hold()
        herdr.reports(status)
        read_threads = []

        def read(*_args, **_kwargs):
            read_threads.append(threading.get_ident())
            return READY

        herdr.backend.get_history.side_effect = read

        async def go() -> None:
            service = self._service()
            service._loop = asyncio.get_running_loop()
            if caller == "event loop":
                result = service._deliver(WORKER, "herdr-event")
            else:
                result = await asyncio.to_thread(service._deliver, WORKER, "herdr-settle")
            assert result == inbox_module.DELIVERY_DEFERRED
            assert herdr.typed == []
            await service._hold_checks.drain()
            assert _statuses() == [MessageStatus.DELIVERED]
            # The delivery reads the pane again before it types: off the loop too.
            assert len(read_threads) > 1 and threading.get_ident() not in read_threads
            # Nothing is left for a later event to send.
            assert service._deliver(WORKER, "herdr-event") == 0
            await service._hold_checks.drain()

        asyncio.run(go())
        (typed,) = herdr.typed
        assert "first" in typed
        assert WORKER not in ts._pane_check_holding
        assert _levels(caplog, RELEASED) == ["INFO"]
        assert _levels(caplog, "(trigger: herdr-hold-released)") == ["INFO"]

    @pytest.mark.parametrize("screen", [DIALOG, "", RuntimeError("socket closed")])
    def test_a_read_that_is_not_clear_keeps_the_hold(self, herdr, caplog, screen):
        self._start_hold()
        hold = ts._pane_check_holding[WORKER]
        if screen != DIALOG:
            _unreadable(herdr, screen)
        herdr.backend.get_history.reset_mock()

        async def go() -> None:
            service = self._service()
            service._loop = asyncio.get_running_loop()
            assert service._deliver(WORKER, "herdr-event") == inbox_module.DELIVERY_DEFERRED
            await service._hold_checks.drain()

        asyncio.run(go())
        assert herdr.backend.get_history.call_count == 1
        assert herdr.typed == []
        assert _statuses() == [MessageStatus.PENDING]
        assert ts._pane_check_holding[WORKER] is hold
        assert _levels(caplog, RELEASED) == []

    def test_a_burst_during_a_hung_read_gives_one_more_read(self, herdr):
        self._start_hold()
        hung = _HungRead(herdr)

        async def go() -> None:
            service = self._service()
            service._loop = asyncio.get_running_loop()
            async with hung:
                await self._idle(service, WORKER)
                assert not hung.timed_out, "the event waited for the hung read"
                assert await asyncio.to_thread(hung.started.wait, 10)
                for _ in range(5):
                    await self._idle(service, WORKER)
                    await asyncio.to_thread(service._deliver, WORKER, "herdr-settle")
                assert hung.reads == 1
            service._cancel_settle_retries()
            await service._hold_checks.drain()
            assert hung.reads == 2
            assert service._hold_checks._running == {}

        asyncio.run(go())
        assert herdr.typed == []

    @pytest.mark.parametrize("cancelled_in_time", [True, False])
    def test_a_terminal_deleted_during_the_read_gets_nothing(
        self, herdr, monkeypatch, cancelled_in_time
    ):
        self._start_hold()
        started, release = threading.Event(), threading.Event()

        def read(*_args, **_kwargs):
            started.set()
            assert release.wait(10)
            return READY

        herdr.backend.get_history.side_effect = read

        async def go() -> None:
            service = self._service()
            service._loop = asyncio.get_running_loop()
            monkeypatch.setattr(ts, "get_herdr_inbox_service", lambda: service)
            if not cancelled_in_time:  # the read ends before the loop gets to the cancellation
                monkeypatch.setattr(service._hold_checks, "forget", lambda _terminal_id: None)
            try:
                assert service._deliver(WORKER, "herdr-event") == inbox_module.DELIVERY_DEFERRED
                assert await asyncio.to_thread(started.wait, 10)
                (check,) = service._hold_checks._running.values()
                metadata = db.get_terminal_metadata(WORKER)
                assert await asyncio.to_thread(ts.dismantle_terminal_runtime, WORKER, metadata)
            finally:
                release.set()
            await asyncio.wait([check], timeout=5)
            assert check.cancelled() == cancelled_in_time

        asyncio.run(go())
        assert herdr.typed == []
        assert WORKER not in ts._pane_check_holding
        assert _statuses() == [MessageStatus.PENDING]

    def test_a_hold_replaced_during_the_read_stays_on(self, herdr, caplog):
        self._start_hold()
        newer = ts._PaneHold(started_at=herdr.now, refreshed_at=herdr.now)

        def read(*_args, **_kwargs):
            ts._pane_check_holding[WORKER] = newer
            return READY

        herdr.backend.get_history.side_effect = read

        async def go() -> None:
            service = self._service()
            service._loop = asyncio.get_running_loop()
            assert service._deliver(WORKER, "herdr-event") == inbox_module.DELIVERY_DEFERRED
            await service._hold_checks.drain()

        asyncio.run(go())
        assert herdr.typed == []
        assert ts._pane_check_holding == {WORKER: newer}
        assert _statuses() == [MessageStatus.PENDING]
        assert _levels(caplog, RELEASED) == []

    def test_other_backends_read_inline_and_deliver_in_the_same_call(self, herdr):
        """tmux, herdr-app and the sweep pass no deferred check: they are off the loop already."""
        self._start_hold()
        read_threads = []

        def read(*_args, **_kwargs):
            read_threads.append(threading.get_ident())
            return READY

        herdr.backend.get_history.side_effect = read
        assert inbox_service.deliver_pending(WORKER) == 1
        assert set(read_threads) == {threading.get_ident()}
        assert len(herdr.typed) == 1

    @pytest.mark.parametrize("caller", ["event loop", "worker thread"])
    def test_scheduled_clear_read_ends_the_hold(self, herdr, caplog, caller):
        self._start_hold()
        herdr.reports(TerminalStatus.PROCESSING)
        herdr.shows(READY)

        async def go() -> None:
            service = self._service()
            service._loop = asyncio.get_running_loop()
            if caller == "event loop":
                result = service._deliver(WORKER, "herdr-event")
            else:  # as the settle retries do
                result = await asyncio.to_thread(service._deliver, WORKER, "herdr-settle")
            assert result == inbox_module.DELIVERY_DEFERRED
            await service._hold_checks.drain()

        asyncio.run(go())
        assert WORKER not in ts._pane_check_holding
        assert _levels(caplog, RELEASED) == ["INFO"]

    @pytest.mark.parametrize("status", [TerminalStatus.PROCESSING, TerminalStatus.IDLE])
    def test_a_loop_that_closes_after_the_check_leaves_the_delivery_deferred(
        self, herdr, monkeypatch, caplog, status
    ):
        self._start_hold()
        herdr.reports(status)
        herdr.backend.get_history.reset_mock()
        service = self._service()
        loop = asyncio.new_event_loop()
        loop.close()
        # The service sees the loop as open, and it is closed by the time of the call.
        monkeypatch.setattr(loop, "is_closed", lambda: False)
        service._loop = loop

        assert service._deliver(WORKER, "herdr-settle") == inbox_module.DELIVERY_DEFERRED
        assert _levels(caplog, "Delivery failed for terminal") == []
        herdr.backend.get_history.assert_not_called()
        assert WORKER in ts._pane_check_holding


def _swept(status: TerminalStatus):
    def check(client, herdr) -> None:
        herdr.reports(status)
        herdr.sweeps(0.5)

    return check


def _working_event(backend: str):
    def check(client, herdr) -> None:
        async def read_one_event() -> None:
            service, event = _event_reader(backend, MagicMock(return_value=0))
            await event(WORKER, "working")
            await service._hold_checks.drain()

        herdr.reports(TerminalStatus.PROCESSING)
        asyncio.run(read_one_event())

    return check


def _refused_by_status(kind: str):
    """Other input that is refused because herdr does report the newer dialog."""

    def check(client, herdr) -> None:
        herdr.reports(TerminalStatus.WAITING_USER_ANSWER)
        if kind == "bare Enter":
            _press_enter_again()
            return
        params = {"sender_id": SENDER, "message": "other", "orchestration_type": kind}
        reply = client.post(f"/terminals/{WORKER}/input", params=params)
        assert reply.status_code == 409, reply.text
        assert "Use answer_user_prompt" in reply.json()["detail"]

    return check


def _inbox_attempt_that_sees_only_the_status(client, herdr) -> None:
    """The inbox's readiness check reads the status; the pane read after it finds nothing."""
    herdr.reports(TerminalStatus.WAITING_USER_ANSWER)
    herdr.shows("")
    herdr.sweeps(0.5)
    herdr.shows(DIALOG)


def _status_shown_by_the_api(client, herdr) -> None:
    herdr.reports(TerminalStatus.WAITING_USER_ANSWER)
    assert client.get(f"/terminals/{WORKER}").json()["status"] == "waiting_user_answer"


def _status_observation(client, herdr) -> None:
    herdr.reports(TerminalStatus.WAITING_USER_ANSWER)
    observed = ts.status_monitor.status_observation(WORKER)
    assert observed.status == TerminalStatus.WAITING_USER_ANSWER


def _direct_status_probe(client, herdr) -> None:
    herdr.reports(TerminalStatus.WAITING_USER_ANSWER)
    assert ts._worker_is_started_direct(WORKER, ts.provider_manager.get_provider(WORKER))


def _composer_read(client, herdr) -> None:
    assert READ_COMPOSER(WORKER) is None


def _blocked_event(backend: str):
    def check(client, herdr) -> None:
        async def read_one_event() -> None:
            _, event = _event_reader(backend, MagicMock(return_value=0))
            await event(WORKER, "blocked")

        asyncio.run(read_one_event())

    return check


def _blocked_when_herdr_connects(client, herdr) -> None:
    service, _ = _event_reader("herdr", MagicMock(return_value=0))
    pane = {"pane_id": f"pane-{WORKER}", "agent_status": "blocked"}
    service._fetch_snapshot = lambda: {"panes": [pane]}
    asyncio.run(service._deliver_settled_panes())


def _kiro_permission_prompt(client, herdr) -> None:
    service = HerdrInboxService(socket_path="/nonexistent", delivery_callback=MagicMock())
    service.register_terminal(WORKER, "pane", is_kiro=True)
    service._working_since[WORKER] = 0
    screen = subprocess.CompletedProcess([], 0, stdout="Yes  No  Always allow", stderr="")
    with patch("subprocess.run", return_value=screen):
        asyncio.run(service.check_kiro_supplements())
    service._delivery_callback.assert_called_once()


# The tests below replace it to put a draft in the input box.
READ_COMPOSER = ts._capture_current_composer_region

# Every way CAO can learn of a dialog without the ready-status pane check. The readers that
# only call ``StatusMonitor.get_status`` are one way, whoever calls it.
OTHER_CHECKS = {
    "sweep, WAITING_USER_ANSWER, no pane text": _inbox_attempt_that_sees_only_the_status,
    "GET /terminals/{id}": _status_shown_by_the_api,
    "status observation": _status_observation,
    "direct status probe": _direct_status_probe,
    "composer read": _composer_read,
    "blocked event, herdr": _blocked_event("herdr"),
    "blocked event, herdr-app": _blocked_event("herdr-app"),
    "blocked when herdr connects": _blocked_when_herdr_connects,
    "kiro permission prompt": _kiro_permission_prompt,
    "sweep, PROCESSING": _swept(TerminalStatus.PROCESSING),
    "sweep, WAITING_USER_ANSWER": _swept(TerminalStatus.WAITING_USER_ANSWER),
    "working event, herdr": _working_event("herdr"),
    "working event, herdr-app": _working_event("herdr-app"),
    "assign refused by status": _refused_by_status("assign"),
    "bare Enter refused by status": _refused_by_status("bare Enter"),
}
INPUTS = ["assign", "handoff", "send_message", "inbox delivery", "bare Enter"]


def _press_enter_again() -> None:
    """The recovery of a typed message whose Enter was lost."""
    ts.redeliver_dropped_message_with_boundary(
        WORKER,
        "in the box",
        1,
        ts.provider_manager.get_provider(WORKER),
        full_resend_requires_composer_evidence=True,
        orchestration_type=OrchestrationType.SEND_MESSAGE,
    )


@pytest.mark.parametrize(
    "other, kind",
    [
        (other, kind)
        for other in OTHER_CHECKS
        for kind in INPUTS
        # A sweep waits for the delivery lock, so it cannot run during an inbox delivery.
        if not (other.startswith("sweep") and kind == "inbox delivery")
    ],
)
def test_no_input_when_any_other_check_found_a_newer_dialog_during_its_read(
    client, herdr, caplog, monkeypatch, other, kind
):
    """The input's own read returns an older, clear screen after the other check is done."""
    enters: list = []
    monkeypatch.setattr(ts, "_capture_current_composer_region", lambda *_a, **_k: "in the box")
    monkeypatch.setattr(ts, "send_special_key", lambda _tid, key: enters.append(key))
    _send(client, "first")
    other_check_done = []

    def slow_read(*_args, **_kwargs):
        herdr.backend.get_history.side_effect = None
        herdr.shows(DIALOG)
        OTHER_CHECKS[other](client, herdr)
        other_check_done.append(True)
        return READY

    herdr.backend.get_history.side_effect = slow_read
    if kind == "inbox delivery":
        herdr.sweeps(0.5)
    elif kind == "bare Enter":
        _press_enter_again()
    else:
        _refused_input(client, kind)
    assert other_check_done == [True]
    assert herdr.typed == []
    assert enters == []
    assert _statuses() == [MessageStatus.PENDING]
    assert _levels(caplog, RELEASED) == []

    # The next clear read that no other check overlaps ends the hold.
    herdr.shows(READY)
    herdr.reports(TerminalStatus.IDLE)
    herdr.sweeps(0.5)
    assert _levels(caplog, RELEASED) == ["INFO"]
    assert len(herdr.typed) == 1 and "first" in herdr.typed[0]


# Every function in the source that reads a status or a screen for a dialog itself, instead of
# asking ``StatusMonitor.get_status``. A new one must call ``note_dialog_sighting`` (and join
# OTHER_CHECKS), or have a reason here why no hold can be on.
DIALOG_READERS = {
    ("services/terminal_service.py", "_screen_shows_dialog"): "counts",
    ("services/terminal_service.py", "_worker_is_started_direct"): "counts",
    ("services/status_monitor.py", "get_status"): "counts",
    ("services/status_monitor.py", "_detect_status"): "tmux output pipeline",
    ("services/status_monitor.py", "_detect_screen"): "tmux output pipeline",
    ("services/status_monitor.py", "_fresh_capture_pane_status"): "tmux only",
    ("services/status_monitor.py", "seed_from_viewport"): "tmux only",
    ("providers/base.py", "_resolve_native_status"): "part of provider.get_status",
}
DIALOG_READS = {
    "shows_user_answer_dialog",
    "get_native_status",
    "get_status_from_screen",
    "probe_stale_processing_capture",
}


def test_no_reader_of_dialogs_is_unknown():
    root = Path(ts.__file__).parent.parent
    found = set()
    for path in root.rglob("*.py"):
        for function in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for call in ast.walk(function):
                if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)):
                    continue
                owner = getattr(call.func.value, "id", None)
                # Inside a provider, self.<read> is a part of that provider's own answer.
                if (call.func.attr in DIALOG_READS and owner != "self") or (
                    call.func.attr == "get_status" and owner not in ("self", "status_monitor")
                ):
                    found.add((path.relative_to(root).as_posix(), function.name))
    assert found == set(DIALOG_READERS)


class TestTwoDialogsWithWorkBetweenThem:
    """The message stays queued throughout, so no delivery reads the clear screen (#2126)."""

    @pytest.mark.parametrize("first, work", [(12, 1), (9, 1), (12, 3)])
    def test_the_second_is_a_hold_of_its_own(self, client, herdr, caplog, first, work):
        _send(client, "first")
        herdr.sweeps(first)
        _works(herdr)
        herdr.sweeps(work)
        assert _levels(caplog, RELEASED) == ["INFO"]
        assert herdr.typed == []

        _asks(herdr)
        caplog.clear()
        herdr.sweeps(0.5)
        _assert_logged_as_a_new_hold(caplog)
        herdr.sweeps(9.5)
        assert _levels(caplog, LASTS) == []
        herdr.sweeps(50)
        assert _levels(caplog, LASTS) == ["WARNING"]
        assert _levels(caplog, f"{LASTS}10 minutes") == ["WARNING"]

    @pytest.mark.parametrize("backend", ["herdr", "herdr-app"])
    def test_work_between_two_sweeps_is_seen_in_the_herdr_event(
        self, client, herdr, caplog, backend
    ):
        _send(client, "first")
        herdr.sweeps(12)
        _works(herdr)
        deliver = MagicMock(return_value=0)

        async def read_one_event() -> None:
            service, event = _event_reader(backend, deliver)
            await event(WORKER, "working")
            await service._hold_checks.drain()

        asyncio.run(read_one_event())
        # herdr-app delivers from its own events only.
        assert deliver.call_count == (1 if backend == "herdr" else 0)
        assert _levels(caplog, RELEASED) == ["INFO"]
        _asks(herdr)
        caplog.clear()
        herdr.sweeps(0.5)
        _assert_logged_as_a_new_hold(caplog)

    def test_a_busy_status_with_the_dialog_still_open_does_not_split_a_hold(
        self, client, herdr, caplog
    ):
        """herdr's ``done`` reads as PROCESSING during the flush wait."""
        _send(client, "first")
        for _ in range(12):
            herdr.reports(TerminalStatus.PROCESSING)
            herdr.sweeps(0.5)
            herdr.reports(TerminalStatus.IDLE)
            herdr.sweeps(0.5)
        assert _levels(caplog, RELEASED) == []
        assert _levels(caplog, HELD).count("INFO") == 1
        assert _levels(caplog, LASTS) == ["WARNING"]

    @pytest.mark.parametrize("reader", ["working event", "handoff"])
    def test_a_slow_read_does_not_end_the_hold_of_the_next_dialog(
        self, client, herdr, caplog, reader
    ):
        """Neither reader takes the delivery lock, so a whole turn fits in its read."""
        _send(client, "first")

        def slow_read(*_args, **_kwargs):
            herdr.backend.get_history.side_effect = None
            _works(herdr)
            herdr.sweeps(0.5)
            _asks(herdr)
            herdr.sweeps(0.5)
            assert _levels(caplog, RELEASED) == ["INFO"]
            assert _levels(caplog, HELD) == ["INFO", "INFO"]
            return READY

        herdr.backend.get_history.side_effect = slow_read
        if reader == "handoff":
            reply = client.post(
                f"/terminals/{WORKER}/input",
                params={"message": "x", "orchestration_type": "handoff"},
            )
            # The clear screen it read is older than the dialog the sweep found.
            assert reply.status_code == 409, reply.text
            assert herdr.typed == []
        else:
            ts.end_pane_hold_if_clear(WORKER)
        assert herdr.backend.get_history.side_effect is None
        assert _levels(caplog, RELEASED) == ["INFO"]
        assert WORKER in ts._pane_check_holding

    @pytest.mark.parametrize("seen_by", ["inbox", "assign"])
    def test_a_slow_read_does_not_end_a_hold_that_a_newer_dialog_joined(
        self, client, herdr, caplog, seen_by
    ):
        """No check saw the clear screen in between, so it is still the same hold."""
        _send(client, "first")

        def slow_read(*_args, **_kwargs):
            herdr.backend.get_history.side_effect = None
            _asks(herdr)
            if seen_by == "inbox":
                herdr.sweeps(0.5)
            else:
                _refused_input(client, "assign")
            return READY

        herdr.backend.get_history.side_effect = slow_read
        ts.end_pane_hold_if_clear(WORKER)
        assert _levels(caplog, RELEASED) == []

        # So a failed read is still not typed into the newer dialog.
        _unreadable(herdr, "")
        herdr.sweeps(0.5)
        assert herdr.typed == []

        herdr.backend.get_history.side_effect = None
        herdr.shows(READY)
        herdr.sweeps(0.5)
        assert _levels(caplog, RELEASED) == ["INFO"]
        assert len(herdr.typed) == 1

    @pytest.mark.parametrize("kind", ["assign", "handoff", "send_message"])
    @pytest.mark.parametrize("held_before", [True, False])
    def test_input_is_refused_when_a_newer_dialog_was_seen_during_its_read(
        self, client, herdr, caplog, kind, held_before
    ):
        """The input's own read returns an older, clear screen; a sweep reads the dialog."""
        if held_before:
            _send(client, "first")
        else:
            herdr.reports(TerminalStatus.PROCESSING)  # queued, with no hold yet
            _send(client, "first")
            herdr.reports(TerminalStatus.IDLE)
            assert WORKER not in ts._pane_check_holding
        read_started, sweep_done = threading.Event(), threading.Event()
        replies = []

        def slow_read(*_args, **_kwargs):
            herdr.backend.get_history.side_effect = None
            read_started.set()
            assert sweep_done.wait(30)
            return READY

        def post() -> None:
            replies.append(
                client.post(
                    f"/terminals/{WORKER}/input",
                    params={
                        "sender_id": SENDER,
                        "message": "DIRECT-MUST-NOT-TYPE",
                        "orchestration_type": kind,
                    },
                )
            )

        herdr.backend.get_history.side_effect = slow_read
        direct = threading.Thread(target=post)
        direct.start()
        try:
            assert read_started.wait(10)
            herdr.sweeps(0.5)
        finally:
            sweep_done.set()
            direct.join(30)
        (reply,) = replies
        assert reply.status_code == 409, reply.text
        assert "a dialog is open on screen" in reply.json()["detail"]
        assert herdr.typed == []
        assert _statuses() == [MessageStatus.PENDING]
        assert _levels(caplog, RELEASED) == []

        # The refusal is no sighting of its own: the next clear read ends the hold.
        herdr.shows(READY)
        herdr.sweeps(0.5)
        assert _levels(caplog, RELEASED) == ["INFO"]
        assert len(herdr.typed) == 1 and "first" in herdr.typed[0]

    def test_input_is_refused_when_the_newer_dialog_joined_an_expired_hold(self, client, herdr):
        _refused_input(client, "send_message")
        herdr.now += 121

        def slow_read(*_args, **_kwargs):
            herdr.backend.get_history.side_effect = None
            _refused_input(client, "assign")
            return READY

        herdr.backend.get_history.side_effect = slow_read
        _refused_input(client, "handoff")
        assert herdr.typed == []

    def test_an_unreadable_pane_does_not_end_a_hold(self, client, herdr, caplog):
        _send(client, "first")
        _works(herdr)
        for unreadable in ("", RuntimeError("socket closed")):
            herdr.backend.get_history.side_effect = [unreadable]
            herdr.sweeps(0.5)
        herdr.backend.get_history.side_effect = None
        _asks(herdr)
        herdr.sweeps(0.5)
        assert _levels(caplog, HELD) == ["INFO", "DEBUG"]


def _unreadable(herdr, failure, takes: float = 0) -> None:
    """Fail the pane check's read (the visible screen) until ``side_effect`` is reset."""

    def read(*_args, **kwargs):
        if not kwargs.get("visible_only"):
            return DIALOG
        herdr.now += takes
        if isinstance(failure, Exception):
            raise failure
        return failure

    herdr.backend.get_history.side_effect = read


@pytest.mark.parametrize("failure", ["", RuntimeError("herdr command timed out")])
class TestAPaneThatCannotBeRead:
    """While a hold is on, the last good read showed a dialog, so nothing is typed blind."""

    def test_nothing_is_typed_while_a_hold_is_on(self, client, herdr, caplog, failure):
        _send(client, "first")
        herdr.sweeps(5)
        _unreadable(herdr, failure)
        herdr.sweeps(0.5)
        assert herdr.typed == []
        assert _statuses() == [MessageStatus.PENDING]

        # The same hold goes on, and ends when a read shows that the dialog is gone.
        herdr.backend.get_history.side_effect = None
        herdr.sweeps(5)
        assert _levels(caplog, HELD).count("INFO") == 1
        assert _levels(caplog, LASTS) == ["WARNING"]
        herdr.shows(READY)
        herdr.sweeps(0.5)
        assert _levels(caplog, RELEASED) == ["INFO"]
        assert len(herdr.typed) == 1
        assert _statuses() == [MessageStatus.DELIVERED]

    @pytest.mark.parametrize("kind", ["assign", "handoff", "send_message"])
    def test_other_input_is_refused_too(self, client, herdr, failure, kind):
        _send(client, "first")
        _unreadable(herdr, failure)
        reply = client.post(
            f"/terminals/{WORKER}/input",
            params={"sender_id": SENDER, "message": "x", "orchestration_type": kind},
        )
        assert reply.status_code == 409, reply.text
        assert "cannot read the pane now" in reply.json()["detail"]
        assert herdr.typed == []

    def test_the_warning_says_that_the_pane_cannot_be_read(self, client, herdr, caplog, failure):
        _send(client, "first")
        _unreadable(herdr, failure)
        herdr.sweeps(60)
        assert herdr.typed == []
        (warning,) = [r.getMessage() for r in caplog.records if LASTS in r.getMessage()]
        assert "now cannot be read" in warning
        assert "the hold ends after a good read" in warning

    def test_a_read_that_hangs_past_the_stale_window_is_held(self, client, herdr, failure):
        """The hold was on when the read began. An assign is not a retry, so it can expire."""
        _send(client, "first")
        _unreadable(herdr, failure, takes=125)
        reply = client.post(
            f"/terminals/{WORKER}/input",
            params={"sender_id": SENDER, "message": "x", "orchestration_type": "assign"},
        )
        assert reply.status_code == 409, reply.text
        assert herdr.typed == []

    @pytest.mark.parametrize("before", ["no hold", "expired hold"])
    def test_with_no_hold_on_it_is_typed_on_herdrs_status(self, client, herdr, failure, before):
        if before == "expired hold":
            _refused_input(client, "send_message")
            herdr.now += 121
        _unreadable(herdr, failure)
        assert _send(client, "first")["delivery"] == "delivered"
        assert len(herdr.typed) == 1


class TestARefusalNobodyRetries:
    @pytest.mark.parametrize("kind", ["assign", "handoff"])
    def test_the_next_hold_is_logged_in_full(self, client, herdr, caplog, kind):
        _refused_input(client, kind)
        assert _levels(caplog, HELD) == ["INFO"]
        caplog.clear()
        herdr.now += 5
        _send(client, "first")
        _assert_logged_as_a_new_hold(caplog)

    def test_each_one_is_logged(self, client, herdr, caplog):
        """Each is a send that is lost, so none is a repeat of the one before."""
        _refused_input(client, "handoff")
        _refused_input(client, "handoff")
        assert _levels(caplog, HELD) == ["INFO", "INFO"]
        assert _levels(caplog, f"Failed to send input to terminal {WORKER}") == ["ERROR", "ERROR"]

    def test_it_does_not_touch_a_hold_of_the_inbox(self, client, herdr, caplog):
        _send(client, "first")
        herdr.sweeps(6)
        _refused_input(client, "handoff")
        herdr.sweeps(3.5)
        assert _levels(caplog, HELD).count("INFO") == 1
        assert _levels(caplog, LASTS) == []
        herdr.sweeps(0.5)
        assert _levels(caplog, f"{LASTS}10 minutes") == ["WARNING"]

    def test_the_resend_of_a_typed_message_starts_no_hold(self, client, herdr, caplog):
        """That message is already DELIVERED, so the inbox does not try it again."""
        with pytest.raises(TerminalInputBlockedError):
            ts.dispatch_input(
                WORKER, "x", orchestration_type=OrchestrationType.SEND_MESSAGE, redelivery=True
            )
        caplog.clear()
        _send(client, "first")
        _assert_logged_as_a_new_hold(caplog)


def test_a_hold_whose_message_was_read_instead_is_over(client, herdr, caplog):
    """Nothing is left to retry, so no check ever sees the screen without the dialog."""
    message_id = _send(client, "first")["message_id"]
    herdr.sweeps(1)
    herdr.reports(TerminalStatus.PROCESSING)
    reply = client.post(f"/terminals/{WORKER}/inbox/messages/read", json={"ids": [message_id]})
    assert reply.json()["marked"] == [message_id]

    herdr.sweeps(60)
    herdr.reports(TerminalStatus.IDLE)
    caplog.clear()
    _send(client, "second")
    _assert_logged_as_a_new_hold(caplog)
    assert _levels(caplog, LASTS) == []


def test_a_later_message_with_the_same_id_does_not_revive_a_hold(
    client, herdr, caplog, monkeypatch
):
    """SQLite starts again at id 1 once retention cleanup has emptied the inbox table."""
    monkeypatch.setattr(cleanup_service, "SessionLocal", db.SessionLocal)
    old_id = _send(client, "first")["message_id"]
    herdr.sweeps(12)
    assert _levels(caplog, LASTS) == ["WARNING"]
    herdr.reports(TerminalStatus.PROCESSING)
    client.post(f"/terminals/{WORKER}/inbox/messages/read", json={"ids": [old_id]})
    days = cleanup_service.RETENTION_DAYS + 1
    herdr.now += days * 86400
    with db.SessionLocal() as session:
        long_ago = datetime.now(timezone.utc) - timedelta(days=days)
        session.query(db.InboxModel).update({db.InboxModel.created_at: long_ago})
        session.commit()
    cleanup_service.cleanup_old_data()

    herdr.reports(TerminalStatus.IDLE)
    caplog.clear()
    assert _send(client, "second")["message_id"] == old_id
    _assert_logged_as_a_new_hold(caplog)
    herdr.sweeps(9.5)
    assert _levels(caplog, LASTS) == []
    herdr.sweeps(0.5)
    assert _levels(caplog, LASTS) == ["WARNING"]


@pytest.mark.parametrize("gap, levels", [(120, ["DEBUG"]), (121, ["INFO"])])
def test_a_hold_nobody_waits_on_expires_after_two_minutes(client, herdr, caplog, gap, levels):
    """A direct input of type send_message is not sent again, so nothing refreshes its hold."""
    _refused_input(client, "send_message")
    herdr.now += gap
    caplog.clear()
    _send(client, "first")
    assert _levels(caplog, HELD) == levels


def test_a_refused_assign_does_not_keep_a_hold_from_expiring(client, herdr, caplog):
    _refused_input(client, "send_message")
    herdr.now += 119
    _refused_input(client, "assign")
    herdr.now += 2
    caplog.clear()
    _send(client, "first")
    _assert_logged_as_a_new_hold(caplog)


def test_an_expired_hold_gets_no_released_line(client, herdr, caplog):
    _refused_input(client, "send_message")
    herdr.now += 121
    herdr.shows(READY)
    assert _send(client, "first")["delivery"] == "delivered"
    assert _levels(caplog, RELEASED) == []
