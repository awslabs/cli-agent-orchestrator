"""One process owns a Hermes CAO Shelf data directory (``dashboard/runtimes.py`` ``own``, J2 of PR
#2040).

The other process is a real one (``subprocess``): an flock is per open file, so a second lock in
this process would not show what another process sees.
"""

from __future__ import annotations

import errno
import json
import os
import signal
import subprocess
import sys
import threading
import time
import warnings
from pathlib import Path
from typing import Iterator, List

import pytest

DASHBOARD = Path(__file__).resolve().parents[1] / "dashboard"
sys.path.insert(0, str(DASHBOARD))

import plugin_api  # noqa: E402  (puts shelf-core on sys.path, loads runtimes.py once)
from cao_shelf.errors import (  # noqa: E402
    OWNER_ELSEWHERE_MESSAGE,
    OWNER_LOCK_FAILED_MESSAGE,
    ShelfError,
)

runtimes = plugin_api._runtimes
BACKEND = DASHBOARD.parents[1] / "shelf-core"
RUNTIMES_FILE = DASHBOARD / "runtimes.py"

# the other process: owns the directory argv[1] (as argv[2]), says so, and keeps it until stdin
# closes; with argv[3] "fork", it first forks a child that sleeps on, holding a copy of every fd.
# It loads runtimes.py by its path, as plugin_api does, with shelf-core (argv[4]) on sys.path.
HOLDER = """
import importlib.util, os, sys, time
sys.path.insert(0, sys.argv[4])
spec = importlib.util.spec_from_file_location("cao_shelf_hermes_runtimes", sys.argv[5])
runtimes = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runtimes)
from pathlib import Path
runtimes.own(Path(sys.argv[1]), sys.argv[2])
if sys.argv[3] == "fork" and os.fork() == 0:
    time.sleep(30)
    os._exit(0)
print("owned", os.getpid(), flush=True)
sys.stdin.read()
"""


@pytest.fixture(autouse=True)
def _fresh() -> Iterator[None]:
    runtimes.release_for_tests()
    yield
    runtimes.release_for_tests()


class Holder:
    def __init__(self, data: Path, kind: str = "hermes gateway", fork: bool = False) -> None:
        self.proc = subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-c",
                HOLDER,
                str(data),
                kind,
                "fork" if fork else "",
                str(BACKEND),
                str(RUNTIMES_FILE),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        assert self.proc.stdout is not None
        line = self.proc.stdout.readline().split()
        assert line[:1] == ["owned"], line
        self.pid = int(line[1])

    def exit(self) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.close()
        self.proc.wait(10)

    def kill(self) -> None:
        self.proc.kill()
        self.proc.wait(10)


def refusal(data: Path) -> ShelfError:
    with pytest.raises(ShelfError) as caught:
        runtimes.own(data)
    return caught.value


