"""The startup sweep for Kiro rows whose creator died mid-check (#1133).

The race cases use a real SQLite file and a real second process that holds the
real ``flock``: the creator the server cannot see is ``cao schedule run``. That
process gets its own temporary ``CAO_HOME_DIR``.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import threading
import time
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from test.api.test_server_lock_lifespan import _patch_startup_side_effects
from test.services.test_kiro_agent_identity_launch import (  # noqa: F401 — fixtures
    _HEALTHY_SCREEN,
    _TID,
    _blocking_header_read,
    _failure,
    _refused,
    _row,
    _until,
    agent_dirs,
    kiro_create,
    pane,
)
from unittest.mock import AsyncMock, patch

import pytest

import cli_agent_orchestrator
from cli_agent_orchestrator.backends.base import TerminalCleanupOutcome, TerminalCleanupResult
from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.services import terminal_service
from cli_agent_orchestrator.utils import init_lock
from cli_agent_orchestrator.utils.init_lock import InitLockState

pytestmark = pytest.mark.usefixtures("isolated_memory_db")

# Absolute, so the peer imports the code under test from any working directory.
_SRC = str(Path(cli_agent_orchestrator.__file__).resolve().parents[1])

_PEER = r"""
import json, subprocess, sys, time
from pathlib import Path
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.utils import init_lock

engine = create_engine(f"sqlite:///{sys.argv[1]}", connect_args={"timeout": 30})
database.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
init_lock.INIT_LOCK_DIR = Path(sys.argv[2])

def create(tid):
    init_lock.acquire(tid)
    database.create_terminal(tid, "cao-session", "developer-abcd", "kiro_cli", "developer",
                             identity_verified=False)

def spawn():
    # close_fds=False: only close-on-exec keeps the lock out of the child.
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                            close_fds=False).pid

def claim_all(start, tids):
    while time.time() < start:
        pass
    return [t for t in tids if database.claim_stranded_kiro_terminal(t, {"kind": "peer"})]

def old_mark(tid):
    # The record as e40a70b9 wrote it: unconditional.
    with database.SessionLocal() as db:
        row = db.query(database.TerminalModel).filter_by(id=tid).first()
        row.identity_verified = True
        db.commit()
    return True

def create_and_verify(tids):
    lost = []
    for tid in tids:
        create(tid)
        time.sleep(0.01)
        if not database.mark_terminal_identity_verified(tid):
            lost.append(tid)
        init_lock.release(tid)
    return lost

calls = {"create": create, "spawn": spawn, "claim_all": claim_all,
         "create_and_verify": create_and_verify, "old_mark": old_mark,
         "mark": database.mark_terminal_identity_verified}
print("ready", flush=True)
for line in sys.stdin:
    name, args = json.loads(line)
    print(json.dumps(calls[name](*args)), flush=True)
