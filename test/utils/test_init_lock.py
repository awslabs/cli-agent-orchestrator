"""The per-terminal init lock (#1133): what it proves, and what it refuses to touch.

``flock`` belongs to an open file description, so a second open in this process
contends as another process would. The self-test uses a real child process. The other
tests that need one (a killed creator, an inherited descriptor) are in
``test/services/test_stranded_kiro_sweep.py``.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import threading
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


def test_removal_spares_a_file_that_replaced_the_locked_one(lock_dir):
    """The new file is another process's lock: removing it would free its terminal."""
    path = lock_dir / f"{TID}.lock"
    init_lock.acquire(TID)
    path.unlink()
    other = init_lock._open_and_lock(path.name, create=True)
    try:
        init_lock.release(TID, remove=True)
        assert os.path.samestat(os.fstat(other), path.stat())
        assert _state() is InitLockState.HELD
    finally:
        os.close(other)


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
    """This process locks nothing, so the real child gets the lock, as on such a mount."""
    init_lock.acquire(TID)
    init_lock._proven.clear()  # as in another process,
    init_lock._locked_here.clear()  # which does not hold the lock
    monkeypatch.setattr(init_lock.fcntl, "flock", lambda fd, op: None)
    assert _state() is InitLockState.UNKNOWN, "held by a live creator, on a no-op flock"
    for _ in range(2):  # tested, then remembered
        with pytest.raises(init_lock.InitLockUnprovenError, match="a second process could lock"):
            init_lock.acquire("ffff0000")
    assert not init_lock.is_held_here("ffff0000")
    with pytest.raises(init_lock.InitLockUnprovenError):
        init_lock.prepare()
    assert os.listdir(lock_dir) == [f"{TID}.lock"], "nothing is left of what failed"


def _says(code: int, word: str) -> str:
    return f"import sys; print({word!r}); sys.exit({code})"


@pytest.mark.parametrize(
    ("child", "message"),
    [
        ("import sys; sys.exit('no fcntl here')", "ended with code 1 and no answer: no fcntl here"),
        (
            "import sys; sys.exit('Fatal: no encodings\\n\\n  <no Python frame>')",
            "no answer: Fatal: no encodings: <no Python frame>",
        ),
        ("", "ended with code 0 and no answer"),
        (_says(10, ""), "ended with code 10 and no answer"),
        (_says(0, "cao-init-lock: refused"), "ended with code 0 and no answer"),
        (_says(11, "cao-init-lock: refused"), "ended with code 11 and no answer"),
        ("import time; time.sleep(60)", "gave no answer in 0.2 s"),
    ],
    ids=["fails", "two-lines", "says-nothing", "code-only", "word-only", "mixed", "hangs"],
)
def test_a_self_test_without_an_answer_proves_nothing(lock_dir, monkeypatch, child, message):
    monkeypatch.setattr(init_lock, "_SELF_TEST_CHILD", child)
    if "sleep" in child:
        monkeypatch.setattr(init_lock, "_SELF_TEST_TIMEOUT_SECONDS", 0.2)
    _fails_untested(lock_dir, message)


@pytest.mark.parametrize(
    ("interpreter", "message"),
    [
        (None, "does not know the path of its own interpreter"),
        ("", "does not know the path of its own interpreter"),
        ("/nonexistent/python", "/nonexistent/python could not be started: .*No such file"),
    ],
)
def test_an_interpreter_that_cannot_start_proves_nothing(
    lock_dir, monkeypatch, interpreter, message
):
    monkeypatch.setattr(init_lock.sys, "executable", interpreter)
    _fails_untested(lock_dir, message)


def test_a_process_limit_proves_nothing(lock_dir, monkeypatch):
    """No second descriptor in this process stands in for the child, though it would be refused."""

    def _no_more(*args, **kwargs):
        raise BlockingIOError(11, "Resource temporarily unavailable")

    monkeypatch.setattr(init_lock.subprocess, "run", _no_more)
    _fails_untested(lock_dir, "could not be started: .*temporarily unavailable")


