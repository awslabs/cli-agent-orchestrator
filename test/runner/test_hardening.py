"""Durable placement, terminal guards, reachability and channel config (#745).

Real hub, real runner, real WebSocket, as in ``test_remote_backend.py``; the
registry is a real SQLite file and the status detector a real StatusMonitor.
"""

import os
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from test.runner.test_remote_backend import TOKEN, FakeLocalBackend, RunnerThread, _try, wait_for

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from cli_agent_orchestrator.backends.base import TerminalBackendError
from cli_agent_orchestrator.backends.remote_backend import RemoteBackend
from cli_agent_orchestrator.backends.tmux_backend import TmuxBackend
from cli_agent_orchestrator.clients import database as db_mod
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.runner import agent as agent_mod
from cli_agent_orchestrator.runner import hub as hub_mod
from cli_agent_orchestrator.runner import token as token_mod
from cli_agent_orchestrator.runner.agent import RUNNER_ID_OPTION, Runner
from cli_agent_orchestrator.runner.hub import RunnerHub
from cli_agent_orchestrator.services import status_monitor as status_mod
from cli_agent_orchestrator.utils.sqlite_connection import closing_transaction

# --- Fixtures ---------------------------------------------------------------


@pytest.fixture
def registry(tmp_path, monkeypatch):
    """A real terminals table in a private SQLite file."""
    engine = create_engine(
        f"sqlite:///{tmp_path / 'registry.db'}", connect_args={"check_same_thread": False}
    )
    db_mod.Base.metadata.create_all(bind=engine)
    monkeypatch.setattr(
        db_mod, "SessionLocal", sessionmaker(autocommit=False, autoflush=False, bind=engine)
    )
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def monitor(monkeypatch):
    """A fresh StatusMonitor standing in for the process-global one."""
    fresh = status_mod.StatusMonitor()
    monkeypatch.setattr(status_mod, "status_monitor", fresh)
    return fresh


@pytest.fixture
def make_hub():
    hubs = []

    def _make(**kwargs) -> RunnerHub:
        kwargs.setdefault("call_timeout", 5)
        kwargs.setdefault("placement_timeout", 1)
        h = RunnerHub(token=TOKEN, host="127.0.0.1", port=0, **kwargs)
        hubs.append(h)
        return h

    yield _make
    for h in hubs:
        h.stop()


@pytest.fixture
def runners():
    started = []

    def _start(hub: RunnerHub, runner_id: str, tmp_dir: Path, **kwargs) -> RunnerThread:
        r = RunnerThread(f"ws://127.0.0.1:{hub.port}", runner_id, str(tmp_dir), **kwargs)
        started.append(r)
        return r

    yield _start
    for r in started:
        r.stop()


def _row(terminal_id, session="s1", window="w", runner_id=None):
    return db_mod.create_terminal(
        terminal_id, session, window, "mock_cli", **({"runner_id": runner_id} if runner_id else {})
    )


@contextmanager
def _cleanup_held(h: RunnerHub):
    """Inside the block, no reap of the hub reaches a runner.

    A reap runs on its own thread and a quick runner answers at once, so a test
    that looks at the state before the reap must hold it. Leaving the block lets
    the held reaps go on and waits for them, also when the test failed.
    """
    release = threading.Event()
    real_call = h.call

    def held(runner_id, op, args):
        if op == "cleanup_terminal_exact":
            assert release.wait(60)
        return real_call(runner_id, op, args)

    h.call = held
    try:
        yield
    finally:
        release.set()
        wait_for(lambda: not h._reaping, timeout=10)


# --- A1: durable placement --------------------------------------------------


class TestRunnerIdColumn:
    def _legacy_db(self, path):
        table = db_mod.Base.metadata.tables["terminals"]
        from sqlalchemy.dialects import sqlite
        from sqlalchemy.schema import CreateTable

        ddl = str(CreateTable(table).compile(dialect=sqlite.dialect()))
        legacy = ddl.replace("\trunner_id VARCHAR, \n", "")
        assert legacy != ddl and "runner_id" not in legacy
        engine = create_engine(f"sqlite:///{path}")
        try:
            db_mod.Base.metadata.create_all(
                engine, tables=[t for t in db_mod.Base.metadata.sorted_tables if t is not table]
            )
            with engine.begin() as conn:
                conn.exec_driver_sql(legacy)
        finally:
            engine.dispose()
        with closing_transaction(sqlite3.connect(str(path))) as conn:
            conn.execute(
                "INSERT INTO terminals (id, tmux_session, tmux_window, provider) "
                "VALUES ('aaaa1111', 'cao-s', 'w-0', 'mock_cli')"
            )

    def test_an_existing_database_gains_the_column_idempotently(self, tmp_path, monkeypatch):
        path = tmp_path / "legacy.db"
        self._legacy_db(path)
        engine = create_engine(f"sqlite:///{path}", connect_args={"check_same_thread": False})
        monkeypatch.setattr(db_mod, "engine", engine)
        monkeypatch.setattr(db_mod, "SessionLocal", sessionmaker(bind=engine))
        monkeypatch.setattr("cli_agent_orchestrator.constants.DATABASE_FILE", path, raising=False)
        try:
            db_mod.init_db()
            db_mod.init_db()  # a restart
            with closing_transaction(sqlite3.connect(str(path))) as conn:
                cols = [
                    r for r in conn.execute("PRAGMA table_info(terminals)") if r[1] == "runner_id"
                ]
            [(_, _, column_type, notnull, default, _)] = cols
            assert column_type == "TEXT" and notnull == 0 and default is None
            assert db_mod.get_terminal_runner("aaaa1111") is None  # a local row
            assert db_mod.list_runner_placements() == []
        finally:
            engine.dispose()

    def test_rows_round_trip_their_runner(self, registry):
        _row("aaaaaaaa", runner_id="a")
        _row("bbbbbbbb", window="w2")  # local terminal: no runner
        assert db_mod.get_terminal_runner("aaaaaaaa") == "a"
        assert db_mod.list_runner_placements() == [
            {"id": "aaaaaaaa", "tmux_session": "s1", "tmux_window": "w", "runner_id": "a"}
        ]
        assert db_mod.terminal_exists("bbbbbbbb") and not db_mod.terminal_exists("cccccccc")

    def test_terminal_service_records_the_backend_placement(self, monkeypatch):
        from cli_agent_orchestrator.services import terminal_service

        class Placed:
            def placement_of(self, terminal_id):
                return "runner-a" if terminal_id == "aaaaaaaa" else None

        monkeypatch.setattr(terminal_service, "get_backend", lambda: Placed())
        assert terminal_service._backend_placement("aaaaaaaa") == "runner-a"
        assert terminal_service._backend_placement("bbbbbbbb") is None

        class Local:  # tmux/herdr, a MagicMock: never a placement
            def placement_of(self, terminal_id):
                return object()

        monkeypatch.setattr(terminal_service, "get_backend", lambda: Local())
        assert terminal_service._backend_placement("aaaaaaaa") is None


def _accepted(*terminal_ids):
    """A report in which runner may claim every one of ``terminal_ids``."""
    return hub_mod._Report(accepted={(f"s-{t}", "w"): t for t in terminal_ids})