"""


class _Peer:
    """Another CAO process on the same database and lock directory."""

    def __init__(self, tmp_path):
        self.proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                _PEER,
                str(tmp_path / "memory-metadata.db"),
                str(init_lock.INIT_LOCK_DIR),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            env=dict(os.environ, CAO_HOME_DIR=str(tmp_path / "peer-home"), PYTHONPATH=_SRC),
        )
        assert self.proc.stdout.readline() == "ready\n"

    def send(self, name, *args):
        self.proc.stdin.write(json.dumps([name, args]) + "\n")
        self.proc.stdin.flush()

    def result(self):
        return json.loads(self.proc.stdout.readline())

    def call(self, name, *args):
        self.send(name, *args)
        return self.result()

    def kill(self):
        self.proc.kill()
        self.proc.wait(timeout=10)
        self.proc.stdin.close()
        self.proc.stdout.close()


@pytest.fixture
def peer(tmp_path):
    process = _Peer(tmp_path)
    yield process
    if process.proc.poll() is None:
        process.kill()


def _sweep() -> bool:
    return asyncio.run(terminal_service.recover_stranded_kiro_identity_checks())


def _stranded(terminal_id=_TID, **kwargs):
    """What a creator that died mid-check leaves: a false row and a free lock file."""
    kwargs.setdefault("external_owner", False)
    init_lock.acquire(terminal_id)
    _row(terminal_id, identity_verified=False, **kwargs)
    init_lock.release(terminal_id)
    return terminal_id


def _meta(terminal_id=_TID):
    return terminal_service.get_terminal_metadata(terminal_id)


def _lock_file(terminal_id=_TID):
    return init_lock.INIT_LOCK_DIR / f"{terminal_id}.lock"


def _untouched(pane, terminal_id=_TID):  # noqa: F811
    assert _failure(terminal_id) is None
    assert _meta(terminal_id)["deferred_init_runtime_reclaimed"] is False
    pane.backend.cleanup_terminal_exact.assert_not_called()
    pane.backend.kill_window.assert_not_called()


def _reclaimed(pane, terminal_id=_TID):  # noqa: F811
    failure = _failure(terminal_id)
    assert failure["kind"] == "interrupted_init"
    assert failure["exception_type"] == "ServerRestart"
    assert failure["untrusted_runtime"] is True
    assert _meta(terminal_id)["deferred_init_runtime_reclaimed"] is True
    assert _meta(terminal_id)["identity_verified"] is False
    pane.backend.cleanup_terminal_exact.assert_called_once_with(
        terminal_id, "cao-session", "developer-abcd", close=True
    )
    pane.backend.kill_window.assert_not_called()


def _age(terminal_id=_TID):
    _set_last_active(terminal_id, datetime.now(timezone.utc) - timedelta(days=30))


def _set_last_active(terminal_id, when):
    with database.SessionLocal() as db:
        db.query(database.TerminalModel).filter_by(id=terminal_id).update({"last_active": when})
        db.commit()


class TestTheOutcome:
    def test_a_stranded_row_is_failed_closed_and_refused(self, pane):  # noqa: F811
        _stranded()

        assert _sweep() is True

        _reclaimed(pane)
        assert "(interrupted_init)" in str(_refused(_TID))
        assert not _lock_file().exists(), "a reclaimed row needs no lock file"

    def test_a_second_start_changes_nothing(self, pane):  # noqa: F811
        _stranded()
        _sweep()
        before = _meta()

        assert _sweep() is True

        assert _meta() == before
        _reclaimed(pane)

    def test_a_reclaimed_row_is_never_looked_at_again(self, pane):  # noqa: F811
        """Its lock file is gone, so once it is old only the listing keeps it out."""
        _stranded()
        _sweep()
        pane.backend.cleanup_terminal_exact.reset_mock()
        _age()

        assert _sweep() is True

        assert database.list_unverified_kiro_terminal_ids() == []
        pane.backend.cleanup_terminal_exact.assert_not_called()

    def test_a_failure_that_condemned_nothing_is_not_resumed(self, pane):  # noqa: F811
        _stranded()
        failure = {"phase": "deferred_init", "kind": "init_failed"}
        database.update_terminal_deferred_init_failure(_TID, failure)

        assert _sweep() is True

        assert _failure(_TID) == failure
        assert _meta()["deferred_init_runtime_reclaimed"] is False
        pane.backend.cleanup_terminal_exact.assert_not_called()

    def test_a_delivery_settled_without_a_failure_is_covered(self, pane):  # noqa: F811
        """The server died inside the initial-delivery sweep, between its two writes."""
        _stranded(initial_delivery={"state": "failed", "kind": "interrupted"})
        _sweep()
        _reclaimed(pane)

    @pytest.mark.parametrize(
        "row",
        [
            {"identity_verified": True},
            {"identity_verified": None},
            {"identity_verified": None, "provider": "claude_code"},
            {"identity_verified": False, "external_owner": True},
            {"identity_verified": False, "initial_delivery": {"state": "pending"}},
        ],
        ids=["verified", "legacy", "other-provider", "external-owner", "pending-delivery"],
    )
    def test_rows_that_are_not_stranded_are_left_alone(self, pane, row):  # noqa: F811
        row.setdefault("external_owner", False)
        init_lock.acquire(_TID)
        _row(**row)
        init_lock.release(_TID)

        assert _sweep() is True

        _untouched(pane)

    def test_a_row_this_process_is_checking_is_left_alone(self, pane):  # noqa: F811
        _stranded()
        terminal_service._mark_identity_check_in_flight(_TID)
        try:
            _sweep()
        finally:
            terminal_service._clear_identity_check_in_flight(_TID)
        _untouched(pane)

    def test_one_bad_row_is_reported_and_does_not_stop_the_rest(self, pane):  # noqa: F811
        _stranded("aaaaaaaa")
        _stranded()
        real = terminal_service.claim_stranded_kiro_terminal

        def _claim(terminal_id, failure):
            if terminal_id == "aaaaaaaa":
                raise RuntimeError("database is locked")
            return real(terminal_id, failure)

        with patch.object(terminal_service, "claim_stranded_kiro_terminal", _claim):
            assert _sweep() is False

        assert _failure("aaaaaaaa") is None
        _reclaimed(pane)

    def test_a_failed_listing_is_reported(self, pane):  # noqa: F811
        with patch.object(
            terminal_service, "list_unverified_kiro_terminal_ids", side_effect=RuntimeError
        ):
            assert _sweep() is False


class TestAnotherProcessIsTheCreator:
    def test_a_live_creator_is_left_alone_and_a_killed_one_is_not(
        self, pane, peer, caplog  # noqa: F811
    ):
        peer.call("create", _TID)
        caplog.set_level("INFO")

        assert _sweep() is True
        _untouched(pane)
        assert "init lock is held" in caplog.text

        peer.kill()  # SIGKILL: no cleanup code runs in the creator
        assert peer.proc.returncode == -signal.SIGKILL
        assert _sweep() is True
        _reclaimed(pane)

    def test_an_old_row_with_a_live_creator_is_still_left_alone(self, pane, peer):  # noqa: F811
        """The lock decides, not the age: a suspended CLI can be arbitrarily slow."""
        peer.call("create", _TID)
        _age()
        _sweep()
        _untouched(pane)

    def test_a_child_that_outlives_the_creator_does_not_keep_the_lock(
        self, pane, peer  # noqa: F811
    ):
        """The tmux server a create can start lives on after the creator."""
        peer.call("create", _TID)
        child = peer.call("spawn")
        try:
            peer.kill()
            os.kill(child, 0)  # still alive
            _sweep()
            _reclaimed(pane)
        finally:
            os.kill(child, signal.SIGKILL)

    def test_a_late_verify_after_the_claim_fails(self, pane, peer):  # noqa: F811
        _stranded()
        _sweep()

        assert peer.call("mark", _TID) is False

        _reclaimed(pane)
        _refused(_TID)

    def test_an_older_creators_late_verify_does_not_open_the_input(self, pane, peer):  # noqa: F811
        """It took no lock, outlived the age rule, and its record is unconditional."""
        _row(identity_verified=False, external_owner=False)
        _set_last_active(_TID, datetime.now(timezone.utc) - timedelta(minutes=61))
        _sweep()

        assert peer.call("old_mark", _TID) is True

        assert _meta()["identity_verified"] is True
        _refused(_TID)

    def test_a_verify_between_the_look_and_the_claim_wins(self, pane, peer):  # noqa: F811
        """The creator passes its check and exits after the sweep has read the row."""
        _stranded()
        real = init_lock.try_take

        def _take(terminal_id):
            assert peer.call("mark", terminal_id) is True
            return real(terminal_id)

        with patch.object(init_lock, "try_take", _take):
            assert _sweep() is True

        assert _meta()["identity_verified"] is True
        _untouched(pane)

    def test_two_processes_claiming_the_same_rows_split_them(
        self, isolated_memory_db, tmp_path, peer
    ):
        terminal_ids = [f"{i:08x}" for i in range(150)]
        for terminal_id in terminal_ids:
            _row(terminal_id, identity_verified=False, external_owner=False)
        other = _Peer(tmp_path)
        try:
            start = time.time() + 0.5
            for process in (peer, other):
                process.send("claim_all", start, terminal_ids)
            first, second = peer.result(), other.result()
        finally:
            other.kill()

        assert sorted(first + second) == terminal_ids

    def test_creates_racing_the_sweep_are_never_reclaimed(self, pane, peer):  # noqa: F811
        terminal_ids = [f"{i:08x}" for i in range(60)]
        looked_at = []
        real = init_lock.try_take

        def _take(terminal_id):
            looked_at.append(terminal_id)
            return real(terminal_id)

        peer.send("create_and_verify", terminal_ids)
        deadline = time.monotonic() + 20
        with patch.object(init_lock, "try_take", _take):
            while (
                _meta(terminal_ids[-1]) is None or not _meta(terminal_ids[-1])["identity_verified"]
            ):
                assert time.monotonic() < deadline
                assert _sweep() is True

        assert peer.result() == [], "a create lost its row to the sweep"
        assert looked_at, "the sweep never met a create in progress"
        assert all(_failure(terminal_id) is None for terminal_id in terminal_ids)
        pane.backend.cleanup_terminal_exact.assert_not_called()


class TestNoProofNoClaim:
    def test_an_unreadable_lock_leaves_the_row(self, pane, caplog):  # noqa: F811
        _stranded()
        _lock_file().unlink()
        _lock_file().mkdir()
        _age()
        caplog.set_level("INFO")
        _sweep()
        _untouched(pane)
        assert "init lock is unknown" in caplog.text

    def test_a_flock_that_does_not_exclude_reclaims_nothing(
        self, pane, peer, monkeypatch, caplog  # noqa: F811
    ):
        peer.call("create", _TID)
        _row("aaaaaaaa", identity_verified=False, external_owner=False)  # no lock file
        _age("aaaaaaaa")
        monkeypatch.setattr(init_lock.fcntl, "flock", lambda fd, op: None)
        caplog.set_level("WARNING")

        assert _sweep() is True

        _untouched(pane)
        _untouched(pane, "aaaaaaaa")
        [warning] = [r.getMessage() for r in caplog.records if "init lock" in r.getMessage()]
        assert "Left 2 unverified Kiro terminal(s) alone" in warning

    def test_an_unusable_lock_folder_is_not_reported_without_rows(self, pane, caplog):  # noqa: F811
        init_lock.INIT_LOCK_DIR.write_text("")
        assert _sweep() is True
        assert "init lock" not in caplog.text

    @pytest.mark.parametrize("folder", ["file", "symlink", "uncreatable"])
    def test_an_unusable_lock_folder_reclaims_not_even_an_old_row(
        self, pane, folder, tmp_path, monkeypatch, caplog  # noqa: F811
    ):
        _row(identity_verified=False, external_owner=False)
        _age()
        if folder == "file":
            init_lock.INIT_LOCK_DIR.write_text("")
        elif folder == "symlink":
            (tmp_path / "elsewhere").mkdir()
            init_lock.INIT_LOCK_DIR.symlink_to(tmp_path / "elsewhere")
        else:
            (tmp_path / "blocker").write_text("")
            monkeypatch.setattr(init_lock, "INIT_LOCK_DIR", tmp_path / "blocker" / "init-locks")

        assert _sweep() is True

        _untouched(pane)
        assert "init locks do not work here" in caplog.text

    @pytest.mark.parametrize(
        ("age", "claimed"),
        [
            (timedelta(minutes=59), False),
            (timedelta(minutes=61), True),
            (timedelta(days=-1), False),
            (None, False),
        ],
        ids=["recent", "old", "future", "no-time"],
    )
    def test_without_a_lock_file_the_age_decides(self, pane, age, claimed):  # noqa: F811
        _row(identity_verified=False, external_owner=False)
        _set_last_active(_TID, None if age is None else datetime.now(timezone.utc) - age)
        _sweep()
        (_reclaimed if claimed else _untouched)(pane)

    def test_a_long_init_timeout_raises_the_age(self, pane):  # noqa: F811
        _row(identity_verified=False, external_owner=False)
        _set_last_active(_TID, datetime.now(timezone.utc) - timedelta(minutes=61))
        with patch.object(terminal_service, "resolve_init_timeout", return_value=600):
            _sweep()
        _untouched(pane)


class TestAReclaimThatDidNotFinish:
    def test_a_restart_between_the_claim_and_the_close(self, pane):  # noqa: F811
        _stranded()
        with patch.object(
            terminal_service, "_reclaim_deferred_failure_runtime", side_effect=KeyboardInterrupt
        ):
            with pytest.raises(KeyboardInterrupt):
                terminal_service._recover_stranded_kiro_identity_check(_TID)
        claimed = _failure(_TID)
        assert claimed["kind"] == "interrupted_init"
        assert _meta()["deferred_init_runtime_reclaimed"] is False

        _sweep()

        _reclaimed(pane)
        assert _failure(_TID) == claimed

    def test_an_unconfirmed_close_is_retried_at_the_next_start(self, pane):  # noqa: F811
        _stranded()
        closed = pane.backend.cleanup_terminal_exact.return_value
        pane.backend.cleanup_terminal_exact.return_value = TerminalCleanupResult(
            TerminalCleanupOutcome.UNKNOWN, "tmux did not answer"
        )
        _sweep()
        assert _meta()["deferred_init_runtime_reclaimed"] is False
        assert _lock_file().exists()
        _refused(_TID)

        pane.backend.cleanup_terminal_exact.reset_mock()
        pane.backend.cleanup_terminal_exact.return_value = closed
        _sweep()
        _reclaimed(pane)

    @pytest.mark.parametrize(("minutes", "closed"), [(59, False), (61, True)])
    def test_a_condemned_row_without_a_lock_file_is_closed_once_it_is_old(
        self, pane, minutes, closed  # noqa: F811
    ):
        """What a version before the lock leaves when its close did not finish."""
        failure = {"kind": "provider_init_error", "untrusted_runtime": True}
        _row(identity_verified=False)
        database.update_terminal_deferred_init_failure(_TID, failure)
        _set_last_active(_TID, datetime.now(timezone.utc) - timedelta(minutes=minutes))
        assert not _lock_file().exists()

        assert _sweep() is True

        assert pane.backend.cleanup_terminal_exact.call_count == int(closed)
        assert _meta()["deferred_init_runtime_reclaimed"] is closed
        assert _failure(_TID) == failure, "the first failure is kept"

    def test_a_failure_with_a_live_lock_holder_is_not_closed(self, pane, peer):  # noqa: F811
        peer.call("create", _TID)
        database.update_terminal_deferred_init_failure(
            _TID, {"kind": "interrupted_init", "untrusted_runtime": True}
        )
        _sweep()
        pane.backend.cleanup_terminal_exact.assert_not_called()


class TestTheConditionalRecord:
    def test_it_is_refused_on_a_failed_row_and_repeatable_on_a_verified_one(self):
        _row(identity_verified=False)
        database.update_terminal_deferred_init_failure(_TID, {"kind": "x"})
        assert database.mark_terminal_identity_verified(_TID) is False
        assert _meta()["identity_verified"] is False

        database.update_terminal_deferred_init_failure(_TID, None)
        assert database.mark_terminal_identity_verified(_TID) is True
        database.update_terminal_deferred_init_failure(_TID, {"kind": "x"})
        assert database.mark_terminal_identity_verified(_TID) is True

    def test_it_is_one_statement(self, isolated_memory_db):
        """A read followed by a write would leave a gap for the sweep's claim."""
        from sqlalchemy import event

        _row(identity_verified=False)
        statements = []
        event.listen(
            isolated_memory_db,
            "before_cursor_execute",
            lambda conn, cur, sql, *rest: statements.append(sql.split()[0]),
        )
        database.mark_terminal_identity_verified(_TID)
        database.claim_stranded_kiro_terminal(_TID, {"kind": "x"})
        assert statements == ["UPDATE", "UPDATE"]


