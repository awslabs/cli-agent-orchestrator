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
from pathlib import Path

import pytest

pytest.importorskip("opentelemetry.proto")

from test.telemetry import fake_claude
from test.telemetry.fake_claude import export, send

from cli_agent_orchestrator.services import settings_service
from cli_agent_orchestrator.services.config_service import ConfigService
from cli_agent_orchestrator.telemetry import intake, receiver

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
    register()
    return tmp_path


def register(agent=AGENT, key=KEY, **more):
    digest = hashlib.sha256(key.encode()).hexdigest()
    facts = {"agent_profile": "dev", "key_sha256": digest, **more}
    intake._register(agent, "claude_code", **facts)


def url(agent=AGENT, key=KEY):
    return f"http://127.0.0.1:{intake.intake_port()}/ingest/{agent}/{key}/v1/logs"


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

    def start(wait=True):
        env = {**os.environ, "CAO_HOME_DIR": str(home)}
        command = [sys.executable, "-m", "cli_agent_orchestrator.telemetry.receiver"]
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
    send_response = receiver.Handler.send_response
    monkeypatch.setattr(
        receiver.Handler,
        "send_response",
        lambda self, code: (order.append(code), send_response(self, code)),
    )
    assert send(url(), export([0, 1]).SerializeToString()) == 200
    assert order == ["disk", 200] and numbers(home) == [0, 1]
    found = {
        a["key"]: a["value"] for a in lines(home)[0]["resourceLogs"][0]["resource"]["attributes"]
    }
    assert found["cao.terminal.id"] == {"stringValue": AGENT}
    assert found["cao.agent.profile"] == {"stringValue": "dev"}
    assert (home / "telemetry/records.jsonl").stat().st_mode & 0o777 == 0o600


def test_a_key_works_only_for_its_own_live_launch_and_only_to_add_logs(server, home):
    body = export([0]).SerializeToString()
    register("bbbb0002", "b" * 43)
    register("cccc0003", "c" * 43, ended=time.time() - intake.DRAIN_SECONDS - 1)
    register("dddd0004", "d" * 43, ended=time.time())
    assert send(url(key="x" * 43), body) == 403
    assert send(url("bbbb0002"), body) == 403  # Another launch's key.
    assert send(url("cccc0003", "c" * 43), body) == 403
    assert send(url().replace("/v1/logs", "/v1/traces"), body) == 403
    assert send(url("../../etc"), body) == 403
    assert not (home / "telemetry/records.jsonl").read_bytes()
    assert send(url("dddd0004", "d" * 43), body) == 200  # The last batch, during the drain.


def test_bad_and_large_requests_are_refused_and_nothing_is_stored(server, home, monkeypatch):
    monkeypatch.setattr(receiver, "MAX_BODY", 2_000)
    good = export([0]).SerializeToString()
    assert send(url(), b"\xff" * 50) == 400
    assert send(url(), good, **{"Content-Type": "application/json"}) == 415
    assert send(url(), good, **{"Content-Encoding": "br"}) == 415
    assert send(url(), gzip.compress(b"\0" * 1_000_000), **{"Content-Encoding": "gzip"}) == 413
    assert send(url(), gzip.compress(good)[:-9], **{"Content-Encoding": "gzip"}) == 400
    assert send(url(), b"\0" * 3_000) in (413, 0)  # 0: closed while the client still sends.
    assert send(url(), b"", **{"Content-Length": "9999"}) == 413  # Said, not read.
    assert not (home / "telemetry/records.jsonl").read_bytes()
    assert send(url(), gzip.compress(good), **{"Content-Encoding": "gzip"}) == 200
    assert send(url(), iter([good[:9], good[9:]])) == 200  # Chunked.
    assert numbers(home) == [0, 0]


def test_a_full_disk_is_a_retry_and_leaves_whole_lines(server, home, monkeypatch, capsys):
    body, write = export([0]).SerializeToString(), os.write
    assert send(url(), body) == 200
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
    monkeypatch.setattr(receiver, "CONNECTION_SECONDS", 0)
    server.tick()  # Housekeeping closes them.
    wait_for(lambda: not server.open)
    assert send(url(), export([0]).SerializeToString()) == 200
    for one in idle:
        one.close()


def test_files_are_bounded_in_size_and_number(home, monkeypatch):
    monkeypatch.setattr(receiver, "MAX_FILE", 250)
    monkeypatch.setattr(receiver, "MAX_FILES", 3)
    output = receiver.Output(home / "telemetry")
    for number in range(20):
        output.append(b"%0100d\n" % number)
    files = sorted((home / "telemetry").glob("records*.jsonl"))
    assert len(files) == 3 and all(f.stat().st_size <= 250 for f in files)
    assert (home / "telemetry/records.jsonl").read_bytes().endswith(b"19\n")
    (home / "telemetry/records.jsonl").unlink()  # A person removes it.
    output.append(b"next\n")
    assert (home / "telemetry/records.jsonl").read_bytes() == b"next\n"


def test_old_ended_launches_are_forgotten(server, home):
    register(ended=time.time() - intake.DRAIN_SECONDS - 1)
    server.tick()
    assert not list((home / "telemetry/launches").iterdir())


# ------------------------------------------------------------------ the process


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


def test_a_part_of_a_line_is_cut_at_the_next_start(home):
    path = home / "telemetry/records.jsonl"
    for whole in (b"", b'{"a":1}\n'):
        path.write_bytes(whole + b'{"b":' + b"x" * 100_000)
        receiver.Output(home / "telemetry")
        assert path.read_bytes() == whole


def test_one_receiver_per_home_and_it_ends_when_telemetry_is_off(process, home):
    first = process()
    second = process(wait=False)
    assert second.wait(15) == 0 and first.poll() is None
    assert intake.receiver_port() == intake.intake_port()
    register(ended=time.time())
    (home / "settings.json").write_text("{}")
    assert first.wait(15) == 0 and intake.receiver_port() is None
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
    assert "no receiver runs" in capsys.readouterr().err
    assert not list((home / "telemetry/launches").glob("*.settings.json"))


def test_only_a_live_process_that_holds_the_lock_is_the_receiver(home):
    path, me, dead = home / "telemetry/receiver.lock", os.getpid(), 2**22 + 1
    for pid, held, port in ((me, True, 4318), (me, False, None), (dead, True, None)):
        path.write_text(f"{pid} 4318")
        with path.open() as file:
            if held:
                fcntl.flock(file, fcntl.LOCK_EX)
            assert intake.receiver_port() == port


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
    later = time.time() + receiver.MANUAL_SECONDS + 60  # Its key and its file end by themselves.
    monkeypatch.setattr(receiver.time, "time", lambda: later)
    found = receiver.Receiver(0)
    assert found.launch_for(address[address.index("/ingest") :]) is None
    found.tick()
    found.server_close()
    assert not path.exists()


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
