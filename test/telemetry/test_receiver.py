"""The receiver: real HTTP on loopback, real files, and real kills of the real process."""

import fcntl
import gzip
import hashlib
import json
import os
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from textwrap import dedent

import pytest

pytest.importorskip("opentelemetry.proto")

from test.telemetry import fake_claude
from test.telemetry.fake_claude import export, send

from cli_agent_orchestrator.services import settings_service
from cli_agent_orchestrator.services.config_service import ConfigService
from cli_agent_orchestrator.telemetry import coverage, intake, launch, receiver

AGENT = "aaaa0001"
KEY = "k" * 43


def wait_for(check, seconds=15):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if found := check():
            return found
        time.sleep(0.02)
    raise AssertionError("not reached in time")


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A CAO home with telemetry on and one launch."""
    monkeypatch.setattr(intake, "TELEMETRY_DIR", tmp_path / "telemetry")
    monkeypatch.setattr(settings_service, "SETTINGS_FILE", tmp_path / "settings.json")
    (tmp_path / "settings.json").write_text('{"telemetry": {"enabled": true}}')
    for name in ("https_proxy", "http_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    receiver._said.clear()
    intake.prepare()
    register()
    return tmp_path


def register(agent=AGENT, key=KEY, until=2**40, **more):
    """A key for a Claude Code started by hand; with ``started``, for an agent of CAO."""
    digest = hashlib.sha256(key.encode()).hexdigest()
    facts = {"provider": "claude_code", "key_sha256": digest, "until": until, **more}
    intake.write_json(intake.launches_dir() / f"{agent}.json", facts)


def url(agent=AGENT, key=KEY):
    return f"http://127.0.0.1:{intake.intake_port()}/ingest/{agent}/{key}/v1/logs"


def raw(data, seconds=5):
    """The whole answer to these bytes; the sender's side stays open."""
    with socket.create_connection(("127.0.0.1", intake.intake_port()), seconds) as one:
        one.sendall(data)
        return b"".join(iter(lambda: one.recv(4096), b""))


def lines(home):
    return [json.loads(x) for x in (home / "telemetry/records.jsonl").read_bytes().splitlines()]


def numbers(home):
    """The record numbers in the file, in order."""
    return [
        int(a["value"]["intValue"])
        for line in lines(home)
        for record in line["resourceLogs"][0]["scopeLogs"][0]["logRecords"]
        for a in record["attributes"]
        if a["key"] == "event.sequence"
    ]


@pytest.fixture
def server(home):
    found = receiver.Receiver(intake.intake_port())
    threading.Thread(target=found.serve_forever, args=(0.02,), daemon=True).start()
    yield found
    found.shutdown()
    found.server_close()


@pytest.fixture
def process(home):
    """Starts the real process; every one is killed at the end."""
    started = []

    def start(wait=True, entrypoint=None):
        env = {**os.environ, "CAO_HOME_DIR": str(home)}
        command = [sys.executable, "-m", "cli_agent_orchestrator.telemetry.receiver"]
        if entrypoint:
            command = [sys.executable, "-c", dedent(entrypoint)]
        started.append(subprocess.Popen(command, env=env, cwd=home, stderr=subprocess.PIPE))
        if wait:
            wait_for(intake.receiver_port)
        return started[-1]

    yield start
    for one in started:
        one.kill()
        one.wait()
        one.stderr.close()


# ------------------------------------------------------------------ intake


def test_a_record_is_on_disk_before_the_answer(server, home, monkeypatch):
    order = []
    monkeypatch.setattr(receiver, "_sync", lambda fd: order.append("disk"))
    answer = receiver.Handler.send_error
    spy = lambda self, code: (order.append(code), answer(self, code))
    monkeypatch.setattr(receiver.Handler, "send_error", spy)
    assert send(url(), export([0, 1]).SerializeToString()) == 200
    assert order == ["disk", 200] and numbers(home) == [0, 1]
    found = lines(home)[0]["resourceLogs"][0]["resource"]["attributes"]
    assert {"key": "cao.manual.id", "value": {"stringValue": AGENT}} in found
    assert (home / "telemetry/records.jsonl").stat().st_mode & 0o777 == 0o600


