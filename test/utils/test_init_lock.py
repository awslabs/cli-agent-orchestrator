"""The per-terminal init lock (#1133): what it proves, and what it refuses to touch.

``flock`` belongs to an open file description, so a second open in this process
contends as another process would. The tests that need a real second process
(a killed creator, an inherited descriptor) are in
``test/services/test_stranded_kiro_sweep.py``.
"""

from __future__ import annotations

import os
import stat
import time
from pathlib import Path

import pytest

from cli_agent_orchestrator.utils import init_lock
from cli_agent_orchestrator.utils.init_lock import InitLockState

TID = "abcd1234"


@pytest.fixture(autouse=True)
def lock_dir(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "home" / "init-locks"
    path.parent.mkdir()
    monkeypatch.setattr(init_lock, "INIT_LOCK_DIR", path)
    yield path
    for terminal_id in list(init_lock._held):
        init_lock.release(terminal_id)


def _state(terminal_id: str = TID) -> InitLockState:
    state, lock = init_lock.try_take(terminal_id)
    assert (lock is not None) is (state is InitLockState.TAKEN)
    if lock is not None:
        lock.release()
    return state


def test_the_states_follow_the_creator(lock_dir):
    assert _state() is InitLockState.UNKNOWN, "no folder: nothing is known about any file"
    init_lock.prepare()
    assert _state() is InitLockState.MISSING
    init_lock.acquire(TID)
    assert _state() is InitLockState.HELD
    init_lock.release(TID)
    init_lock.release(TID)  # idempotent
    assert (lock_dir / f"{TID}.lock").exists(), "a plain release leaves the evidence"
    assert _state() is InitLockState.TAKEN


def test_a_taken_lock_excludes_a_second_taker():
    init_lock.acquire(TID)
    init_lock.release(TID)
    _, lock = init_lock.try_take(TID)
    assert _state() is InitLockState.HELD
    lock.release()
    lock.release()  # idempotent
    assert _state() is InitLockState.TAKEN


def test_release_with_remove_unlinks_the_file(lock_dir):
    init_lock.acquire(TID)
    init_lock.release(TID, remove=True)
    assert os.listdir(lock_dir) == []


def test_owner_only_permissions_whatever_the_umask(lock_dir):
    old = os.umask(0)
    try:
        init_lock.acquire(TID)
    finally:
        os.umask(old)
    assert stat.S_IMODE(lock_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE((lock_dir / f"{TID}.lock").stat().st_mode) == 0o600


def test_a_restrictive_umask_leaves_a_file_that_can_be_judged_later(lock_dir):
    init_lock.prepare()
    old = os.umask(0o277)
    try:
        init_lock.acquire(TID)
    finally:
        os.umask(old)
    assert stat.S_IMODE((lock_dir / f"{TID}.lock").stat().st_mode) == 0o600
    init_lock.release(TID)
    assert _state() is InitLockState.TAKEN


def test_a_lock_that_does_not_exclude_is_never_trusted(lock_dir, monkeypatch):
    init_lock.acquire(TID)
    monkeypatch.setattr(init_lock.fcntl, "flock", lambda fd, op: None)
    assert _state() is InitLockState.UNKNOWN, "held by a live creator, on a no-op flock"
    with pytest.raises(init_lock.InitLockUnprovenError, match="local file system"):
        init_lock.acquire("ffff0000")
    assert not init_lock.is_held_here("ffff0000")
    with pytest.raises(init_lock.InitLockUnprovenError):
        init_lock.prepare()


def test_prepare_leaves_an_empty_folder(lock_dir):
    init_lock.prepare()
    init_lock.prepare()
    assert os.listdir(lock_dir) == []
    assert stat.S_IMODE(lock_dir.stat().st_mode) == 0o700


def test_probe_leaves_the_lock_free_and_the_file_in_place(lock_dir):
    init_lock.acquire(TID)
    assert init_lock.probe(TID) is InitLockState.HELD
    init_lock.release(TID)
    assert init_lock.probe(TID) is InitLockState.TAKEN
    assert init_lock.probe(TID) is InitLockState.TAKEN
    assert os.listdir(lock_dir) == [f"{TID}.lock"]


def test_a_wide_directory_is_narrowed(lock_dir):
    lock_dir.mkdir()
    lock_dir.chmod(0o755)
    init_lock.acquire(TID)
    assert stat.S_IMODE(lock_dir.stat().st_mode) == 0o700


@pytest.mark.parametrize(
    "terminal_id",
    ["", "..", "../server", "a/b", "/etc/passwd", "a.b", "a\n", "a\0", "x" * 65, None],
)
def test_an_id_that_is_not_a_plain_token_never_becomes_a_path(lock_dir, terminal_id):
    with pytest.raises(ValueError):
        init_lock.acquire(terminal_id)
    assert not lock_dir.exists()
    assert _state(terminal_id) is InitLockState.UNKNOWN


def test_a_symlinked_file_is_not_followed(lock_dir, tmp_path):
    lock_dir.mkdir()
    victim = tmp_path / "victim"
    victim.write_text("keep")
    (lock_dir / f"{TID}.lock").symlink_to(victim)
    assert _state() is InitLockState.UNKNOWN
    with pytest.raises(OSError):
        init_lock.acquire(TID)
    assert victim.read_text() == "keep"


def test_a_symlinked_directory_is_not_followed(lock_dir, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / f"{TID}.lock").touch()
    lock_dir.symlink_to(elsewhere)
    assert _state() is InitLockState.UNKNOWN
    with pytest.raises(OSError):
        init_lock.acquire(TID)
    with pytest.raises(OSError):
        init_lock.prune(lambda _: True)
    assert os.listdir(elsewhere) == [f"{TID}.lock"]


def test_a_fifo_at_the_path_neither_hangs_nor_counts(lock_dir):
    lock_dir.mkdir()
    os.mkfifo(lock_dir / f"{TID}.lock")
    assert _state() is InitLockState.UNKNOWN


def test_a_file_removed_between_open_and_lock_is_not_a_lock(lock_dir, monkeypatch):
    real = init_lock.fcntl.flock

    def _flock(fd, op):
        (lock_dir / f"{TID}.lock").unlink()
        return real(fd, op)

    monkeypatch.setattr(init_lock.fcntl, "flock", _flock)
    with pytest.raises(OSError):
        init_lock.acquire(TID)


def test_prune_removes_only_old_free_settled_files(lock_dir):
    old = time.time() - init_lock.PRUNE_MIN_AGE_SECONDS - 60
    for terminal_id in ("settled1", "unsettled", "unreadable", "heldheld", "recent12"):
        init_lock.acquire(terminal_id)
        if terminal_id != "heldheld":
            init_lock.release(terminal_id)
        if terminal_id != "recent12":
            os.utime(lock_dir / f"{terminal_id}.lock", (old, old))
    (lock_dir / "notes.txt").touch()
    os.utime(lock_dir / "notes.txt", (old, old))

    def _settled(terminal_id):
        if terminal_id == "unreadable":
            raise RuntimeError("database is locked")
        return terminal_id != "unsettled"

    assert init_lock.prune(_settled) == 1
    assert sorted(os.listdir(lock_dir)) == [
        "heldheld.lock",
        "notes.txt",
        "recent12.lock",
        "unreadable.lock",
        "unsettled.lock",
    ]


def test_prune_without_a_directory_is_a_no_op():
    assert init_lock.prune(lambda _: True) == 0