class TestTheCreateHoldsTheLock:
    def test_from_before_the_window_until_the_check_passed(self, kiro_create, pane):  # noqa: F811
        seen = {}

        def _probe(name, wrapped=None):
            def _call(*args, **kwargs):
                state, lock = init_lock.try_take(_TID)
                if lock:
                    lock.release()
                seen[name] = state
                return wrapped(*args, **kwargs) if wrapped else None

            return _call

        pane.backend.get_history.return_value = _HEALTHY_SCREEN
        pane.backend.create_session.side_effect = _probe("window")
        with (
            patch.object(
                terminal_service,
                "db_create_terminal",
                _probe("row", terminal_service.db_create_terminal),
            ),
            patch.object(
                terminal_service,
                "mark_terminal_identity_verified",
                _probe("record", terminal_service.mark_terminal_identity_verified),
            ),
        ):
            asyncio.run(kiro_create.create())

        assert seen == dict.fromkeys(("window", "row", "record"), InitLockState.HELD)
        assert not _lock_file().exists(), "a verified terminal needs no lock file"

    @pytest.mark.asyncio
    async def test_a_sweep_during_a_real_create_leaves_it_to_finish(
        self, kiro_create, pane  # noqa: F811
    ):
        """The in-flight set is hidden, as it is from any other process."""
        reached, release = _blocking_header_read(pane.backend)
        create = asyncio.ensure_future(kiro_create.create())
        try:
            await _until(reached.is_set)
            with patch.object(terminal_service, "_is_identity_check_in_flight", return_value=False):
                assert await terminal_service.recover_stranded_kiro_identity_checks() is True
            _untouched(pane)
        finally:
            release.set()
        await create
        assert _meta()["identity_verified"] is True

    @pytest.mark.asyncio
    async def test_a_cancelled_create_leaves_a_row_the_next_start_reclaims(
        self, kiro_create, pane  # noqa: F811
    ):
        reached, release = _blocking_header_read(pane.backend)
        try:
            create = asyncio.ensure_future(kiro_create.create())
            await _until(reached.is_set)
            create.cancel()
            with pytest.raises(asyncio.CancelledError):
                await create
        finally:
            release.set()
        assert _lock_file().exists()

        await terminal_service.recover_stranded_kiro_identity_checks()

        failure = _failure(_TID)
        assert failure["kind"] == "interrupted_init"
        assert _meta()["deferred_init_runtime_reclaimed"] is True

    def test_a_failed_create_removes_its_file_with_its_row(self, kiro_create, pane):  # noqa: F811
        pane.backend.create_session.side_effect = RuntimeError("no tmux")
        with pytest.raises(RuntimeError, match="no tmux"):
            asyncio.run(kiro_create.create())
        assert _meta() is None
        assert not _lock_file().exists()

    def test_a_lock_error_fails_the_create_before_any_window(self, kiro_create, pane):  # noqa: F811
        init_lock.INIT_LOCK_DIR.write_text("not a directory")
        with pytest.raises(OSError):
            asyncio.run(kiro_create.create())
        pane.backend.create_session.assert_not_called()
        assert _meta() is None

    def test_a_lock_that_does_not_exclude_fails_the_create_before_any_window(
        self, kiro_create, pane, monkeypatch  # noqa: F811
    ):
        monkeypatch.setattr(init_lock.fcntl, "flock", lambda fd, op: None)
        with pytest.raises(init_lock.InitLockUnprovenError):
            asyncio.run(kiro_create.create())
        pane.backend.create_session.assert_not_called()
        assert _meta() is None

    def test_a_sweep_during_a_rollback_cannot_claim(self, kiro_create, pane):  # noqa: F811
        """The pane shows the fallback agent, so the create fails and is undone."""
        seen = []

        def _sweep_first(wrapped):
            def _call(*args, **kwargs):
                assert not terminal_service._is_identity_check_in_flight(_TID)
                terminal_service._recover_stranded_kiro_identity_check(_TID)
                seen.append((init_lock.probe(_TID), _failure(_TID)))
                return wrapped(*args, **kwargs)

            return _call

        with (
            patch.object(
                terminal_service.fifo_manager, "stop_reader", _sweep_first(lambda _: True)
            ),
            patch.object(
                terminal_service,
                "db_delete_terminal",
                _sweep_first(terminal_service.db_delete_terminal),
            ),
            pytest.raises(terminal_service.KiroAgentIdentityError),
        ):
            asyncio.run(kiro_create.create())

        assert seen == [(InitLockState.HELD, None)] * 2
        assert _meta() is None
        assert os.listdir(init_lock.INIT_LOCK_DIR) == []

    @pytest.mark.parametrize("worker", ["succeeds", "fails-at-the-window", "fails-at-the-row"])
    @pytest.mark.asyncio
    async def test_a_create_cancelled_while_it_builds_leaves_no_file(
        self, kiro_create, pane, worker  # noqa: F811
    ):
        building, go_on = threading.Event(), threading.Event()

        def _create_session(*args, **kwargs):
            building.set()
            assert go_on.wait(10)
            if worker == "fails-at-the-window":
                raise RuntimeError("no tmux")

        pane.backend.create_session.side_effect = _create_session
        with ExitStack() as stack:
            if worker == "fails-at-the-row":
                stack.enter_context(
                    patch.object(terminal_service, "db_create_terminal", side_effect=RuntimeError)
                )
            create = asyncio.ensure_future(kiro_create.create())
            await _until(building.is_set)
            create.cancel()
            await asyncio.sleep(0.05)
            assert init_lock.probe(_TID) is InitLockState.HELD, "the worker is still building"
            go_on.set()
            with pytest.raises(asyncio.CancelledError):
                await create

        assert _meta() is None
        assert not init_lock.is_held_here(_TID)
        assert os.listdir(init_lock.INIT_LOCK_DIR) == []

    @pytest.mark.parametrize("worker", ["succeeds", "fails-at-the-window"])
    @pytest.mark.asyncio
    async def test_a_create_cancelled_twice_keeps_it_while_its_worker_builds(
        self, kiro_create, pane, worker  # noqa: F811
    ):
        """The second cancel returns the call to its caller before the thread is done."""
        building, go_on = threading.Event(), threading.Event()

        def _create_session(*args, **kwargs):
            building.set()
            assert go_on.wait(20)
            if worker == "fails-at-the-window":
                raise RuntimeError("no tmux")

        pane.backend.create_session.side_effect = _create_session
        try:
            create = asyncio.ensure_future(kiro_create.create())
            await _until(building.is_set)
            create.cancel()
            await asyncio.sleep(0.05)
            create.cancel()
            with pytest.raises(asyncio.CancelledError):
                await create
            assert init_lock.is_held_here(_TID)
            assert init_lock.probe(_TID) is InitLockState.HELD
        finally:
            go_on.set()
        await _until(lambda: not init_lock.is_held_here(_TID))
        await _until(lambda: os.listdir(init_lock.INIT_LOCK_DIR) == [])
        assert _meta() is None

    @pytest.mark.parametrize("cao_owned", [False, True], ids=["row-kept", "row-deleted"])
    @pytest.mark.asyncio
    async def test_a_deferred_create_that_fails_its_check_frees_it(
        self, kiro_create, pane, cao_owned  # noqa: F811
    ):
        """The pane shows the fallback agent. A row that CAO owns goes with the failure."""
        with patch.object(
            terminal_service, "_deferred_failure_delete_from_creation", return_value=cao_owned
        ):
            await kiro_create.create(defer_init=True)
        assert init_lock.is_held_here(_TID)

        await _until(lambda: not init_lock.is_held_here(_TID))

        if cao_owned:
            await _until(lambda: os.listdir(init_lock.INIT_LOCK_DIR) == [])
            assert _meta() is None
        else:
            assert _failure(_TID)["untrusted_runtime"] is True
            assert init_lock.probe(_TID) is InitLockState.TAKEN

    @pytest.mark.parametrize("how", ["sync-cancelled", "deferred-failed"])
    @pytest.mark.asyncio
    async def test_it_is_given_up_off_the_event_loop(self, kiro_create, pane, how):  # noqa: F811
        """Giving it up reads the database and can remove a file."""
        threads = []
        real = terminal_service._settle_init_lock

        def _settle(terminal_id):
            threads.append(threading.current_thread())
            real(terminal_id)

        with patch.object(terminal_service, "_settle_init_lock", _settle):
            if how == "sync-cancelled":
                reached, release = _blocking_header_read(pane.backend)
                try:
                    create = asyncio.ensure_future(kiro_create.create())
                    await _until(reached.is_set)
                    create.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await create
                finally:
                    release.set()
                assert not init_lock.is_held_here(_TID), "given up before the call ends"
            else:
                await kiro_create.create(defer_init=True)
                await _until(lambda: not init_lock.is_held_here(_TID))
        assert threads and threading.current_thread() not in threads

    @pytest.mark.asyncio
    async def test_a_deferred_create_holds_it_until_its_task_ends(
        self, kiro_create, pane  # noqa: F811
    ):
        reached, release = _blocking_header_read(pane.backend)
        try:
            await kiro_create.create(defer_init=True)
            await _until(reached.is_set)
            assert init_lock.probe(_TID) is InitLockState.HELD
        finally:
            release.set()
        await _until(lambda: _meta()["identity_verified"] is True)
        await _until(lambda: not init_lock.is_held_here(_TID))
        assert os.listdir(init_lock.INIT_LOCK_DIR) == []