def test_a_key_works_only_until_its_end_and_only_to_add_logs(server, home):
    body = export([0]).SerializeToString()
    register("bbbb0002", "b" * 43)
    register("cccc0003", "c" * 43, until=time.time())
    assert send(url(key="x" * 43), body) == 403
    assert send(url("bbbb0002"), body) == 403  # Another launch's key.
    assert send(url("cccc0003", "c" * 43), body) == 403
    assert send(url().replace("/v1/logs", "/v1/traces"), body) == 403
    assert send(url("../../etc"), body) == 403
    assert not (home / "telemetry/records.jsonl").read_bytes()


def test_bad_and_large_requests_are_refused_and_nothing_is_stored(server, home, monkeypatch):
    monkeypatch.setattr(receiver, "MAX_BODY", 2_000)
    good = export([0]).SerializeToString()
    assert send(url(), b"\xff" * 50) == 400
    assert send(url(), good, **{"Content-Type": "application/json"}) == 415
    assert send(url(), good, **{"Content-Encoding": "br"}) == 415
    assert send(url(), gzip.compress(b"\0" * 1_000_000), **{"Content-Encoding": "gzip"}) == 413
    for part in (gzip.compress(good)[:-9], gzip.compress(good) * 2):  # Cut off, and two in one.
        assert send(url(), part, **{"Content-Encoding": "gzip"}) == 400
    assert send(url(), b"\0" * 3_000) in (413, 0)  # 0: closed while the client still sends.
    assert send(url(), b"", **{"Content-Length": "9999"}) == 413  # Said, not read.
    assert not (home / "telemetry/records.jsonl").read_bytes()
    assert send(url(), gzip.compress(good), **{"Content-Encoding": "gzip"}) == 200
    assert numbers(home) == [0]
    monkeypatch.setattr(receiver, "MAX_LINE", 100)
    assert send(url(), good) == 413  # Not 503: it would be too long the next time, too.


def test_an_unclear_length_is_refused(server, home, capsys):
    body = export([0]).SerializeToString()
    path, kind = url()[url().index("/ingest") :], "Content-Type: application/x-protobuf"
    chunked, length = "Transfer-Encoding: chunked", f"Content-Length: {len(body)}"
    for headers, data, status in (
        ([length], body, b"200"),
        ([chunked], b"%x\r\n%s\r\n" % (len(body), body), b"411"),  # Without its last chunk.
        ([chunked, length], body, b"411"),
        ([], body, b"411"),
        ([length, length], body, b"400"),
        (["Content-Length: +1"], b"x", b"400"),
    ):
        head = "\r\n".join([f"POST {path} HTTP/1.1", kind, *headers, "\r\n"])
        assert raw(head.encode() + data).split()[1] == status, headers
    assert numbers(home) == [0] and "Update it" in capsys.readouterr().err


@pytest.mark.parametrize(
    "start",
    ["PLANT / HTTP/1.1", "GET /PLANT HTTP/1.1", "PLANT", "GET /PLANT", "POST /PLANT", "P P P/9"],
)
def test_no_answer_repeats_the_request(server, start):
    answer = raw(f"{start}\r\n\r\n".encode())
    assert answer.startswith(b"HTTP/1.1 ") and b"PLANT" not in answer
    assert answer.endswith(b"Connection: close\r\n\r\n")