def _fails_untested(lock_dir, message):
    """Every entry point fails as documented, says what to do, and leaves nothing."""
    for take in (init_lock.prepare, lambda: init_lock.acquire(TID)):
        init_lock._failed.clear()
        with pytest.raises(init_lock.InitLockUnprovenError, match=message) as error:
            take()
        assert "Check that this user can run that interpreter" in str(error.value)
    init_lock._failed.clear()
    assert _state() is InitLockState.UNKNOWN
    assert not init_lock.is_held_here(TID)
    assert not init_lock._locked_here
    assert os.listdir(lock_dir) == []


def test_the_child_starts_where_the_interpreter_needs_pythonhome(lock_dir, monkeypatch):
    """The child gets the environment that this process was started with."""
    seen = lock_dir.parent / "seen"
    monkeypatch.setenv("PYTHONHOME", sys.base_prefix)
    monkeypatch.setattr(
        init_lock,
        "_SELF_TEST_CHILD",
        "import sys\n"
        f"open({str(seen)!r}, 'w').write(str(sys.flags.ignore_environment))\n"
        + init_lock._SELF_TEST_CHILD,
    )
    init_lock.prepare()
    assert seen.read_text() == "0", "PYTHONHOME is ignored"


def test_creates_that_wait_for_a_hung_child_fail_with_it(lock_dir, monkeypatch):
    children = _count_children(monkeypatch)
    monkeypatch.setattr(init_lock, "_SELF_TEST_CHILD", "import time; time.sleep(60)")
    monkeypatch.setattr(init_lock, "_SELF_TEST_TIMEOUT_SECONDS", 0.5)
    errors = []

    def _create(terminal_id):
        try:
            init_lock.acquire(terminal_id)
        except init_lock.InitLockUnprovenError as exc:
            errors.append(str(exc))

    creates = [threading.Thread(target=_create, args=(f"create{n}",)) for n in range(4)]
    for create in creates:
        create.start()
    for create in creates:
        create.join(timeout=30)
    assert len(errors) == 4 and len(set(errors)) == 1
    assert "gave no answer" in errors[0]
    assert len(children) == 1, "one hung child, not one after another"


def test_a_failure_is_forgotten_after_a_while_and_is_never_proof(lock_dir, monkeypatch):
    with monkeypatch.context() as broken:
        broken.setattr(init_lock, "_SELF_TEST_CHILD", "")
        with pytest.raises(init_lock.InitLockUnprovenError):
            init_lock.acquire(TID)
    with pytest.raises(init_lock.InitLockUnprovenError, match="tests again after 30 s"):
        init_lock.acquire(TID)
    assert not init_lock._proven
    [(folder, (retry_at, reason))] = init_lock._failed.items()
    assert 0 < retry_at - time.monotonic() <= init_lock._SELF_TEST_RETRY_SECONDS
    init_lock._failed[folder] = (time.monotonic() - 1, reason)
    init_lock.acquire(TID)
    assert init_lock.is_held_here(TID)


def _count_children(monkeypatch) -> list:
    children = []
    real = subprocess.run
    monkeypatch.setattr(
        init_lock.subprocess, "run", lambda *a, **k: children.append(a) or real(*a, **k)
    )
    return children


def test_the_child_runs_once_per_folder(lock_dir, monkeypatch):
    children = _count_children(monkeypatch)
    init_lock.prepare()
    for terminal_id in (TID, "ffff0000"):
        init_lock.acquire(terminal_id)
        init_lock.release(terminal_id)
        assert _state(terminal_id) is InitLockState.TAKEN
    assert len(children) == 1
    monkeypatch.setattr(init_lock, "INIT_LOCK_DIR", lock_dir.with_name("other"))
    init_lock.acquire(TID)
    assert len(children) == 2, "another folder can be on another mount"


def test_prepare_leaves_an_empty_folder(lock_dir):
    init_lock.prepare()
    init_lock.prepare()
    assert os.listdir(lock_dir) == []
    assert stat.S_IMODE(lock_dir.stat().st_mode) == 0o700


