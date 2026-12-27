"""One process owns a CAO Shelf data directory (``cao_shelf.runtimes.own``, J2 of PR #2040).

The other process is a real one (``subprocess``): an flock is per open file, so a second lock in
this process would not show what another process sees.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Iterator, List

import cao_shelf_support as sup
import pytest
from cao_shelf import runtimes
from cao_shelf.errors import OWNER_ELSEWHERE_MESSAGE, ShelfError

BACKEND = Path(__file__).resolve().parents[1]

# the other process: owns the directory argv[1] (as argv[2]), says so, and keeps it until stdin
# closes; with argv[3] "fork", it first forks a child that sleeps on, holding a copy of every fd
HOLDER = """
import os, sys, time
sys.path.insert(0, sys.argv[4])
from cao_shelf import runtimes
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
        [sys.executable, "-I", "-c", HOLDER, str(data), "x", "", str(BACKEND)],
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
    runtimes.own(data, "Kiro Crew server")
    record = json.loads((data / "owner.lock").read_bytes()[1:])
    assert record["pid"] == os.getpid() and record["kind"] == "Kiro Crew server"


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
            if cls.busy:
                raise OSError("locked")

    monkeypatch.setattr(runtimes.sys, "platform", "win32")
    monkeypatch.setitem(sys.modules, "msvcrt", FakeMsvcrt)
    runtimes.own(tmp_path / "a", "Kiro Crew server")
    assert seen == [(0, 2, 1)]
    FakeMsvcrt.busy = True
    assert refusal(tmp_path / "b").code == "runtime_elsewhere"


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


# ------------------------------------------------------------------ Kiro Crew: a second server
# the first server: a Kiro Crew backend on the data folder argv[1], until its stdin closes
SERVER = """
import os, sys
sys.path.insert(0, sys.argv[2])
from pathlib import Path
from cao_shelf.http import App
App(Path(sys.argv[1]), "secret", environ={"CAO_SHELF_CAO_URL": "http://127.0.0.1:9"}).start()
print("owned", os.getpid(), flush=True)
sys.stdin.read()
"""


class FirstServer(Holder):
    def __init__(self, data: Path) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, "-I", "-c", SERVER, str(data), str(BACKEND)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        assert self.proc.stdout is not None
        line = self.proc.stdout.readline().split()
        assert line[:1] == ["owned"], line
        self.pid = int(line[1])


def test_a_second_kiro_crew_server_refuses_every_call_until_the_first_exits(tmp_path: Path) -> None:
    data = tmp_path / "data"
    first = FirstServer(data)
    stack = sup.Stack(data, "busy", thread=True)
    try:
        assert stack.get("/health").status == 200  # it is up, and says so
        for method, path, body in [
            ("GET", "/api/shelf", None),
            ("GET", "/api/config", None),
            ("POST", "/api/sessions/payments-fix/ask", {"message": "hi"}),
            ("GET", "/api/no-such-route", None),
        ]:
            reply = stack.call(method, path, body)
            assert reply.status == 409, (path, reply.status)
            err = reply.json["error"]
            assert err["code"] == "runtime_elsewhere" and err["retryable"] is False
            assert f"(pid {first.pid}, Kiro Crew server, since " in err["message"]
            sup.validate("errors.schema.json", reply.json)
        assert stack.get("/api/shelf", sign=False).status == 401  # unsigned: still 401 first
        assert stack.cao.calls == []  # this one built nothing, so it called no CAO
    finally:
        first.exit()
    try:
        reply = stack.get("/api/shelf")
        assert reply.status == 200, reply.json
        assert stack.app.poller is not None and stack.get("/api/config").status == 200
    finally:
        stack.close()


def test_a_server_that_owns_its_folder_starts_as_before(tmp_path: Path) -> None:
    stack = sup.Stack(tmp_path / "data", "busy")
    try:
        assert stack.warm().get("/api/shelf").status == 200
    finally:
        stack.close()
    assert (
        json.loads((tmp_path / "data" / "owner.lock").read_bytes()[1:])["kind"]
        == "Kiro Crew server"
    )