def test_a_full_disk_is_a_retry_and_leaves_whole_lines(server, home, monkeypatch, capsys):
    body, write = export([0]).SerializeToString(), os.write
    assert send(url(), body) == 200
    for _ in range(100):
        receiver.say("repeated request")
    monkeypatch.setattr(receiver.os, "write", lambda fd, data: write(fd, data[: len(data) // 2]))
    assert send(url(), body) == 503
    monkeypatch.setattr(receiver.os, "write", write)
    assert numbers(home) == [0]
    assert send(url(), body) == 200
    assert numbers(home) == [0, 0]
    log = capsys.readouterr().err
    assert "ENOSPC" in log and KEY not in log


def test_a_slow_disk_and_too_many_connections_get_a_quick_answer(server, monkeypatch):
    monkeypatch.setattr(receiver, "BUSY_SECONDS", 0.1)
    with server.work:
        started = time.monotonic()
        assert send(url(), export([0]).SerializeToString()) == 503
        assert time.monotonic() - started < 2
    address = ("127.0.0.1", intake.intake_port())
    idle = [socket.create_connection(address) for _ in range(receiver.MAX_CONNECTIONS)]
    wait_for(lambda: len(server.open) == receiver.MAX_CONNECTIONS)
    assert send(url(), export([0]).SerializeToString()) == 0
    clock = time.monotonic
    monkeypatch.setattr(receiver.time, "monotonic", lambda: clock() + receiver.HEADER_SECONDS)
    server.tick()  # Housekeeping closes them, because their headers are late.
    wait_for(lambda: not server.open, 2)
    assert send(url(), export([0]).SerializeToString()) == 200
    for one in idle:
        one.close()


def test_archives_have_rising_numbers_and_the_oldest_goes(home, monkeypatch, capsys):
    for _ in range(100):
        receiver.say("repeated request")
    monkeypatch.setattr(receiver, "MAX_FILE", 250)
    monkeypatch.setattr(receiver, "MAX_FILES", 3)
    monkeypatch.setattr(receiver.time, "time_ns", lambda: 5)  # The clock doesn't matter.
    folder = home / "telemetry"
    (folder / "records-000098.jsonl").write_text("old\n")
    output = receiver.Output(folder)
    for number in range(8):
        output.append(b"%0100d\n" % number)
    files = sorted(folder.glob("records*.jsonl"), key=lambda path: (len(path.name), path.name))
    names = ["records.jsonl", "records-000100.jsonl", "records-000101.jsonl"]
    assert [file.name for file in files] == names
    rows = [int(row) for file in files[1:] + files[:1] for row in file.read_text().split()]
    assert rows == [2, 3, 4, 5, 6, 7]
    said = capsys.readouterr().err
    assert "deleted records-000098.jsonl" in said and "deleted records-000099.jsonl" in said
    (folder / "records.jsonl").unlink()  # A person removes it.
    output.append(b"next\n")
    assert (folder / "records.jsonl").read_bytes() == b"next\n"


def test_an_agent_of_cao_is_named_and_its_coverage_shown_and_written(server, home, monkeypatch):
    old = time.time() - coverage.SILENT_AFTER_SECONDS - 1
    register(until=None, started=time.time(), agent_profile="dev")
    register("eeee0005", "e" * 43, until=None, started=old)
    launch.note_unsupported("ffff0006", "codex", "dev")
    server.tick()
    monkeypatch.setattr(intake, "receiver_port", lambda: 1)
    assert launch.coverage_of(AGENT) == {"state": "waiting"}
    assert launch.coverage_of("eeee0005")["state"] == "silent"
    assert launch.coverage_of("ffff0006")["state"] == "unsupported"
    assert launch.coverage_of("00000000") is None
    for part in ([0, 1], [5]):
        assert send(url(), export(part).SerializeToString()) == 200
    received = {"state": "received", "records": 3}
    assert launch.coverage_of(AGENT) == received  # A late batch may still come.
    monkeypatch.setattr(coverage, "DRAIN_SECONDS", 0)
    assert launch.coverage_of(AGENT) == {**received, "gaps": [[2, 4]]}
    server.tick()
    server.tick()  # No change, no new line.
    text = (home / "telemetry/records.jsonl").read_text()
    states = [text.count(f'"stringValue":"{s}"') for s in ("waiting", "silent", "unsupported")]
    assert states == [1, 1, 1] and text.count('"2-4"') == 1
    for name, value in (("cao.terminal.id", AGENT), ("cao.agent.profile", "dev")):
        assert f'{{"key":"{name}","value":{{"stringValue":"{value}"}}}}' in text.splitlines()[-1]
    assert "CAO does not take telemetry from codex yet" in text and "gaps_unknown" not in text
    other = export([3], {"session.id": "22222222-2222-4333-8444-555555555555"})
    assert send(url(), other.SerializeToString()) == 200
    server.tick()
    last = (home / "telemetry/records.jsonl").read_text().splitlines()[-1]
    assert '{"key":"cao.coverage.gaps_unknown","value":{"boolValue":true}}' in last
    monkeypatch.setattr(intake, "receiver_port", lambda: None)
    assert launch.coverage_of(AGENT)["reason"] == intake.NOT_RUNNING
    register("abab0007", "f" * 43, until=None, started=time.time())
    assert launch.coverage_of("abab0007")["state"] == "intake_unavailable"


PROFILES = {
    "d": True,
    "a" * 64: True,
    "a" * 65: False,
    "dev-12345": True,
    "dev-123456": False,
    "123456789012": False,
    "Dev_1.2-x": True,
    ".dev": False,
    "team/dev": False,
    "d\u00e9v": False,
    "dev\u0661": False,  # A digit, but not 0-9.
    "dev\n": False,
    "": False,
}


@pytest.mark.parametrize("profile", PROFILES)
def test_only_a_plain_profile_name_gets_into_the_file(server, home, profile):
    """A name can say who someone is. The record itself is stored in every case."""
    register(until=None, started=time.time(), agent_profile=profile)
    assert send(url(), export([0]).SerializeToString()) == 200
    server.tick()  # The line about the coverage names the agent too.
    logs = [line["resourceLogs"] for line in lines(home)]
    found = [
        {item["key"]: item["value"] for item in one["resource"]["attributes"]}
        for one in (log for part in logs for log in part)
    ]
    assert len(found) == 2
    for facts in found:
        assert facts["cao.terminal.id"] == {"stringValue": AGENT}
        expected = {"stringValue": profile} if PROFILES[profile] else None
        assert facts.get("cao.agent.profile") == expected


@pytest.mark.parametrize("layout", ["one scope", "two batches", "two scopes", "equal timestamps"])
def test_clear_needs_one_export_to_prove_a_contiguous_transition(server, monkeypatch, layout):
    register(until=None, started=time.time())
    monkeypatch.setattr(intake, "receiver_port", lambda: 1)
    monkeypatch.setattr(coverage, "DRAIN_SECONDS", 0)
    before = export([0, 2])
    after = export([3, 5], {"session.id": "22222222-2222-4333-8444-555555555555"})
    first, second = (batch.resource_logs[0].scope_logs[0] for batch in (before, after))
    if layout == "equal timestamps":
        second.log_records[0].time_unix_nano = first.log_records[-1].time_unix_nano
    if layout == "two scopes":
        before.resource_logs[0].scope_logs.append(second)
    elif layout != "two batches":
        first.log_records.extend(second.log_records)
    for request in (before, after) if layout == "two batches" else (before,):
        assert send(url(), request.SerializeToString()) == 200
    found = {"state": "received", "records": 4}
    proof = {"gaps": [[1, 1], [4, 4]]} if layout == "one scope" else {"gaps_unknown": True}
    assert launch.coverage_of(AGENT) == {**found, **proof}


def test_the_record_of_an_ended_agent_waits_for_the_last_word(server, home):
    register(until=time.time() - 1, started=1)
    server.tick()
    assert (home / f"telemetry/launches/{AGENT}.json").exists()
    assert "silent" in (home / "telemetry/records.jsonl").read_text()
    register(until=time.time() - intake.LAST_WORD_SECONDS - 1, started=1)
    server.tick()
    assert not list((home / "telemetry/launches").iterdir())


def test_coverage_that_was_not_stored_is_stored_in_a_later_round(server, monkeypatch):
    register(until=None, started=time.time())
    with monkeypatch.context() as patch:
        patch.setattr(intake, "write_json", lambda *_: (_ for _ in ()).throw(OSError(28, "full")))
        assert send(url(), export([0, 1]).SerializeToString()) == 200  # The records are on disk.
    monkeypatch.setattr(intake, "receiver_port", lambda: 1)
    assert launch.coverage_of(AGENT) == {"state": "waiting"}
    server.tick()
    assert launch.coverage_of(AGENT) == {"state": "received", "records": 2}
    monkeypatch.setattr(intake, "write_json", None)
    server.tick()  # Nothing is left to store.


@pytest.mark.parametrize("stop", ["clean", "hard", "full disk"])
def test_after_a_stop_that_is_not_clean_older_coverage_is_unknown(process, home, stop):
    first, silent, later, old = process(), "eeee0005", "ffff0006", time.time() - 1_000
    coverage_file = home / f"telemetry/launches/{AGENT}.seen.json"
    for agent in (AGENT, silent):
        register(agent, until=None, started=old)
    wait_for(lambda: coverage_file.exists() and launch.coverage_of(silent)["state"] == "silent")
    if stop == "full disk":  # What stands in the way of the file, stands for it.
        coverage_file.unlink()
        coverage_file.mkdir()
    assert send(url(), export([0]).SerializeToString()) == 200
    first.send_signal(signal.SIGKILL if stop == "hard" else signal.SIGTERM)
    first.wait()
    clean = not (home / "telemetry/receiver.lock").read_text()
    assert clean == (stop == "clean")
    if stop == "full disk":
        coverage_file.rmdir()
    with socket.create_server((intake.HOST, intake.intake_port())):  # A start that fails.
        assert process(wait=False).wait(15) == 1 and intake.receiver_port() is None
    process()  # Ready means that this is on disk.
    assert launch.coverage_of(silent)["state"] == ("silent" if clean else "unknown")
    register(later, until=None, started=time.time())
    assert send(url(), export([1]).SerializeToString()) == 200
    assert launch.coverage_of(AGENT).get("gaps_unknown", False) == (not clean)
    wait_for((home / f"telemetry/launches/{later}.seen.json").exists)
    assert launch.coverage_of(later) == {"state": "waiting"}


def test_the_log_is_bounded_in_an_hour_and_not_for_ever(home, monkeypatch, capsys):
    for _ in range(300):
        receiver.say("again")
    clock = time.monotonic
    monkeypatch.setattr(receiver.time, "monotonic", lambda: clock() + 3_601)
    receiver.say("later")
    said = capsys.readouterr().err
    assert said.count("again") == 100 and "later" in said


# ------------------------------------------------------------------ the process


def test_sigterm_waits_for_a_record_to_finish_writing(process, home):
    one = process(entrypoint="""
        import signal
        import time
        from pathlib import Path
        from cli_agent_orchestrator.telemetry import receiver

        sync, install = receiver._sync, signal.signal

        def pause(fd):
            Path("writing").touch()
            while not Path("release").exists():
                time.sleep(0.01)
            sync(fd)
            Path("synced").touch()

        def observe(signum, handler):
            def stop(*args):
                Path("stopping").touch()
                handler(*args)
            return install(signum, stop if signum == signal.SIGTERM else handler)

        receiver._sync = pause
        receiver.BUSY_SECONDS = 10
        signal.signal = observe
        raise SystemExit(receiver.main())
        """)
    with ThreadPoolExecutor(max_workers=1) as pool:
        request = pool.submit(send, url(), export([0]).SerializeToString())
        try:
            wait_for((home / "writing").exists)
            one.send_signal(signal.SIGTERM)
            wait_for((home / "stopping").exists)
            with pytest.raises(subprocess.TimeoutExpired):
                one.wait(0.1)
        finally:
            (home / "release").touch()
        request.result(timeout=10)
    assert one.wait(10) == 0
    assert (home / "synced").exists() and numbers(home) == [0]
    assert (home / "telemetry/receiver.lock").read_bytes() == b""


def test_a_kill_at_any_moment_keeps_every_answered_record_and_the_address(process, home):
    """Kill -9 during a stream of requests, three times: same port, whole lines, nothing lost."""
    answered, stop = [], threading.Event()

    def stream():
        number = 0
        while not stop.is_set():
            if send(url(), export([number]).SerializeToString()) == 200:
                answered.append(number)
                number += 1

    one, port = process(), intake.intake_port()
    sender = threading.Thread(target=stream)
    sender.start()
    for _ in range(3):
        count = len(answered)
        wait_for(lambda: len(answered) > count + 20)
        one.send_signal(signal.SIGKILL)
        one.wait()
        one = process()
    stop.set()
    sender.join()
    assert intake.intake_port() == port
    assert set(numbers(home)) == set(range(len(answered)))


def test_a_part_of_a_line_is_cut_at_the_next_start(home, capsys):
    path = home / "telemetry/records.jsonl"
    for whole in (b"", b'{"a":1}\n'):
        path.touch(0o600)
        path.write_bytes(whole + b'{"b":' + b"x" * 100_000)
        receiver.Output(home / "telemetry")
        assert path.read_bytes() == whole and "cut a half line" in capsys.readouterr().err


@pytest.mark.parametrize(
    "name",
    ["", "launches", "records.jsonl", "records-000001.jsonl", "receiver.lock", "port", "key"],
)
@pytest.mark.parametrize("fault", ["mode", "link", "symlink", "pipe"])
def test_a_start_needs_private_files(home, tmp_path, monkeypatch, name, fault, capsys):
    monkeypatch.setattr(receiver, "_lock", lambda: None)  # It would end here, with 0.
    path = home / "telemetry" / (name if name != "key" else f"launches/{AGENT}.json")
    other = tmp_path / "other"
    if not path.is_dir():
        path.touch(0o600)
    if fault == "mode":
        path.chmod(path.stat().st_mode | 0o040)
    elif fault == "symlink":
        path.rename(other)
        path.symlink_to(other)
    elif path.is_dir():
        pytest.skip("a folder has no hard link")
    elif fault == "pipe":
        path.unlink()
        os.mkfifo(path, 0o600)
    else:
        other.hardlink_to(path)
    monkeypatch.setattr(intake, "receiver_port", lambda: 1)
    for arguments in ([], ["--connect-claude"]):
        assert receiver.main(arguments) == 1
        assert f"{path} must be" in capsys.readouterr().err
    if path.name == "records.jsonl":
        with pytest.raises(OSError):  # The opened file is checked, too.
            receiver.Output(home / "telemetry")


def test_one_receiver_per_home_and_it_ends_when_telemetry_is_off(process, home):
    first = process()
    second = process(wait=False)
    assert second.wait(15) == 0 and first.poll() is None
    assert intake.receiver_port() == intake.intake_port()
    register(until=time.time() + 1)
    settings = home / f"telemetry/launches/{AGENT}.settings.json"
    settings.touch()
    (home / "settings.json").write_text("{}")
    assert first.wait(15) == 0 and intake.receiver_port() is None
    assert not list(settings.parent.iterdir())  # It waited for the end of the key.
    refused = process(wait=False)
    assert refused.wait(15) == 2 and b"telemetry is off" in refused.stderr.read()


def test_another_program_on_the_port_never_gets_a_key(process, home, capsys):
    first = process()
    first.kill()  # It leaves its lock file with its number and the port.
    first.wait()
    with socket.socket() as other:
        other.bind(("127.0.0.1", intake.intake_port()))
        other.listen()
        one = process(wait=False)
        assert one.wait(15) == 1
        assert f"port {intake.intake_port()} (EADDRINUSE)".encode() in one.stderr.read()
        assert intake.receiver_port() is None
        assert receiver.main(["--connect-claude"]) == 1
    assert f"{intake.NOT_RUNNING}. Start one first" in capsys.readouterr().err
    assert not list((home / "telemetry/launches").glob("*.settings.json"))


def test_only_a_live_process_that_holds_the_lock_is_the_receiver(home, monkeypatch):
    path, me, dead = home / "telemetry/receiver.lock", os.getpid(), 2**22 + 1
    path.touch(0o600)
    for pid, held, port in ((me, True, 4318), (me, False, None), (dead, True, None)):
        path.write_text(f"{pid} 4318 {intake.PROTOCOL}")
        with path.open() as file:
            if held:
                fcntl.flock(file, fcntl.LOCK_EX)
            assert intake.receiver_port() == port
    # A start after a hard stop, whose number another process has now, and it fails.
    path.write_text(f"{me} 4318 {intake.PROTOCOL}")
    ports = []
    failing = lambda _: ports.append(intake.receiver_port()) or path.open("x")
    monkeypatch.setattr(receiver, "Receiver", failing)
    assert receiver.main([]) == 1 and ports == [None] and path.read_text()


@pytest.mark.parametrize("protocol", ["", " 1", f" {intake.PROTOCOL + 1}", " 2 2"])
def test_a_receiver_of_another_version_is_not_ready_and_said(home, monkeypatch, capsys, protocol):
    path, why = home / "telemetry/receiver.lock", intake.OTHER_VERSION
    path.touch(0o600)
    path.write_text(f"{os.getpid()} 4318{protocol}")
    monkeypatch.setattr(launch, "_noted", set())
    monkeypatch.setattr(launch, "_problem", None)
    monkeypatch.setattr(subprocess, "Popen", None)  # None is started beside it, and none killed.
    with path.open() as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        assert intake.receiver_port() is None
        assert intake.not_ready() == launch.start_receiver() == why
        # The old one deletes a record that it can't read. An agent without one never had telemetry.
        launch._register(AGENT, "claude_code", until=None)
        (intake.launches_dir() / f"{AGENT}.json").unlink()
        assert launch.coverage_of(AGENT) == {"state": "intake_unavailable", "reason": why}
        assert launch.coverage_of("00000000") is None
        launch.look_after(set)  # The terminal is gone.
        assert launch.coverage_of(AGENT) is None
        assert receiver.main(["--connect-claude"]) == 1
    assert why in capsys.readouterr().err


def test_a_claude_started_by_hand(process, home, capsys, monkeypatch):
    process()
    assert receiver.main(["--connect-claude"]) == 0
    command = shlex.split(capsys.readouterr().out)
    path = Path(command[-1])
    assert command[:2] == ["claude", "--settings"] and path.stat().st_mode & 0o777 == 0o600
    subprocess.run([sys.executable, fake_claude.__file__, *command[1:]], check=True, timeout=30)
    assert numbers(home) == [0, 1, 2]
    text, address = (home / "telemetry/records.jsonl").read_text(), fake_claude.url_of(path)
    launch_id, key = address.split("/")[4:6]
    assert '"cao.manual.id"' in text and '"cao.terminal.id"' not in text
    for file in home.rglob("*"):
        assert file == path or file.is_dir() or key not in file.read_text(), file
    later = time.time() + intake.MANUAL_SECONDS  # With telemetry off and no receiver, too.
    (home / "settings.json").write_text("{}")
    monkeypatch.setattr(intake.time, "time", lambda: later)
    assert receiver.main([]) == 2 and not path.exists()


def test_a_proxy_stops_before_a_key_exists(home, monkeypatch, capsys):
    monkeypatch.setattr(intake, "receiver_port", lambda: 4318)
    for number, (stops, name, more) in enumerate(
        (
            (1, "http_proxy", {}),
            (1, "HTTPS_PROXY", {"NO_PROXY": "localhost, 127.0.0.10"}),
            (1, "ALL_PROXY", {}),
            (1, "all_proxy", {"NO_PROXY": "example.com"}),
            (1, "HTTP_PROXY", {"NO_PROXY": "127.0.0.1", "no_proxy": "example.com"}),
            (0, "https_proxy", {"NO_PROXY": "example.com 127.0.0.1"}),
            (0, "https_proxy", {"no_proxy": "*"}),
        )
    ):
        with monkeypatch.context() as patch:
            for key, value in {name: "PLANT", **more}.items():
                patch.setenv(key, value)
            assert receiver.main(["--connect-claude"]) == stops, (name, more)
        said = capsys.readouterr().err
        assert (f"({name})" in said) == bool(stops) and "PLANT" not in said
        if stops:
            assert "Set no_proxy or NO_PROXY" in said
            assert "Each list that is set must include 127.0.0.1 or be exactly *" in said
        assert len(list((home / "telemetry/launches").glob("*.settings.json"))) == max(
            0, number - 4
        )


def test_the_number_of_keys_is_limited(home, monkeypatch, capsys):
    monkeypatch.setattr(intake, "MAX_MANUAL", 3)  # One is there already.
    monkeypatch.setattr(intake, "receiver_port", lambda: 4318)
    results = []
    connect = lambda: results.append(receiver.main(["--connect-claude"]))
    threads = [threading.Thread(target=connect) for _ in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(results) == [0] * 2 + [1] * 10 and "that is the limit" in capsys.readouterr().err


def test_the_help_says_that_the_records_change_their_way(capsys):
    with pytest.raises(SystemExit):
        receiver.main(["--help"])
    text = " ".join(capsys.readouterr().out.split())
    assert "does not look at whether" in text and "they go to CAO instead" in text


# ------------------------------------------------------------------ the setting


def test_off_is_the_default_and_creates_nothing(home, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(intake, "TELEMETRY_DIR", tmp_path / "off/telemetry")
    monkeypatch.setattr(settings_service, "SETTINGS_FILE", tmp_path / "off/settings.json")
    assert ConfigService.get("telemetry.enabled") is False
    assert receiver.main([]) == receiver.main(["--connect-claude"]) == 2
    assert "cao config set telemetry.enabled true" in capsys.readouterr().err
    assert not (tmp_path / "off").exists()
    for path, value in (("telemetry.enabled", "yes"), ("telemetry", {}), ("telemetry.port", 1)):
        with pytest.raises(ValueError, match="one setting"):
            ConfigService.set(path, value)


def test_a_missing_extra_is_said(home, monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "opentelemetry.proto.collector.logs.v1", None)
    assert receiver.main([]) == 2
    assert "pip install 'cli-agent-orchestrator[otel]'" in capsys.readouterr().err


@pytest.mark.parametrize("arguments", [[], ["--connect-claude"]])
@pytest.mark.parametrize("malformed", [True, False])
def test_unreadable_settings_are_reported(home, capsys, arguments, malformed):
    path = home / "settings.json"
    if malformed:
        path.write_text("{")
    else:
        path.unlink()
        path.mkdir()
    assert receiver.main(arguments) == 1
    stderr = capsys.readouterr().err
    assert "CAO settings.json could not be read" in stderr
    assert "telemetry is off" not in stderr