class TestReattachLeavesALiveCreatorsPipe:
    @pytest.fixture
    def attach(self, pane):  # noqa: F811
        pane.backend.cleanup_terminal_exact.return_value = TerminalCleanupResult(
            TerminalCleanupOutcome.STILL_PRESENT, "the window is there"
        )
        with (
            patch.object(terminal_service, "attach_output_pipeline") as attach,
            patch.object(terminal_service.status_monitor, "seed_from_viewport"),
        ):
            yield attach

    def test_a_held_lock_skips_the_row_and_a_free_one_does_not(self, attach, peer):
        peer.call("create", _TID)
        assert terminal_service.reattach_surviving_terminals() == 0
        attach.assert_not_called()
        with pytest.raises(terminal_service.TerminalReattachError, match="init lock is held"):
            terminal_service.reattach_terminal(_TID)

        peer.kill()
        assert terminal_service.reattach_surviving_terminals() == 1
        attach.assert_called_once()
        assert _lock_file().exists(), "looking must not remove the evidence"

    def test_an_unreadable_lock_skips_the_row(self, attach):
        _stranded()
        _lock_file().unlink()
        _lock_file().mkdir()
        assert terminal_service.reattach_surviving_terminals() == 0
        attach.assert_not_called()

    def test_a_verified_row_is_attached_whatever_its_lock(self, attach):
        init_lock.acquire(_TID)
        _row(identity_verified=True, external_owner=False)
        try:
            assert terminal_service.reattach_surviving_terminals() == 1
        finally:
            init_lock.release(_TID)