def test_self_tests_in_two_processes_at_once_do_not_fail_each_other(lock_dir):
    script = (
        "import sys; from pathlib import Path; from cli_agent_orchestrator.utils import init_lock\n"
        "init_lock.INIT_LOCK_DIR = Path(sys.argv[1])\n"
        "print('ready', flush=True); sys.stdin.readline()\n"
        "for _ in range(40): init_lock._proven.clear(); init_lock.prepare()\n"
    )
    source = str(Path(init_lock.__file__).resolve().parents[2])
    env = dict(os.environ, CAO_HOME_DIR=str(lock_dir.parent), PYTHONPATH=source)
    peers = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(lock_dir)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        for _ in range(2)
    ]
    try:
        for peer in peers:
            assert peer.stdout.readline() == "ready\n"
        for peer in peers:
            peer.stdin.write("go\n")
            peer.stdin.flush()
        for peer in peers:
            _, errors = peer.communicate(timeout=60)
            assert peer.returncode == 0, errors
    finally:
        for peer in peers:
            if peer.poll() is None:
                peer.kill()
                peer.communicate()
    assert os.listdir(lock_dir) == []


def test_a_failed_self_test_leaves_no_file(lock_dir, monkeypatch):
    monkeypatch.setattr(init_lock.fcntl, "flock", lambda fd, op: None)
    with pytest.raises(init_lock.InitLockUnprovenError):
        init_lock.prepare()
    assert os.listdir(lock_dir) == []


def test_prune_removes_old_self_test_files_only(lock_dir):
    init_lock.prepare()
    old = time.time() - init_lock.PRUNE_MIN_AGE_SECONDS - 60
    for name in (".self-test.1.old", ".self-test.2.new"):
        (lock_dir / name).touch()
    os.utime(lock_dir / ".self-test.1.old", (old, old))
    assert init_lock.prune(lambda _: pytest.fail("a self-test is not a terminal")) == 1
    assert os.listdir(lock_dir) == [".self-test.2.new"]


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
    init_lock.prepare()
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


@pytest.fixture
def per_process_locks(lock_dir, monkeypatch):
    """A file system whose locks belong to the process, as ``lockf`` locks do.

    A second descriptor in this process is not refused, and closing it drops the lock.
    """
    monkeypatch.setattr(init_lock.fcntl, "flock", init_lock.fcntl.lockf)
    monkeypatch.setattr(
        init_lock, "_SELF_TEST_CHILD", init_lock._SELF_TEST_CHILD.replace(".flock(", ".lockf(")
    )


def _another_process_gets(path: Path) -> bool:
    code = "import fcntl, sys; fcntl.lockf(open(sys.argv[1], 'r+'), fcntl.LOCK_EX | fcntl.LOCK_NB)"
    child = subprocess.run([sys.executable, "-c", code, str(path)], capture_output=True)
    assert child.returncode == 0 or b"BlockingIOError" in child.stderr, child.stderr
    return child.returncode == 0


@pytest.mark.usefixtures("per_process_locks")
def test_looking_at_an_own_lock_neither_takes_nor_drops_it(lock_dir):
    init_lock.acquire(TID)
    assert init_lock.probe(TID) is InitLockState.HELD
    assert _state() is InitLockState.HELD
    with pytest.raises(BlockingIOError):
        init_lock.acquire(TID)
    os.utime(lock_dir / f"{TID}.lock", (0, 0))
    assert init_lock.prune(lambda _: True) == 0
    assert init_lock.is_held_here(TID)
    assert not _another_process_gets(lock_dir / f"{TID}.lock"), "the creator still holds it"
    init_lock.release(TID)
    assert _another_process_gets(lock_dir / f"{TID}.lock")


@pytest.mark.usefixtures("per_process_locks")
def test_looking_at_a_lock_that_a_sweep_took_does_not_drop_it(lock_dir):
    init_lock.acquire(TID)
    init_lock.release(TID)
    state, lock = init_lock.try_take(TID)
    assert state is InitLockState.TAKEN
    assert init_lock.probe(TID) is InitLockState.HELD
    assert not init_lock.is_held_here(TID), "only a create counts"
    assert not _another_process_gets(lock_dir / f"{TID}.lock")
    lock.release()
    assert init_lock.probe(TID) is InitLockState.TAKEN