def test_a_second_process_refuses_and_builds_once_the_first_has_exited(tmp_path: Path) -> None:
    data = tmp_path / "plugin-data" / "cao-shelf"
    first = Holder(data, "hermes dashboard")
    built: List[Path] = []
    try:
        with pytest.raises(ShelfError) as caught:
            runtimes.runtime_for(
                data.resolve(), lambda d: built.append(d) or "rt", lambda: "hermes gateway"
            )
        err = caught.value
        assert err.code == "runtime_elsewhere" and err.http_status == 409 and not err.retryable
        assert f"(pid {first.pid}, hermes dashboard, since " in err.message
        assert err.message.startswith("Another process on this machine runs this CAO Shelf (pid ")
        assert len(err.message) <= 300
        assert built == [] and data.resolve() not in runtimes.RUNTIMES  # nothing was built
    finally:
        first.exit()
    assert runtimes.runtime_for(data.resolve(), lambda d: built.append(d) or "rt") == "rt"
    assert built == [data.resolve()]
    # and now the lock is this process's: a new process refuses, naming this one
    probe = subprocess.run(
        [sys.executable, "-I", "-c", HOLDER, str(data), "x", "", str(BACKEND), str(RUNTIMES_FILE)],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert probe.returncode != 0 and "runtime_elsewhere" not in probe.stdout
    assert f"pid {os.getpid()}" in probe.stderr


def test_the_same_process_asks_twice_and_gets_one_runtime(tmp_path: Path) -> None:
    data = (tmp_path / "d").resolve()
    calls: List[Path] = []
    first = runtimes.runtime_for(data, lambda d: calls.append(d) or object())
    runtimes.own(data)  # already owned: no second lock, no refusal
    assert runtimes.runtime_for(data, lambda d: calls.append(d) or object()) is first
    assert calls == [data]
    record = json.loads((data / "owner.lock").read_bytes()[1:])
    assert record["pid"] == os.getpid() and record["since"] <= time.time()


@pytest.mark.parametrize("end", ["exit", "kill"])
def test_a_lock_file_left_by_a_dead_process_does_not_block(tmp_path: Path, end: str) -> None:
    data = tmp_path / "d"
    holder = Holder(data)
    getattr(holder, end)()
    assert (data / "owner.lock").is_file()  # its record is still there
    runtimes.own(data, "hermes serve")
    record = json.loads((data / "owner.lock").read_bytes()[1:])
    assert record["pid"] == os.getpid() and record["kind"] == "hermes serve"


@pytest.mark.skipif(not hasattr(os, "fork"), reason="fork is POSIX")
def test_a_forked_child_does_not_keep_the_lock_after_its_parent_exits(tmp_path: Path) -> None:
    data = tmp_path / "d"
    holder = Holder(data, fork=True)
    assert refusal(data).code == "runtime_elsewhere"
    holder.exit()  # the child sleeps on with a copy of the lock file's descriptor
    runtimes.own(data)


def test_a_record_that_cannot_be_read_names_no_owner(tmp_path: Path) -> None:
    data = tmp_path / "d"
    holder = Holder(data)
    try:
        with open(data / "owner.lock", "r+b") as f:  # flock is advisory: the bytes can be written
            f.write(b"\nnot json")
            f.truncate()
        assert refusal(data).message == OWNER_ELSEWHERE_MESSAGE.format(owner="")
    finally:
        holder.exit()


def test_windows_locks_byte_zero_without_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: List[tuple] = []

    class FakeMsvcrt:
        LK_NBLCK = 2
        busy = False

        @classmethod
        def locking(cls, fd: int, mode: int, size: int) -> None:
            seen.append((os.lseek(fd, 0, os.SEEK_CUR), mode, size))
            if cls.busy:  # the C runtime's word for a byte another process holds
                raise OSError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(runtimes.sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "msvcrt", FakeMsvcrt)
    runtimes.own(tmp_path / "a", "hermes serve")
    assert seen == [(0, 2, 1)]
    FakeMsvcrt.busy = True
    assert refusal(tmp_path / "b").code == "runtime_elsewhere"


def test_windows_a_locking_error_that_is_not_contention_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Broken:
        LK_NBLCK = 2

        @staticmethod
        def locking(fd: int, mode: int, size: int) -> None:
            raise OSError(errno.EBADF, "Bad file descriptor")

    monkeypatch.setattr(runtimes.sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "msvcrt", Broken)
    err = refusal(tmp_path / "d")
    assert err.message == OWNER_LOCK_FAILED_MESSAGE.format(error="EBADF: Bad file descriptor")


def _lock_fds(path: Path) -> int:
    """How many descriptors of this process are open on ``path``."""
    n = 0
    for fd in os.listdir("/proc/self/fd"):
        try:
            n += os.readlink(f"/proc/self/fd/{fd}") == str(path)
        except OSError:  # the listing's own descriptor, closed since
            pass
    return n


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="counts /proc/self/fd (Linux)")
@pytest.mark.parametrize("code", [errno.ENOLCK, errno.EOPNOTSUPP])
def test_a_lock_error_that_is_not_contention_fails_closed_and_keeps_no_descriptor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    """pr-review F1, Copilot 5064086886: flock fails for another reason than another owner (a
    file system without locks): every call is refused with a ShelfError that names owner.lock and
    the OS error, nothing is built, and no call keeps a descriptor."""
    import fcntl

    def broken(fd: int, op: int) -> None:
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(fcntl, "flock", broken)
    data = (tmp_path / "d").resolve()
    data.mkdir()
    built: List[Path] = []
    for _ in range(5):
        with pytest.raises(ShelfError) as caught:
            runtimes.runtime_for(data.resolve(), lambda d: built.append(d) or "rt")
        err = caught.value
        assert err.code == "runtime_elsewhere" and err.http_status == 409 and not err.retryable
        name = errno.errorcode[code]
        assert err.message == OWNER_LOCK_FAILED_MESSAGE.format(error=f"{name}: {os.strerror(code)}")
        assert "owner.lock" in err.message and len(err.message) <= 300
        assert _lock_fds(data / "owner.lock") == 0, "a failed acquisition kept its descriptor"
    assert built == [] and data.resolve() not in runtimes.RUNTIMES
    monkeypatch.undo()
    assert runtimes.runtime_for(data.resolve(), lambda d: "rt") == "rt"  # it works again