class TestPlacementReconciliation:
    """DB row vs. runner report. Rules (also in docs/remote-runners.md):

    1. At startup the rows are seeded as routes; seeded terminals read UNKNOWN
       until their runner reports.
    2. A report is accepted only from the runner a terminal's row (seeded as
       its route) or its pending placement names. Any other runner's report of
       it moves nothing (route, row, status) and its pane is reaped there; a
       row that names no runner (a terminal on this host) is never claimed.
    3. A row whose runner reports WITHOUT that terminal loses its route; its
       status stays UNKNOWN until teardown removes the row.
    4. A reported terminal with NO row is reaped after two consecutive reports,
       never within the placement grace, and never when the registry cannot be
       read.
    """

    def test_rows_seed_routes_before_any_runner_reconnects(self, registry, monitor, make_hub):
        _row("aaaaaaaa", runner_id="a")
        h = make_hub()
        RemoteBackend().attach_hub(h)
        assert h.route("s1", "w") == ("a", "aaaaaaaa")
        assert h.can_prove_unrouted_absence() is False  # "a" has not reported
        assert monitor.get_status("aaaaaaaa") is TerminalStatus.UNKNOWN

    def test_another_runner_reporting_a_terminal_moves_nothing_and_is_reaped(
        self, registry, monitor, make_hub, runners, tmp_path
    ):
        _row("aaaaaaaa", runner_id="a")
        h = make_hub()
        RemoteBackend().attach_hub(h)
        h.start()
        b = runners(h, "b", tmp_path / "b", hosting={("s1", "w"): "aaaaaaaa"})
        wait_for(lambda: "b" in h.connected_runners())
        wait_for(lambda: b.local.windows == {}, timeout=10)  # b's copy is reaped
        assert h.route("s1", "w") == ("a", "aaaaaaaa")
        assert db_mod.get_terminal_runner("aaaaaaaa") == "a"
        assert monitor.get_status("aaaaaaaa") is TerminalStatus.UNKNOWN  # "a" never reported

    def test_the_owner_reporting_its_terminal_makes_it_reachable(
        self, registry, monitor, make_hub, runners, tmp_path
    ):
        _row("aaaaaaaa", runner_id="a")
        h = make_hub()
        RemoteBackend().attach_hub(h)
        h.start()
        a = runners(h, "a", tmp_path / "a", hosting={("s1", "w"): "aaaaaaaa"})
        wait_for(lambda: "aaaaaaaa" not in monitor._unreachable)
        time.sleep(1.0)  # several inventories: the owner's pane is never reaped
        assert a.local.windows == {"s1": {"w": "aaaaaaaa"}}
        assert db_mod.get_terminal_runner("aaaaaaaa") == "a"

    def test_a_forged_report_leaves_the_owners_pane_and_reachability_alone(
        self, registry, monitor, make_hub, runners, tmp_path
    ):
        _row("aaaaaaaa", runner_id="a")
        h = make_hub()
        RemoteBackend().attach_hub(h)
        h.start()
        a = runners(h, "a", tmp_path / "a", hosting={("s1", "w"): "aaaaaaaa"})
        wait_for(lambda: "aaaaaaaa" not in monitor._unreachable)
        # Any holder of the shared token can claim to run a's terminal.
        b = runners(h, "b", tmp_path / "b", hosting={("s1", "w"): "aaaaaaaa"})
        wait_for(lambda: b.local.windows == {}, timeout=10)
        assert a.local.windows == {"s1": {"w": "aaaaaaaa"}}
        assert h.route("s1", "w") == ("a", "aaaaaaaa")
        assert db_mod.get_terminal_runner("aaaaaaaa") == "a"
        assert "aaaaaaaa" not in monitor._unreachable
        # b disconnecting says nothing about a's terminal.
        b.stop()
        wait_for(lambda: "b" not in h.connected_runners())
        assert "aaaaaaaa" not in monitor._unreachable

    def test_a_row_its_runner_no_longer_hosts_loses_its_route(
        self, registry, monitor, make_hub, runners, tmp_path
    ):
        _row("aaaaaaaa", runner_id="a")
        h = make_hub()
        RemoteBackend().attach_hub(h)
        h.start()
        runners(h, "a", tmp_path / "a")  # reports nothing
        wait_for(lambda: "a" in h.connected_runners())
        wait_for(lambda: h.route("s1", "w") is None)
        assert db_mod.terminal_exists("aaaaaaaa")  # teardown owns the row
        assert monitor.get_status("aaaaaaaa") is TerminalStatus.UNKNOWN

    def test_an_unowned_terminal_is_reaped_after_two_reports(
        self, registry, monitor, make_hub, runners, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(agent_mod, "_INVENTORY_INTERVAL", 0.2)
        h = make_hub()
        RemoteBackend().attach_hub(h)
        h.start()
        a = runners(h, "a", tmp_path / "a", hosting={("s1", "w"): "dddddddd"})  # no row
        wait_for(lambda: a.local.windows == {}, timeout=10)
        wait_for(lambda: not h.is_reaping("dddddddd"))

    def test_a_session_left_by_a_failed_restore_and_undo_is_reaped(
        self, registry, monitor, make_hub, runners, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(agent_mod, "_INVENTORY_INTERVAL", 0.2)
        h = make_hub()
        backend = RemoteBackend()
        backend._tmp_dir = str(tmp_path / "srv")
        os.makedirs(backend._tmp_dir)
        backend.attach_hub(h)
        h.start()
        a = runners(h, "a", tmp_path / "a")
        wait_for(lambda: "a" in h.connected_runners())

        def refuse(session, key, launch_value):
            raise ValueError("tmux reports another value")

        a.local.restore_session_env = refuse
        a.local.kill_session = lambda session: False  # the runner's own undo is not confirmed
        with _cleanup_held(h):
            with pytest.raises(Exception, match="another value"):
                backend.create_session("s1", "w", "eeeeeeee")
            assert a.runner._terminals == {("s1", "w"): "eeeeeeee"}  # still reported
        # No row for it on the server: the hub reaps it as unowned.
        wait_for(lambda: a.local.windows == {}, timeout=10)
        wait_for(lambda: not h.is_reaping("eeeeeeee"))

    def test_a_row_without_a_runner_is_never_claimed_by_a_report(
        self, registry, monitor, make_hub, runners, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(agent_mod, "_INVENTORY_INTERVAL", 0.2)
        _row("aaaaaaaa")  # a terminal on this host: runner_id NULL
        h = make_hub()
        RemoteBackend().attach_hub(h)
        h.start()
        a = runners(h, "a", tmp_path / "a", hosting={("s1", "w"): "aaaaaaaa"})
        wait_for(lambda: a.local.windows == {}, timeout=10)
        assert db_mod.get_terminal_runner("aaaaaaaa") is None
        assert h.route("s1", "w") is None

    def test_a_routeless_row_is_routed_once_the_registry_confirms_its_runner(
        self, registry, monitor, make_hub, runners, tmp_path
    ):
        h = make_hub()
        RemoteBackend().attach_hub(h, restore=False)  # no seeded route
        _row("aaaaaaaa", runner_id="a")
        h.start()
        a = runners(h, "a", tmp_path / "a", hosting={("s1", "w"): "aaaaaaaa"})
        wait_for(lambda: h.route("s1", "w") == ("a", "aaaaaaaa"))
        wait_for(lambda: "aaaaaaaa" not in monitor._unreachable)
        assert a.local.windows == {"s1": {"w": "aaaaaaaa"}}

    def test_a_terminal_being_placed_is_not_reaped(
        self, registry, monitor, make_hub, runners, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(agent_mod, "_INVENTORY_INTERVAL", 0.2)
        h = make_hub()
        RemoteBackend().attach_hub(h)
        h.start()
        h.note_placing("eeeeeeee", "a")  # its row is about to be written
        a = runners(h, "a", tmp_path / "a", hosting={("s1", "w"): "eeeeeeee"})
        time.sleep(1.0)  # several inventories
        assert a.local.windows == {"s1": {"w": "eeeeeeee"}}

    def test_an_unreadable_registry_never_reaps(
        self, monitor, make_hub, runners, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(agent_mod, "_INVENTORY_INTERVAL", 0.2)

        def broken(_terminal_id):
            raise RuntimeError("database is locked")

        monkeypatch.setattr(db_mod, "terminal_exists", broken)
        h = make_hub()
        RemoteBackend().attach_hub(h, restore=False)
        h.start()
        a = runners(h, "a", tmp_path / "a", hosting={("s1", "w"): "ffffffff"})
        time.sleep(1.0)
        assert a.local.windows == {"s1": {"w": "ffffffff"}}

    def test_a_create_is_recorded_once_written(
        self, registry, monitor, make_hub, runners, tmp_path
    ):
        h = make_hub()
        backend = RemoteBackend()
        backend.attach_hub(h)
        h.start()
        runners(h, "a", tmp_path / "a")
        wait_for(lambda: "a" in h.connected_runners())
        backend.create_session("s1", "w", "aaaaaaaa")
        _row("aaaaaaaa", runner_id=backend.placement_of("aaaaaaaa"))
        assert db_mod.list_runner_placements()[0]["runner_id"] == "a"

        # A restarted server knows where it is before "a" says anything.
        h2 = make_hub()
        RemoteBackend().attach_hub(h2)
        assert h2.route("s1", "w") == ("a", "aaaaaaaa")


# --- A6: every window op is guarded by its terminal --------------------------


class TestTerminalGuard:
    def test_the_runner_refuses_an_op_for_a_terminal_that_lost_the_window(self, tmp_path):
        local = FakeLocalBackend()
        local.windows = {"s1": {"w": "bbbbbbbb"}}
        runner = Runner("ws://unused", TOKEN, "a", backend=local, tmp_dir=str(tmp_path))
        runner._record("s1", "w", "bbbbbbbb")  # a newer terminal reused the name
        for op, extra in [
            ("send_keys", {"keys": "rm -rf"}),
            ("send_special_key", {"key": "C-c"}),
            ("get_history", {}),
            ("kill_window", {}),
            ("pipe_pane", {"pipe_id": "p1"}),
            ("stop_pipe_pane", {}),
            ("get_pane_working_directory", {}),
            ("get_pane_current_command", {}),
        ]:
            args = {"session_name": "s1", "window_name": "w", "expected_terminal_id": "aaaaaaaa"}
            # "Window not found" for that terminal: 404 on every route, as tmux.
            with pytest.raises(ValueError, match="not found"):
                runner.dispatch(op, {**args, **extra})
        assert local.keys == [] and local.windows == {"s1": {"w": "bbbbbbbb"}}
        # The current owner is served.
        runner.dispatch(
            "send_keys",
            {
                "session_name": "s1",
                "window_name": "w",
                "expected_terminal_id": "bbbbbbbb",
                "keys": "ls",
            },
        )
        assert local.keys == [("s1", "w", "ls")]

    def test_every_window_op_carries_the_routed_terminal(self, make_hub, runners, tmp_path):
        h = make_hub()
        backend = RemoteBackend(hub=h)
        backend._tmp_dir = str(tmp_path / "srv")
        os.makedirs(backend._tmp_dir)
        h.start()
        runners(h, "a", tmp_path / "a")
        wait_for(lambda: "a" in h.connected_runners())
        backend.create_session("s1", "w", "aaaaaaaa")
        seen = {}
        real_call = h.call

        def spy(runner_id, op, args):
            seen[op] = dict(args)
            return real_call(runner_id, op, args)

        h.call = spy
        backend.send_keys("s1", "w", "hi")
        backend.send_special_key("s1", "w", "Enter")
        backend.get_history("s1", "w")
        backend.get_pane_working_directory("s1", "w")
        backend.get_pane_current_command("s1", "w")
        backend.pipe_pane("s1", "w", str(tmp_path / "fifo"))
        backend.stop_pipe_pane("s1", "w")
        backend.kill_window("s1", "w")
        window_ops = {op: a for op, a in seen.items() if op != "stage_files"}
        assert len(window_ops) == 8
        assert {a.get("expected_terminal_id") for a in window_ops.values()} == {"aaaaaaaa"}

    def test_a_reused_window_name_rejects_the_stale_route(self, make_hub, runners, tmp_path):
        h = make_hub()
        backend = RemoteBackend(hub=h)
        backend._tmp_dir = str(tmp_path / "srv")
        os.makedirs(backend._tmp_dir)
        h.start()
        a = runners(h, "a", tmp_path / "a")
        wait_for(lambda: "a" in h.connected_runners())
        backend.create_session("s1", "w", "aaaaaaaa")
        # The runner's window now belongs to someone else (e.g. a late create).
        a.runner._record("s1", "w", "bbbbbbbb")
        with pytest.raises(ValueError, match="not found"):
            backend.send_keys("s1", "w", "meant for aaaaaaaa")
        assert a.local.keys == []
        # Killing the stale route kills nothing and forgets the route.
        assert backend.kill_window("s1", "w") is False
        assert a.local.windows == {"s1": {"w": "aaaaaaaa"}}
        assert h.route("s1", "w") is None

    def test_concurrent_re_arms_leave_the_runner_streaming_the_live_sink(
        self, make_hub, runners, tmp_path
    ):
        h = make_hub()
        backend = RemoteBackend(hub=h)
        backend._tmp_dir = str(tmp_path / "srv")
        os.makedirs(backend._tmp_dir)
        h.start()
        a = runners(h, "a", tmp_path / "a")
        wait_for(lambda: "a" in h.connected_runners())
        backend.create_session("s1", "w", "aaaaaaaa")
        real_call = h.call
        inside, peak = [0], [0]

        def slow_arm(runner_id, op, args):
            if op != "pipe_pane":
                return real_call(runner_id, op, args)
            inside[0] += 1
            peak[0] = max(peak[0], inside[0])
            time.sleep(0.3)
            try:
                return real_call(runner_id, op, args)
            finally:
                inside[0] -= 1

        h.call = slow_arm
        fifo = str(tmp_path / "server.fifo")
        threads = [
            threading.Thread(target=backend.pipe_pane, args=("s1", "w", fifo)) for _ in range(2)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        assert peak[0] == 1  # sink-then-arm is one step per window
        assert a.runner._pipes[("s1", "w")].pipe_id == h._pipe_of[("a", "s1", "w")]

    def test_a_window_op_never_overlaps_a_kill_of_the_same_window(self, tmp_path):
        events = []
        sending = threading.Event()

        class Slow(FakeLocalBackend):
            def send_keys(self, session, window, keys, **kwargs):
                events.append("send-start")
                sending.set()
                # Until the kill waits for the window, or got past the lock.
                wait_for(lambda: kill_waits() or "kill" in events, timeout=30)
                super().send_keys(session, window, keys, **kwargs)
                events.append("send-end")

            def kill_window(self, session, window):
                events.append("kill")
                return super().kill_window(session, window)

        local = Slow()
        local.windows = {"s1": {"w": "aaaaaaaa"}}
        runner = Runner("ws://unused", TOKEN, "a", backend=local, tmp_dir=str(tmp_path))
        runner._record("s1", "w", "aaaaaaaa")

        def kill_waits():
            _lock, users = runner._window_locks._entries.get(("s1", "w"), (None, [0]))
            return users[0] == 2  # the send holds it, the kill is next

        guard = {"session_name": "s1", "window_name": "w", "expected_terminal_id": "aaaaaaaa"}
        sender = threading.Thread(
            target=runner.dispatch, args=("send_keys", {**guard, "keys": "x"}), daemon=True
        )
        sender.start()
        try:
            assert sending.wait(5)  # the send is inside the backend call
            runner.dispatch("kill_window", dict(guard))
        finally:
            sender.join(60)
        assert not sender.is_alive()
        assert events == ["send-start", "send-end", "kill"]

    def test_a_slow_window_does_not_starve_the_runner(self, make_hub, runners, tmp_path):
        h = make_hub(call_timeout=10)
        backend = RemoteBackend(hub=h)
        backend._tmp_dir = str(tmp_path / "srv")
        os.makedirs(backend._tmp_dir)
        h.start()
        a = runners(h, "a", tmp_path / "a", max_terminals=2)
        wait_for(lambda: "a" in h.connected_runners())
        backend.create_session("s1", "slow", "aaaaaaaa")
        backend.create_window("s1", "fast", "bbbbbbbb")
        a.local.block_send_keys.set()  # each send on "slow" takes 5s
        stuck = [
            threading.Thread(target=_try, args=(lambda: backend.send_keys("s1", "slow", "x"),))
            for _ in range(40)  # more than the default executor's threads
        ]
        for t in stuck:
            t.start()
        time.sleep(0.5)
        started = time.monotonic()
        assert backend.get_history("s1", "fast") == "history of s1:fast"
        assert time.monotonic() - started < 3

    def test_a_create_queued_behind_its_window_is_already_in_flight(self, tmp_path):
        import asyncio

        local = FakeLocalBackend()
        runner = Runner("ws://unused", TOKEN, "a", backend=local, tmp_dir=str(tmp_path))
        seen = {}

        async def scenario():
            sent = []

            class WS:
                async def send(self, data):
                    sent.append(data)

            held, release = asyncio.Event(), asyncio.Event()

            async def hold():  # another call holds the window
                async with runner._async_window_locks.hold(("s1", "w")):
                    held.set()
                    await release.wait()

            holder = asyncio.ensure_future(hold())
            await held.wait()
            frame = (
                '{"type": "call", "id": "1", "op": "create_session", "args": '
                '{"session_name": "s1", "window_name": "w", "terminal_id": "aaaaaaaa"}}'
            )
            task = asyncio.ensure_future(runner._serve_call(WS(), frame))
            await asyncio.sleep(0.05)
            seen["queued"] = runner.dispatch("cleanup_terminal_exact", {"terminal_id": "aaaaaaaa"})
            release.set()
            await holder
            await task
            seen["after"] = sorted(runner._creating)

        asyncio.run(scenario())
        assert seen["queued"]["outcome"] == "unknown"  # never "absent" while queued
        assert seen["after"] == []
        assert local.windows == {"s1": {"w": "aaaaaaaa"}}

    def test_a_create_whose_window_was_re_reported_is_unconfirmed(
        self, make_hub, runners, tmp_path, monkeypatch
    ):
        from cli_agent_orchestrator.runner.protocol import RunnerOutcomeUnknown

        # The report below is made up: a real one would take its route away again.
        monkeypatch.setattr(agent_mod, "_INVENTORY_INTERVAL", 3600)
        h = make_hub()
        backend = RemoteBackend(hub=h)
        h.start()
        a = runners(h, "a", tmp_path / "a")
        wait_for(lambda: "a" in h.connected_runners())
        real_call = h.call

        def racing(runner_id, op, args):
            value = real_call(runner_id, op, args)
            if op == "create_session":  # a report lands before add_route
                with h._lock:
                    h._routes[("s1", "w")] = hub_mod._Route("a", "bbbbbbbb")
            return value

        h.call = racing
        with _cleanup_held(h):
            with pytest.raises(RunnerOutcomeUnknown):
                backend.create_session("s1", "w", "aaaaaaaa")
            assert h.route("s1", "w") == ("a", "bbbbbbbb")  # the report wins
            assert h.is_reaping("aaaaaaaa")
        assert not h.is_reaping("aaaaaaaa")
        assert a.local.windows == {}  # the unconfirmed pane is gone
        assert h.route("s1", "w") == ("a", "bbbbbbbb")

    def test_a_pipe_is_never_opened_for_a_displaced_route(self, make_hub):
        h = make_hub()
        h.add_route("s1", "w", "b", "aaaaaaaa")  # runner b won the window
        with pytest.raises(ValueError):
            h.open_pipe("a", "s1", "w", "/tmp/x.fifo", "aaaaaaaa")
        with pytest.raises(ValueError):
            h.open_pipe("b", "s1", "w", "/tmp/x.fifo", "cccccccc")
        assert h._pipe_of == {}

    def test_a_stale_reconciliation_never_acts_on_a_terminal_placed_elsewhere(self, make_hub):
        h = make_hub()
        asked = []
        h.bind(ownership=lambda t, r: asked.append((t, r)) or False)
        h.mark_for_reaping = lambda r, t: asked.append(("reap", r, t))
        h.add_route("s1", "w", "b", "aaaaaaaa")  # b holds it
        h._reconcile_registry("a", ["aaaaaaaa"], {"aaaaaaaa": ("s1", "w")})  # a's late pass
        assert asked == []
        h._reconcile_registry("b", ["aaaaaaaa"])
        assert asked == [("aaaaaaaa", "b")]

    def test_a_dropped_connection_never_clears_a_create_still_running(self, tmp_path):
        import asyncio

        inside, gate = threading.Event(), threading.Event()

        class Slow(FakeLocalBackend):
            def create_session(self, *args, **kwargs):
                inside.set()
                assert gate.wait(60)
                return super().create_session(*args, **kwargs)

        runner = Runner("ws://unused", TOKEN, "a", backend=Slow(), tmp_dir=str(tmp_path))
        seen = {}

        async def scenario():
            class WS:
                async def send(self, data):
                    pass

            frame = (
                '{"type": "call", "id": "1", "op": "create_session", "args": '
                '{"session_name": "s1", "window_name": "w", "terminal_id": "aaaaaaaa"}}'
            )
            task = asyncio.ensure_future(runner._serve_call(WS(), frame))
            try:
                # The worker thread is inside the create.
                assert await asyncio.to_thread(inside.wait, 5)
                task.cancel()  # the connection dropped
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 60)
                with runner._lock:
                    seen["during"] = sorted(runner._creating)
            finally:
                gate.set()
            await asyncio.get_running_loop().shutdown_default_executor()  # the create ends
            seen["after"] = sorted(runner._creating)

        asyncio.run(scenario())
        assert seen["during"] == ["aaaaaaaa"]  # still reported as in flight
        assert seen["after"] == []

    def test_a_pending_placement_is_claimable_only_by_the_runner_it_chose(self, make_hub):
        h = make_hub()
        h.note_placing("aaaaaaaa", "b")
        with h._lock:
            from_b = h._classify_locked("b", {("s1", "w"): "aaaaaaaa"})
            from_c = h._classify_locked("c", {("s1", "w"): "aaaaaaaa"})
        assert from_b.accepted == {("s1", "w"): "aaaaaaaa"} and not from_b.foreign
        assert from_c.foreign == ["aaaaaaaa"] and not from_c.accepted and not from_c.unknown

    def test_a_routed_terminal_is_claimable_only_by_its_runner(self, make_hub):
        h = make_hub()
        h.add_route("s1", "w", "a", "aaaaaaaa")
        with h._lock:
            report = h._classify_locked("b", {("s1", "w"): "aaaaaaaa", ("s2", "w"): "cccccccc"})
        assert report.foreign == ["aaaaaaaa"]
        assert report.unknown == {"cccccccc": ("s2", "w")}  # the registry decides
        assert not report.accepted
        h._adopt_locked("b", report)
        assert h.route("s1", "w") == ("a", "aaaaaaaa") and h.route("s2", "w") is None

    def test_one_window_name_on_two_runners_is_neither_moved_nor_reaped(self, make_hub):
        h = make_hub()
        reaped = []
        h.mark_for_reaping = lambda r, t: reaped.append((r, t))
        h.add_route("s1", "w", "a", "aaaaaaaa")
        h.note_placing("bbbbbbbb", "b")  # b's own terminal, same window name
        with h._lock:
            report = h._classify_locked("b", {("s1", "w"): "bbbbbbbb"})
        assert report.conflicts == [("s1", "w")]
        assert not (report.accepted or report.unknown or report.foreign)
        h._after_report("b", report)
        assert reaped == [] and h.route("s1", "w") == ("a", "aaaaaaaa")

    def test_a_report_awaiting_the_registry_blocks_absence_proofs(self, make_hub):
        h = make_hub()
        with h._lock:
            h._members["a"] = hub_mod._Member(
                claims=frozenset(), last_seen=time.time(), reported=True
            )
            h._conns["a"] = hub_mod._Connection(
                info=hub_mod.RunnerInfo("a", frozenset(), True, 1, "/tmp"), ws=None
            )
            report = h._classify_locked("a", {("s1", "w"): "cccccccc"})
            h._adopt_locked("a", report)
        assert report.unknown == {"cccccccc": ("s1", "w")}
        assert h.can_prove_unrouted_absence() is False  # it may be the one asked about
        assert h._adopt_confirmed("a", "cccccccc", ("s1", "w")) is True
        assert h.route("s1", "w") == ("a", "cccccccc")
        assert h.can_prove_unrouted_absence() is True

    def test_a_confirmation_for_a_pane_no_longer_reported_routes_nothing(self, make_hub):
        h = make_hub()
        with h._lock:
            h._members["a"] = hub_mod._Member(
                claims=frozenset(), last_seen=time.time(), reported=True
            )
            h._conns["a"] = hub_mod._Connection(
                info=hub_mod.RunnerInfo("a", frozenset(), True, 1, "/tmp"), ws=None
            )
            h._adopt_locked("a", h._classify_locked("a", {("s1", "w"): "cccccccc"}))
            # The next inventory no longer lists it: the pane is gone.
            h._adopt_locked("a", h._classify_locked("a", {}))
        assert h._adopt_confirmed("a", "cccccccc", ("s1", "w")) is False
        assert h.route("s1", "w") is None
        assert h.can_prove_unrouted_absence() is True

    def test_a_confirmation_in_another_window_routes_nothing(self, make_hub):
        h = make_hub()
        with h._lock:
            h._conns["a"] = hub_mod._Connection(
                info=hub_mod.RunnerInfo("a", frozenset(), True, 1, "/tmp"), ws=None
            )
            h._adopt_locked("a", h._classify_locked("a", {("s1", "w2"): "cccccccc"}))
        assert h._adopt_confirmed("a", "cccccccc", ("s1", "w")) is False
        assert h.route("s1", "w") is None and h.route("s1", "w2") is None

    def test_a_failed_placement_authorises_no_report(self, make_hub):
        h = make_hub()
        h.note_placing("aaaaaaaa", "a")
        h.end_placing("aaaaaaaa", routed=False)
        with h._lock:
            report = h._classify_locked("a", {("s1", "w"): "aaaaaaaa"})
        assert report.unknown == {"aaaaaaaa": ("s1", "w")} and not report.accepted
        assert "aaaaaaaa" not in h._settling  # no grace either: the registry decides now

    def test_a_routed_placement_keeps_only_the_row_write_grace(self, make_hub):
        h = make_hub()
        h.note_placing("aaaaaaaa", "a")
        h.add_route("s1", "w", "a", "aaaaaaaa")
        h.end_placing("aaaaaaaa", routed=True)
        assert "aaaaaaaa" not in h._placing and "aaaaaaaa" in h._settling
        asked = []
        h.bind(ownership=lambda t, r: asked.append((t, r)) or False)
        h._reconcile_registry("a", ["aaaaaaaa"])
        assert asked == []  # its row may not be written yet

    def test_a_dropped_route_ends_its_placement(self, make_hub):
        h = make_hub()
        h.note_placing("aaaaaaaa", "a")
        h.add_route("s1", "w", "a", "aaaaaaaa")
        h.drop_route("s1", "w", "a")
        assert "aaaaaaaa" not in h._placing and "aaaaaaaa" not in h._settling
        h.add_route("s1", "w", "a", "bbbbbbbb")  # a replacement in that window
        with h._lock:
            report = h._classify_locked("a", {("s1", "w"): "aaaaaaaa"})  # a stale report
        assert not report.accepted
        assert h.route("s1", "w") == ("a", "bbbbbbbb")

    def test_a_failed_create_ends_its_placement(self, make_hub):
        from cli_agent_orchestrator.runner.protocol import RunnerUnavailable

        h = make_hub()
        backend = RemoteBackend(hub=h)
        h.reserve = lambda session, new_session: "a"
        h.release_reservation = lambda runner_id: None

        def refuse(runner_id, op, args):
            raise RunnerUnavailable("runner a is not connected")

        h.call = refuse
        with pytest.raises(RunnerUnavailable):
            backend.create_session("s1", "w", "aaaaaaaa")
        assert "aaaaaaaa" not in h._placing and "aaaaaaaa" not in h._settling

    def test_a_terminal_awaiting_the_registry_uses_capacity(self, make_hub):
        h = make_hub()
        with h._lock:
            h._adopt_locked("a", h._classify_locked("a", {("s1", "w"): "cccccccc"}))
            assert h._load_locked("a") == 1
            h._reap.setdefault("a", set()).add("cccccccc")  # also queued for reaping
            assert h._load_locked("a") == 1  # counted once

    def test_the_ownership_check_never_writes_the_row(self, registry):
        from cli_agent_orchestrator.backends.remote_backend import _terminal_owned

        _row("aaaaaaaa", runner_id="a")
        _row("bbbbbbbb", window="w2")  # a terminal on this host
        assert _terminal_owned("aaaaaaaa", "a") is True
        assert _terminal_owned("aaaaaaaa", "b") is False
        assert _terminal_owned("bbbbbbbb", "a") is False
        assert _terminal_owned("cccccccc", "a") is False
        assert db_mod.get_terminal_runner("aaaaaaaa") == "a"
        assert db_mod.get_terminal_runner("bbbbbbbb") is None

    def test_reports_are_reconciled_on_one_worker(self, make_hub):
        h = make_hub()
        release = threading.Event()
        calls = []

        def ownership(terminal_id, runner_id):
            calls.append(terminal_id)
            release.wait(5)  # a stalled database
            return True

        h.bind(ownership=ownership)
        h.add_route("s1", "w", "a", "aaaaaaaa")
        before = threading.active_count()
        for _ in range(20):
            h._after_report("a", _accepted("aaaaaaaa"))
        time.sleep(0.2)
        assert threading.active_count() - before <= 1
        release.set()
        wait_for(lambda: not h._reconcile_running)
        assert len(calls) <= 2  # coalesced, not one pass per report

    def test_coalesced_reports_still_count_toward_reaping(self, make_hub):
        h = make_hub()
        reaped = []
        release = threading.Event()
        h.add_route("s0", "w", "z", "zzzzzzzz")
        h.add_route("s1", "w", "a", "dddddddd")

        def ownership(terminal_id, runner_id):
            if terminal_id == "zzzzzzzz":
                release.wait(5)  # the worker is busy with another runner
                return True
            return False  # no row

        h.bind(ownership=ownership)
        h.mark_for_reaping = lambda r, t: reaped.append((r, t))
        h._after_report("z", _accepted("zzzzzzzz"))
        time.sleep(0.1)
        h._after_report("a", _accepted("dddddddd"))  # hello
        h._after_report("a", _accepted("dddddddd"))  # inventory, merged with it
        release.set()
        wait_for(lambda: not h._reconcile_running)
        assert reaped == [("a", "dddddddd")]  # two reports, two strikes

    def test_the_reconcile_queue_is_served_oldest_first(self, make_hub):
        h = make_hub()
        order = []
        release = threading.Event()
        for runner in ("x", "a", "b"):
            h.add_route(f"s-{runner}", "w", runner, f"{runner * 8}")

        def ownership(terminal_id, runner_id):
            order.append(runner_id)
            if runner_id == "x":
                release.wait(5)
            return True

        h.bind(ownership=ownership)
        h._after_report("x", _accepted("xxxxxxxx"))
        time.sleep(0.1)
        h._after_report("b", _accepted("bbbbbbbb"))
        h._after_report("a", _accepted("aaaaaaaa"))
        h._after_report("b", _accepted("bbbbbbbb"))  # b re-reports: keeps its place
        release.set()
        wait_for(lambda: not h._reconcile_running)
        assert order == ["x", "b", "a"]

    def test_a_route_displaced_while_the_old_sink_drains_gets_no_sink(self, make_hub, tmp_path):
        h = make_hub()
        h.add_route("s1", "w", "a", "aaaaaaaa")
        h.open_pipe("a", "s1", "w", str(tmp_path / "x.fifo"), "aaaaaaaa")
        old = h._sinks[h._pipe_of[("a", "s1", "w")]]
        real_join = old.join

        def displace_then_join(*args, **kwargs):
            with h._lock:
                h._routes[("s1", "w")] = hub_mod._Route("b", "aaaaaaaa")
            return real_join(*args, **kwargs)

        old.join = displace_then_join
        with pytest.raises(ValueError):
            h.open_pipe("a", "s1", "w", str(tmp_path / "x.fifo"), "aaaaaaaa")
        assert ("a", "s1", "w") not in h._pipe_of

    def test_a_kill_reply_never_drops_a_newer_route(self, make_hub):
        h = make_hub()
        with h._lock:
            h._routes[("s1", "w")] = hub_mod._Route(runner_id="a", terminal_id="bbbbbbbb")
        h.drop_route("s1", "w", "a", "aaaaaaaa")  # the reply for the old incarnation
        assert h.route("s1", "w") == ("a", "bbbbbbbb")
        h.drop_route("s1", "w", "b", "bbbbbbbb")  # another runner's reply
        assert h.route("s1", "w") == ("a", "bbbbbbbb")
        h.drop_route("s1", "w", "a", "bbbbbbbb")
        assert h.route("s1", "w") is None

    def test_a_failed_tag_with_no_stderr_still_fails_and_an_unconfirmed_undo_stays_tracked(
        self, tmp_path, monkeypatch
    ):
        class Stuck(FakeLocalBackend):
            def kill_session(self, session):
                return False  # kill not confirmed

        local = Stuck()
        runner = Runner("ws://unused", TOKEN, "a", backend=local, tmp_dir=str(tmp_path))
        runner._owns_tmux = True

        class Failed:
            returncode, stdout, stderr = 1, "", ""

        monkeypatch.setattr(agent_mod.subprocess, "run", lambda *a, **k: Failed())
        with pytest.raises(TerminalBackendError, match="exit status 1"):
            runner.dispatch(
                "create_session",
                {"session_name": "s1", "window_name": "w", "terminal_id": "aaaaaaaa"},
            )
        # Still reported, so the hub reaps it as a terminal with no row.
        assert runner._terminals == {("s1", "w"): "aaaaaaaa"}

    @pytest.mark.parametrize("kill", ["confirmed", "unconfirmed", "raises"])
    def test_a_failed_session_env_restore_keeps_its_error_and_tracks_an_unconfirmed_undo(
        self, tmp_path, kill
    ):
        class Refusing(FakeLocalBackend):
            def restore_session_env(self, session, key, launch_value):
                raise ValueError("tmux reports another value")

            def kill_session(self, session):
                if kill == "raises":
                    raise TerminalBackendError("tmux server gone")
                return kill == "confirmed" and super().kill_session(session)

        local = Refusing()
        runner = Runner("ws://unused", TOKEN, "a", backend=local, tmp_dir=str(tmp_path))
        with pytest.raises(ValueError, match="another value"):  # the restore's, not the kill's
            runner.dispatch(
                "create_session",
                {"session_name": "s1", "window_name": "w", "terminal_id": "aaaaaaaa"},
            )
        if kill == "confirmed":
            assert local.windows == {} and runner._terminals == {}
        else:
            # Still reported, so the hub reaps it as a terminal with no row.
            assert local.windows == {"s1": {"w": "aaaaaaaa"}}
            assert runner._terminals == {("s1", "w"): "aaaaaaaa"}

    def test_a_failed_owner_tag_undoes_the_create(self, tmp_path, monkeypatch):
        local = FakeLocalBackend()
        runner = Runner("ws://unused", TOKEN, "a", backend=local, tmp_dir=str(tmp_path))
        runner._owns_tmux = True  # as if driving its own tmux

        class Failed:
            returncode, stdout, stderr = 1, "", "no server running"

        monkeypatch.setattr(agent_mod.subprocess, "run", lambda *a, **k: Failed())
        with pytest.raises(TerminalBackendError, match="could not tag"):
            runner.dispatch(
                "create_session",
                {"session_name": "s1", "window_name": "w", "terminal_id": "aaaaaaaa"},
            )
        assert local.windows == {} and runner._terminals == {}


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not installed")
class TestRunnerRestartRecovery:
    def test_a_restarted_runner_re_adopts_only_its_own_windows(self, tmp_path, monkeypatch):
        # Short: a unix socket path under pytest's tmp_path overflows on macOS.
        sock_dir = tempfile.mkdtemp(prefix="cao-rt-", dir="/tmp")
        monkeypatch.setenv("TMUX_TMPDIR", sock_dir)
        monkeypatch.delenv("TMUX", raising=False)

        def tmux(*args):
            return subprocess.run(["tmux", *args], capture_output=True, text=True, timeout=10)

        try:
            tmux("new-session", "-d", "-s", "s1", "-n", "mine")
            tmux("set-option", "-w", "-t", "=s1:=mine", "@cao_terminal_id", "aaaaaaaa")
            tmux("set-option", "-w", "-t", "=s1:=mine", RUNNER_ID_OPTION, "a")
            tmux("new-window", "-d", "-t", "=s1", "-n", "local")  # a local CAO's window
            tmux("set-option", "-w", "-t", "=s1:=local", "@cao_terminal_id", "bbbbbbbb")
            tmux("new-window", "-d", "-t", "=s1", "-n", "other")
            tmux("set-option", "-w", "-t", "=s1:=other", "@cao_terminal_id", "cccccccc")
            tmux("set-option", "-w", "-t", "=s1:=other", RUNNER_ID_OPTION, "b")

            runner = Runner("ws://unused", TOKEN, "a", tmp_dir=str(tmp_path / "rt"))
            assert runner.recover_terminals() == 1
            assert runner._terminals == {("s1", "mine"): "aaaaaaaa"}
            runner._tag_owner("s1", "local", created_session=False)
            out = tmux("show-options", "-w", "-v", "-t", "=s1:=local", RUNNER_ID_OPTION)
            assert out.stdout.strip() == "a"
        finally:
            tmux("kill-server")
            shutil.rmtree(sock_dir, ignore_errors=True)

    def test_a_session_a_failed_restore_left_running_is_re_adopted_after_a_restart(
        self, tmp_path, monkeypatch
    ):
        sock_dir = tempfile.mkdtemp(prefix="cao-rt-", dir="/tmp")
        monkeypatch.setenv("TMUX_TMPDIR", sock_dir)
        monkeypatch.delenv("TMUX", raising=False)

        class Refusing(TmuxBackend):
            def restore_session_env(self, session, key, launch_value):
                raise ValueError("tmux reports another value")

            def kill_session(self, session):
                return False  # not confirmed: the session lives on

        try:
            runner = Runner(
                "ws://unused", TOKEN, "a", backend=Refusing(), tmp_dir=str(tmp_path / "rt")
            )
            runner._owns_tmux = True  # as when it builds its own tmux backend
            with pytest.raises(ValueError, match="another value"):
                runner.dispatch(
                    "create_session",
                    {"session_name": "s1", "window_name": "w", "terminal_id": "aaaaaaaa"},
                )
            # The runner process restarts; its tmux server does not.
            restarted = Runner("ws://unused", TOKEN, "a", tmp_dir=str(tmp_path / "rt2"))
            assert restarted.recover_terminals() == 1
            assert restarted._terminals == {("s1", "w"): "aaaaaaaa"}  # reported, so reaped
        finally:
            subprocess.run(["tmux", "kill-server"], capture_output=True, timeout=10)
            shutil.rmtree(sock_dir, ignore_errors=True)

    def test_a_runner_with_an_injected_backend_never_reads_tmux(self, tmp_path):
        runner = Runner(
            "ws://unused", TOKEN, "a", backend=FakeLocalBackend(), tmp_dir=str(tmp_path)
        )
        assert runner.recover_terminals() == 0


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not installed")
def test_a_window_a_person_split_on_the_runner_has_no_input_box_to_read(tmp_path, monkeypatch):
    # The inbox reads the box with input_pane: a paste goes to the active pane,
    # so a read of another pane must show nothing.
    sock_dir = tempfile.mkdtemp(prefix="cao-ip-", dir="/tmp")
    monkeypatch.setenv("TMUX_TMPDIR", sock_dir)
    monkeypatch.delenv("TMUX", raising=False)
    window = {"session_name": "s1", "window_name": "w", "expected_terminal_id": "aaaaaaaa"}

    def box(**options):
        return runner.dispatch("get_history", {**window, "visible_only": True, **options})

    try:
        runner = Runner("ws://unused", TOKEN, "a", tmp_dir=str(tmp_path / "rt"))
        runner.dispatch("create_session", {**window, "terminal_id": "aaaaaaaa"})
        runner.dispatch("send_keys", {**window, "keys": "echo from-cao", "enter_count": 0})
        wait_for(lambda: "from-cao" in box(input_pane=True), timeout=10)
        subprocess.run(["tmux", "split-window", "-t", "=s1:=w"], check=True, timeout=10)
        assert box(input_pane=True) == ""
        assert "from-cao" in box()
    finally:
        subprocess.run(["tmux", "kill-server"], capture_output=True, timeout=10)
        shutil.rmtree(sock_dir, ignore_errors=True)


# --- A7: unreachable runners read UNKNOWN ------------------------------------


class TestReachability:
    def test_disconnect_reads_unknown_and_reconnect_restores(
        self, monitor, make_hub, runners, tmp_path
    ):
        h = make_hub()
        backend = RemoteBackend()
        backend.attach_hub(h, restore=False)
        h.start()
        a = runners(h, "a", tmp_path / "a")
        wait_for(lambda: "a" in h.connected_runners())
        backend.create_session("s1", "w", "aaaaaaaa")
        with monitor._lock:
            monitor._last_status["aaaaaaaa"] = TerminalStatus.PROCESSING  # last parsed
        assert "aaaaaaaa" not in monitor._unreachable

        a.stop()
        wait_for(lambda: "aaaaaaaa" in monitor._unreachable)
        # Never the stale PROCESSING (or a stale COMPLETED) while out of reach.
        assert monitor.get_status("aaaaaaaa") is TerminalStatus.UNKNOWN
        assert monitor.status_observation("aaaaaaaa").status is TerminalStatus.UNKNOWN

        runners(h, "a", tmp_path / "a2", hosting=dict(a.runner._terminals))
        wait_for(lambda: "aaaaaaaa" not in monitor._unreachable)
        with monitor._lock:
            assert monitor._last_status["aaaaaaaa"] is TerminalStatus.PROCESSING

    def test_an_expired_member_stays_unknown(self, monitor, make_hub, runners, tmp_path):
        h = make_hub(expiry=0.2)
        backend = RemoteBackend()
        backend.attach_hub(h, restore=False)
        h.start()
        a = runners(h, "a", tmp_path / "a")
        wait_for(lambda: "a" in h.connected_runners())
        backend.create_session("s1", "w", "aaaaaaaa")
        a.stop()
        wait_for(lambda: "aaaaaaaa" in monitor._unreachable)
        time.sleep(0.3)
        assert h.can_prove_unrouted_absence() is False  # triggers expiry
        assert h.is_reaping("aaaaaaaa")
        assert monitor.get_status("aaaaaaaa") is TerminalStatus.UNKNOWN

    def test_a_new_runner_process_gets_its_lost_pipes_re_armed(
        self, registry, monitor, make_hub, runners, tmp_path, monkeypatch
    ):
        from cli_agent_orchestrator.backends import remote_backend as rb_mod
        from cli_agent_orchestrator.services import fifo_reader, terminal_service

        monkeypatch.setattr(rb_mod, "_RESYNC_RETRY_DELAY", 0.05)  # under load a try can fail
        # The resync worker registry is module-global: another test's worker for
        # the same id may still be retrying, and would absorb this request.
        monkeypatch.setattr(rb_mod, "_resyncing", set())
        monkeypatch.setattr(rb_mod, "_resync_again", set())
        h = make_hub()
        backend = RemoteBackend()
        backend._tmp_dir = str(tmp_path / "srv")
        os.makedirs(backend._tmp_dir)
        backend.attach_hub(h, restore=False)
        h.start()
        a = runners(h, "a", tmp_path / "a")
        wait_for(lambda: "a" in h.connected_runners())
        backend.create_session("s1", "w", "aaaaaaaa")
        _row("aaaaaaaa", runner_id="a")
        fifo = str(tmp_path / "server.fifo")
        backend.pipe_pane("s1", "w", fifo)
        manager = fifo_reader.FifoManager()  # the reader this terminal was created with
        manager._pane_probe["aaaaaaaa"] = lambda: backend.get_history("s1", "w")
        manager._rearm["aaaaaaaa"] = lambda: (
            backend.stop_pipe_pane("s1", "w"),
            backend.pipe_pane("s1", "w", fifo),
        )
        manager._readers["aaaaaaaa"] = threading.Event()
        monkeypatch.setattr(fifo_reader, "fifo_manager", manager)
        monkeypatch.setattr(terminal_service, "fifo_manager", manager)
        first_pipe = h._pipe_of[("a", "s1", "w")]
        h.end_placing("aaaaaaaa", routed=True)
        with h._lock:
            h._settling.pop("aaaaaaaa", None)  # long past its creation
        a.stop()
        wait_for(lambda: "a" not in h.connected_runners())

        # A new process: same panes (re-adopted), but none of the pipes. The
        # terminal is latched UNKNOWN until its stream is restored, never left
        # at a status derived before the outage.
        b = runners(h, "a", tmp_path / "a2", hosting={("s1", "w"): "aaaaaaaa"})
        # Re-armed by the resync worker, a thread of its own: generous under load.
        wait_for(lambda: ("s1", "w") in b.local.piped, 20)
        wait_for(lambda: h._pipe_of.get(("a", "s1", "w")) not in (None, first_pipe), 20)
        assert b.runner._pipes[("s1", "w")].pipe_id == h._pipe_of[("a", "s1", "w")]
        wait_for(lambda: monitor.stream_gap_generation("aaaaaaaa") is None, 20)  # resynced

    def test_a_reconnect_of_the_same_process_keeps_its_pipes(
        self, monitor, make_hub, runners, tmp_path
    ):
        h = make_hub()
        backend = RemoteBackend()
        backend._tmp_dir = str(tmp_path / "srv")
        os.makedirs(backend._tmp_dir)
        backend.attach_hub(h, restore=False)
        h.start()
        runners(h, "a", tmp_path / "a")
        wait_for(lambda: "a" in h.connected_runners())
        backend.create_session("s1", "w", "aaaaaaaa")
        backend.pipe_pane("s1", "w", str(tmp_path / "server.fifo"))
        pipe_id = h._pipe_of[("a", "s1", "w")]
        report = hub_mod._Report(accepted={("s1", "w"): "aaaaaaaa"})
        h.end_placing("aaaaaaaa", routed=True)
        with h._lock:
            h._settling.pop("aaaaaaaa", None)  # long past its creation
            assert h._streams_to_restore_locked("a", [pipe_id], report) == []
            assert h._streams_to_restore_locked("a", None, report) == []  # not listed: kept
            assert h._streams_to_restore_locked("a", [], report) == ["aaaaaaaa"]

    def test_a_pane_its_runner_stops_reporting_reads_unknown(
        self, monitor, make_hub, runners, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(agent_mod, "_INVENTORY_INTERVAL", 0.2)
        h = make_hub()
        RemoteBackend().attach_hub(h, restore=False)
        h.start()
        h.note_placing("aaaaaaaa", "a")  # placed there: its report is accepted
        a = runners(h, "a", tmp_path / "a", hosting={("s1", "w"): "aaaaaaaa"})
        wait_for(lambda: h.route("s1", "w") is not None)
        with monitor._lock:
            monitor._last_status["aaaaaaaa"] = TerminalStatus.PROCESSING
        a.runner._forget(("s1", "w"))  # the window vanished on the runner
        wait_for(lambda: h.route("s1", "w") is None)
        wait_for(lambda: "aaaaaaaa" in monitor._unreachable)
        assert monitor.get_status("aaaaaaaa") is TerminalStatus.UNKNOWN

    def test_working_directory_surfaces_an_unreachable_runner(
        self, monitor, make_hub, runners, tmp_path
    ):
        from cli_agent_orchestrator.runner.protocol import RunnerUnavailable

        h = make_hub()
        backend = RemoteBackend()
        backend.attach_hub(h, restore=False)
        h.start()
        a = runners(h, "a", tmp_path / "a")
        wait_for(lambda: "a" in h.connected_runners())
        backend.create_session("s1", "w", "aaaaaaaa")
        assert backend.get_pane_working_directory("s1", "w") == "/workspace"
        a.stop()
        wait_for(lambda: "a" not in h.connected_runners())
        with pytest.raises(RunnerUnavailable):  # 503, not a 200 with null
            backend.get_pane_working_directory("s1", "w")

    def test_a_displaced_incarnation_loses_its_sink_and_reads_unknown(
        self, monitor, make_hub, runners, tmp_path
    ):
        h = make_hub()
        backend = RemoteBackend()
        backend._tmp_dir = str(tmp_path / "srv")
        os.makedirs(backend._tmp_dir)
        backend.attach_hub(h, restore=False)
        h.start()
        runners(h, "a", tmp_path / "a")
        wait_for(lambda: "a" in h.connected_runners())
        backend.create_session("s1", "w", "aaaaaaaa")
        backend.pipe_pane("s1", "w", str(tmp_path / "server.fifo"))
        old_pipe = h._pipe_of[("a", "s1", "w")]
        # A report now names a different terminal in that window, one being
        # placed there (a report of an unplaced one would not be routed).
        h.note_placing("bbbbbbbb", "a")
        h._on_frame(
            h._conns["a"],
            '{"type": "inventory", "terminals": '
            '[{"session": "s1", "window": "w", "terminal_id": "bbbbbbbb"}], "creating": []}',
        )
        assert h.route("s1", "w") == ("a", "bbbbbbbb")
        assert old_pipe not in h._sinks  # no longer fed from the old incarnation
        wait_for(lambda: "aaaaaaaa" in monitor._unreachable)
        assert "bbbbbbbb" not in monitor._unreachable

    def test_an_expired_runner_stops_keeping_its_session_alive(self, make_hub, runners, tmp_path):
        h = make_hub()
        backend = RemoteBackend(hub=h)
        backend._tmp_dir = str(tmp_path / "srv")
        os.makedirs(backend._tmp_dir)
        h.start()
        a = runners(h, "a", tmp_path / "a")
        wait_for(lambda: "a" in h.connected_runners())
        backend.create_session("s1", "w", "aaaaaaaa")
        a.stop()
        wait_for(lambda: "a" not in h.connected_runners())
        assert backend.session_exists("s1") is True  # unreachable, not absent
        with h._lock:
            h._members["a"].last_seen -= h.expiry + 1  # silent for too long
        # No placement ran in between; the route read itself expires "a".
        assert h.session_runners("s1") == []
        assert h.is_reaping("aaaaaaaa")

    def test_teardown_clears_the_mark(self, monitor):
        monitor.set_unreachable("aaaaaaaa", True)
        monitor.clear_terminal("aaaaaaaa")
        assert "aaaaaaaa" not in monitor._unreachable


# --- A3: token from a file ------------------------------------------------------


class TestToken:
    @pytest.fixture(autouse=True)
    def _fresh(self, monkeypatch):
        token_mod._reset_for_tests()
        monkeypatch.delenv(token_mod.TOKEN_ENV, raising=False)
        monkeypatch.delenv(token_mod.TOKEN_FILE_ENV, raising=False)
        yield
        token_mod._reset_for_tests()

    def test_the_file_wins_and_both_variables_are_removed(self, tmp_path, monkeypatch):
        f = tmp_path / "token"
        f.write_text("from-file\n")
        monkeypatch.setenv(token_mod.TOKEN_ENV, "from-env")
        monkeypatch.setenv(token_mod.TOKEN_FILE_ENV, str(f))
        assert token_mod.runner_token() == "from-file"
        assert token_mod.TOKEN_ENV not in os.environ
        assert token_mod.TOKEN_FILE_ENV not in os.environ
        assert token_mod.runner_token() == "from-file"  # read once

    def test_the_environment_alone_still_works(self, monkeypatch):
        monkeypatch.setenv(token_mod.TOKEN_ENV, "from-env")
        assert token_mod.runner_token() == "from-env"
        assert token_mod.TOKEN_ENV not in os.environ

    def test_an_unreadable_file_fails_closed(self, tmp_path, monkeypatch):
        monkeypatch.setenv(token_mod.TOKEN_ENV, "from-env")
        monkeypatch.setenv(token_mod.TOKEN_FILE_ENV, str(tmp_path / "missing"))
        assert token_mod.runner_token() is None  # never the env fallback

    def test_a_file_that_is_not_utf8_fails_closed_without_logging_it(
        self, tmp_path, monkeypatch, caplog
    ):
        f = tmp_path / "token"
        f.write_bytes(b"\xfe\xedsecret")
        monkeypatch.setenv(token_mod.TOKEN_ENV, "from-env")
        monkeypatch.setenv(token_mod.TOKEN_FILE_ENV, str(f))
        with caplog.at_level("ERROR", logger=token_mod.__name__):
            assert token_mod.runner_token() is None  # no traceback, no env fallback
        assert "not UTF-8" in caplog.text
        assert "0xfe" not in caplog.text and "secret" not in caplog.text

    def test_the_runner_refuses_to_start_without_one(self, monkeypatch):
        with pytest.raises(SystemExit):
            agent_mod.main(["--server-url", "ws://127.0.0.1:1"])

    def test_the_hub_refuses_an_empty_token(self):
        with pytest.raises(ValueError):
            RunnerHub(token="")


# --- A4: readiness file ------------------------------------------------------


class TestReadyFile:
    def test_present_only_while_connected(self, make_hub, runners, tmp_path):
        ready = tmp_path / "ready"
        ready.write_text("stale")  # left by a previous process
        h = make_hub()
        r = RunnerThread("ws://127.0.0.1:1", "a", str(tmp_path / "a"), ready_file=str(ready))
        try:
            wait_for(lambda: not ready.exists())  # unreachable hub: not ready
        finally:
            r.stop()
        h.start()
        r = runners(h, "a", tmp_path / "a", ready_file=str(ready))
        wait_for(lambda: ready.exists())
        assert ready.read_text().strip() == "a"
        h.stop()
        wait_for(lambda: not ready.exists())


# --- A5: wss:// -------------------------------------------------------------


def _self_signed(tmp_path):
    if shutil.which("openssl") is None:
        pytest.skip("openssl not installed")
    cert, key = tmp_path / "hub.crt", tmp_path / "hub.key"
    out = subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=127.0.0.1",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-keyout",
            str(key),
            "-out",
            str(cert),
        ],
        capture_output=True,
        timeout=60,
    )
    if out.returncode != 0:
        pytest.skip(f"openssl could not make a certificate: {out.stderr!r}")
    return cert, key


class TestTls:
    def test_a_runner_connects_over_wss_with_the_configured_ca(
        self, make_hub, tmp_path, monkeypatch
    ):
        cert, key = _self_signed(tmp_path)
        monkeypatch.setenv(token_mod.TLS_CERT_ENV, str(cert))
        monkeypatch.setenv(token_mod.TLS_KEY_ENV, str(key))
        h = make_hub(ssl_context=token_mod.runner_hub_ssl_context())
        h.start()
        trusted = RunnerThread(
            f"wss://127.0.0.1:{h.port}", "a", str(tmp_path / "a"), ca_file=str(cert)
        )
        untrusted = RunnerThread(f"wss://127.0.0.1:{h.port}", "b", str(tmp_path / "b"))
        plain = RunnerThread(f"ws://127.0.0.1:{h.port}", "c", str(tmp_path / "c"))
        try:
            wait_for(lambda: "a" in h.connected_runners())
            time.sleep(1.0)
            assert h.connected_runners() == ["a"]  # unverified and plaintext refused
        finally:
            for r in (trusted, untrusted, plain):
                r.stop()

    def test_a_key_without_a_certificate_is_an_error(self, tmp_path, monkeypatch):
        monkeypatch.delenv(token_mod.TLS_CERT_ENV, raising=False)
        monkeypatch.setenv(token_mod.TLS_KEY_ENV, str(tmp_path / "k"))
        with pytest.raises(ValueError):
            token_mod.runner_hub_ssl_context()

    def test_no_tls_configured_means_plain_ws(self, monkeypatch):
        monkeypatch.delenv(token_mod.TLS_CERT_ENV, raising=False)
        monkeypatch.delenv(token_mod.TLS_KEY_ENV, raising=False)
        assert token_mod.runner_hub_ssl_context() is None


def test_module_constants_used_above_exist():
    assert hub_mod._UNOWNED_REPORTS_BEFORE_REAP == 2