def test_prune_judges_files_by_their_row(pane):  # noqa: F811
    old = time.time() - init_lock.PRUNE_MIN_AGE_SECONDS - 60
    _stranded("aaaaaaaa", external_owner=True)  # still unverified: another sweep's row
    init_lock.acquire("bbbbbbbb")
    _row("bbbbbbbb", identity_verified=True)
    init_lock.release("bbbbbbbb")
    init_lock.acquire("cccccccc")  # no row
    init_lock.release("cccccccc")
    for terminal_id in ("aaaaaaaa", "bbbbbbbb", "cccccccc"):
        os.utime(_lock_file(terminal_id), (old, old))

    _sweep()

    assert os.listdir(init_lock.INIT_LOCK_DIR) == ["aaaaaaaa.lock"]


@pytest.mark.asyncio
async def test_startup_runs_the_sweep_after_the_other_two_and_before_reattach():
    from cli_agent_orchestrator.api.main import app, lifespan

    order = []

    def _async(name):
        return AsyncMock(side_effect=lambda *a, **k: order.append(name) or True)

    names = (
        "recover_interrupted_deferred_init_external_owners",
        "recover_interrupted_initial_deliveries",
        "recover_stranded_kiro_identity_checks",
    )
    with ExitStack() as stack:
        _patch_startup_side_effects(stack)
        for name in names:
            stack.enter_context(patch.object(terminal_service, name, _async(name)))
        stack.enter_context(
            patch.object(
                terminal_service,
                "reattach_surviving_terminals",
                side_effect=lambda: order.append("reattach") or 0,
            )
        )
        async with lifespan(app):
            pass
    assert order == [*names, "reattach"]