def test_an_open_that_fails_is_the_same_refusal(tmp_path: Path) -> None:
    data = tmp_path / "d"
    data.mkdir()
    (data / "owner.lock").mkdir()  # a folder where the lock file goes: open() fails
    err = refusal(data)
    assert err.code == "runtime_elsewhere" and "owner.lock" in err.message
    assert "EISDIR" in err.message or "EACCES" in err.message


def _fork() -> int:
    with warnings.catch_warnings():  # this test process has threads on purpose
        warnings.simplefilter("ignore", DeprecationWarning)
        return os.fork()


@pytest.mark.skipif(not hasattr(os, "fork"), reason="fork is POSIX")
def test_a_fork_during_another_threads_acquisition_leaves_no_lock_in_the_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Copilot 5064086813, first case: a thread has opened owner.lock and not yet published it
    when another thread forks. The fork waits for the publish, so the child closes that descriptor
    too, and the lock goes once the parent gives it up, while the child still runs."""
    data = tmp_path / "d"
    opened, go = threading.Event(), threading.Event()
    real = runtimes._lock

    def slow(fd: int) -> bool:
        opened.set()
        go.wait(10)
        return real(fd)

    monkeypatch.setattr(runtimes, "_lock", slow)
    owner = threading.Thread(target=runtimes.own, args=(data,))
    owner.start()
    assert opened.wait(10)
    threading.Timer(0.3, go.set).start()
    r, w = os.pipe()
    up_r, up_w = os.pipe()
    pid = _fork()
    if pid == 0:  # the child: says it runs (its fork handler has run), then waits for the parent
        os.close(w)
        os.write(up_w, b"1")
        os.read(r, 1)
        os._exit(0)
    os.close(r)
    os.close(up_w)
    try:
        assert os.read(up_r, 1) == b"1"
        os.close(up_r)
        owner.join(10)
        monkeypatch.undo()
        runtimes.release_for_tests()  # the parent gives the lock up; the child still runs
        runtimes.own(data)
    finally:
        os.close(w)
        os.waitpid(pid, 0)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="fork is POSIX")
def test_a_fork_while_another_thread_builds_leaves_the_child_free_to_own(tmp_path: Path) -> None:
    """Copilot 5064086813, second case: a thread holds RUNTIMES_LOCK while it builds when another
    thread forks. The child does not inherit a lock that no thread of it will release."""
    building, go = threading.Event(), threading.Event()

    def build(d: Path) -> str:
        building.set()
        go.wait(10)
        return "rt"

    builder = threading.Thread(
        target=runtimes.runtime_for, args=((tmp_path / "a").resolve(), build)
    )
    builder.start()
    assert building.wait(10)
    pid = _fork()
    if pid == 0:
        signal.alarm(5)  # a child that hangs is killed, and the parent sees it
        try:
            runtimes.runtime_for((tmp_path / "b").resolve(), lambda d: "child")
            runtimes.own(tmp_path / "c")
        except BaseException:
            os._exit(3)
        os._exit(0)
    go.set()
    builder.join(10)
    _, status = os.waitpid(pid, 0)
    assert (
        os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0
    ), f"the child hung or failed: {status}"


@pytest.mark.skipif(not hasattr(os, "fork"), reason="fork is POSIX")
def test_a_fork_while_another_thread_holds_the_resolver_lock_leaves_the_child_free(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Copilot 5065564058: a thread holds the ``localhost`` resolver's lock (``cao._RESOLVED_LOCK``,
    the ``loopback_numbers`` path) when another thread forks. The child gets a new one, so it reads
    the numbers it already has without waiting for a thread it does not have."""
    from cao_shelf import cao

    monkeypatch.setitem(cao._RESOLVED, "localhost", ("127.0.0.1",))
    held, go = threading.Event(), threading.Event()

    def hold() -> None:
        with cao._RESOLVED_LOCK:
            held.set()
            go.wait(10)

    holder = threading.Thread(target=hold)
    holder.start()
    assert held.wait(10)
    pid = _fork()
    if pid == 0:
        signal.alarm(5)  # a child that hangs is killed, and the parent sees it
        try:
            ok = cao.loopback_addresses("localhost") == ("127.0.0.1",)
        except BaseException:
            os._exit(3)
        os._exit(0 if ok else 4)
    go.set()
    holder.join(10)
    _, status = os.waitpid(pid, 0)
    assert (
        os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0
    ), f"the child hung or failed: {status}"


@pytest.mark.skipif(not hasattr(os, "fork"), reason="fork is POSIX")
def test_a_build_that_forks_does_not_wait_for_itself(tmp_path: Path) -> None:
    """The fork handlers never take RUNTIMES_LOCK: a build holds it, and may fork."""

    def build(d: Path) -> str:
        pid = _fork()
        if pid == 0:
            os._exit(0)
        os.waitpid(pid, 0)
        return "rt"

    done: List[str] = []
    builder = threading.Thread(
        target=lambda: done.append(runtimes.runtime_for((tmp_path / "a").resolve(), build)),
        daemon=True,
    )
    builder.start()
    builder.join(10)
    assert done == ["rt"], "the build that forked did not finish"


def test_the_record_is_best_effort(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = os.fdopen

    class Full:
        def __init__(self, *args: object, **kw: object) -> None:
            self.f = real(*args, **kw)  # type: ignore[call-overload]

        def write(self, data: bytes) -> int:
            raise OSError(28, "No space left on device")

        def close(self) -> None:
            self.f.close()

    monkeypatch.setattr(runtimes.os, "fdopen", Full)
    runtimes.own(tmp_path / "d")  # the lock is held, the record is not written
    monkeypatch.undo()
    runtimes.own(tmp_path / "d")  # still this process's
    assert (tmp_path / "d" / "owner.lock").read_bytes() == b""


def test_a_build_that_fails_gives_the_lock_up_for_another_process(tmp_path: Path) -> None:
    """Copilot 5065981814: a build that raises after the lock was taken publishes no runtime and
    gives the lock up, so another process can own the directory; this one takes it again at its
    next call. A lock taken before the call (``own``) is not this call's to give up."""
    data = (tmp_path / "d").resolve()

    def broken(_: Path) -> str:
        raise RuntimeError("can't start new thread")

    with pytest.raises(RuntimeError, match="can't start new thread"):
        runtimes.runtime_for(data, broken)
    assert data not in runtimes.RUNTIMES and data not in runtimes._OWNED
    other = Holder(data, "hermes dashboard")  # the other process owns it now
    try:
        with pytest.raises(ShelfError) as caught:
            runtimes.runtime_for(data, lambda d: "rt")
        assert caught.value.code == "runtime_elsewhere"
        assert f"(pid {other.pid}, hermes dashboard, since " in caught.value.message
    finally:
        other.exit()
    assert runtimes.runtime_for(data, lambda d: "rt") == "rt"
    # owned before the call: a failed build keeps it
    kept = (tmp_path / "e").resolve()
    runtimes.own(kept)
    with pytest.raises(RuntimeError):
        runtimes.runtime_for(kept, broken)
    assert kept in runtimes._OWNED
