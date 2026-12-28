"""The three commands for real (#1648): an empty home, a person at a terminal, a real server.

`init` is answered over a pseudo-terminal, `cao-server` is started on a free port while it waits,
and `launch --workplace` starts a stand-in agent in this session's private tmux. No real provider.
"""

import http.client
import json
import os
import pty
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from test.cli.test_workplace_init import _own_terminal, read_until

import pytest

TOKEN = "made-up-" + "for-this-test"
# `cao` as a person runs it, but without the managed Claude Code policy of the test's machine.
CAO = """
from cli_agent_orchestrator.utils import stop_hook
stop_hook.MANAGED_SETTINGS = ()
from cli_agent_orchestrator.cli.main import cli
cli(prog_name="cao")
"""
SETTINGS = "Apply these settings? [y/N]"
WAKES = "by itself? [y/N]"
# Draws an idle Claude Code screen, then runs the Stop hook from its `--settings` as Claude Code
# would at the end of a turn, until the hook hands over work.
CLAUDE = """#!{python}
import json, os, subprocess, sys, time
if "--settings" not in sys.argv:
    print("2.1.200 (Claude Code)")
    sys.exit()
rule = "\u2500" * 60
print("Claude Code v2.1.200\\n\\n" + rule + "\\n\u276f \\n" + rule, flush=True)
settings = json.loads(sys.argv[sys.argv.index("--settings") + 1])
command = settings["hooks"]["Stop"][0]["hooks"][0]["command"]
seen = []
while True:
    done = subprocess.run(
        ["/bin/sh", "-c", command],
        input=json.dumps(dict(stop_hook_active=False)),
        env=dict(os.environ, CAO_HOOK_DEBUG="1"),
        capture_output=True,
        text=True,
    )
    seen.append([done.returncode, done.stdout, done.stderr])
    with open({log!r} + ".new", "w") as log:
        json.dump(seen, log)
    os.replace({log!r} + ".new", {log!r})
    time.sleep(3600 if done.stdout else 1)
"""


class Machine:
    """A home, a project folder, a free port, and the processes a person starts there."""

    def __init__(self, tmp_path):
        self.home, self.folder = tmp_path / "home", tmp_path / "project"
        self.home.mkdir()
        self.folder.mkdir()
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        kept = {k: v for k, v in os.environ.items() if not k.startswith("CAO_")}
        self.env = kept | {"HOME": str(self.home), "CAO_API_PORT": str(self.port)}
        self.running = []

    def init(self, wakes):
        """Answer `init` up to the point where it waits for the server."""
        process, terminal = self.type("workplace", "init", "demo")
        read_until(terminal, SETTINGS.encode())
        assert list(self.home.iterdir()) == []
        os.write(terminal, b"y\n")
        read_until(terminal, WAKES.encode())
        os.write(terminal, wakes)
        read_until(terminal, b"In a second terminal")
        return process, terminal

    def launch(self, *args):
        process, terminal = self.type("launch", "--agents", "code_supervisor", *args)
        read_until(terminal, b"Proceed?")
        os.write(terminal, b"y\n")
        return self.finish(process, terminal)

    def first_item(self, screen):
        """Run the two commands that the last screen of `init` prints, as they are."""
        commands = [line for line in screen.splitlines() if line.startswith("     cao backlog ")]
        assert [shlex.split(line)[2] for line in commands[:2]] == ["add", "approve"]
        for command in commands[:2]:
            process, terminal = self.type(*shlex.split(command)[1:])
            code, seen = self.finish(process, terminal)
            assert code == 0, seen

    def items(self):
        found = self.ask("GET", "/backlog/workplaces/demo/items")["items"]
        return {item["key"]: item["state"] for item in found}

    def conductor(self):
        """The binding, once the server's next pass has applied it."""
        return self.wait(
            lambda: self.ask("GET", "/backlog/workplaces/demo/conductor"),
            lambda found: found["conductor"] == "live",
        )["binding"]["terminal_id"]

    def wait(self, look, good, seconds=45):
        deadline = time.monotonic() + seconds
        while not good(found := look()):
            assert time.monotonic() < deadline, found
            time.sleep(0.2)
        return found

    def type(self, *args, early=b""):
        master, slave = pty.openpty()
        os.write(master, early)
        process = subprocess.Popen(
            [sys.executable, "-c", CAO, *args],
            env=self.env,
            cwd=self.folder,
            stdin=slave,
            stdout=slave,
            stderr=slave,
            start_new_session=True,
            preexec_fn=_own_terminal,
        )
        os.close(slave)
        self.running.append(process)
        return process, master

    def server(self, log):
        code = "from cli_agent_orchestrator.api.main import main; main()"
        process = subprocess.Popen(
            [sys.executable, "-c", code],
            env=self.env,
            cwd=self.home,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
        )
        self.running.append(process)
        return process

    def up(self):
        try:
            return self.request("GET", "/health", {})[0] == 200
        except OSError:
            return False

    def request(self, method, path, headers):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        try:
            connection.request(method, path, headers=headers)
            answer = connection.getresponse()
            return answer.status, answer.read()
        finally:
            connection.close()

    def ask(self, method, path):
        token = self.env.get("CAO_AUTH_LOCAL_TOKEN")
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        status, body = self.request(method, path, headers)
        assert status < 300, body
        return json.loads(body or b"null")

    def finish(self, process, master, until=b"\n"):
        seen = read_until(master, until)
        while True:
            try:
                more = os.read(master, 65536)
            except OSError:  # Linux: the other side is closed.
                break
            if not more:
                break
            seen += more
        os.close(master)
        return process.wait(30), seen.decode().replace("\r\n", "\n")


@pytest.fixture
def machine(tmp_path):
    found = Machine(tmp_path)
    yield found
    for process in reversed(found.running):
        if process.poll() is None:
            process.send_signal(signal.SIGTERM)
            try:
                process.wait(30)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(30)


pytestmark = pytest.mark.skipif(shutil.which("tmux") is None, reason="needs tmux")


def test_the_three_commands(machine, tmp_path):
    process, terminal = machine.init(wakes=b"n\n")
    settings = machine.home / ".aws" / "cli-agent-orchestrator" / "settings.json"
    assert json.loads(settings.read_text())["backlog"]["wake"] == {"mode": "dry_run"}
    with (tmp_path / "server.log").open("wb") as log:
        server = machine.server(log)
        code, seen = machine.finish(process, terminal, b"backlog_list")
        assert code == 0, seen
        assert machine.ask("GET", "/backlog/workplaces/demo")["root"] == str(machine.folder)
        machine.first_item(seen)
        machine.wait(machine.items, lambda found: found == {"first:hello": "ready"})

        launch = ("--provider", "mock_cli", "--headless", "--workplace", "demo")
        # Enter means yes at this question, so an early one must not count.
        process, terminal = machine.type(
            "launch", "--agents", "code_supervisor", *launch, early=b"\n"
        )
        read_until(terminal, b"Proceed?")
        os.write(terminal, b"n\n")
        code, seen = machine.finish(process, terminal, b"Error")
        assert code == 1 and "cancelled" in seen and machine.ask("GET", "/sessions") == []

        code, seen = machine.launch(*launch)
        assert code == 0, seen
        (session,) = machine.ask("GET", "/sessions")
        try:
            conductor = machine.conductor()
            assert conductor in seen

            process, terminal = machine.type("launch", "--agents", "code_supervisor", *launch)
            code, seen = machine.finish(process, terminal, b"Error")
            assert code == 1 and conductor in seen
            assert len(machine.ask("GET", "/sessions")) == 1

            # The server restarts where it can't see the conductor's tmux. The conductor still runs.
            server.terminate()
            server.wait(30)
            seeing = machine.env
            with tempfile.TemporaryDirectory(dir="/tmp") as elsewhere:
                machine.env = seeing | {"TMUX_TMPDIR": elsewhere}
                server = machine.server(log)
                machine.wait(machine.up, bool)
                process, terminal = machine.type("launch", "--agents", "code_supervisor", *launch)
                plan = read_until(terminal, b"Proceed?").decode()
                assert "can't find the session of the conductor" in plan and conductor in plan
                os.write(terminal, b"n\n")
                assert machine.finish(process, terminal, b"Error")[0] == 1
                binding = machine.ask("GET", "/backlog/workplaces/demo/conductor")["binding"]
                assert binding["terminal_id"] == conductor
            machine.env = seeing

            # A restart of the machine: tmux and the server are gone, the records stay.
            subprocess.run(
                ["tmux", "kill-session", "-t", session["name"]], env=machine.env, check=True
            )
            server.terminate()
            server.wait(30)
            machine.server(log)
            machine.wait(machine.up, bool)
            assert machine.ask("GET", "/backlog/workplaces/demo/conductor")["conductor"] == "live"
            code, seen = machine.launch(*launch)
            assert code == 0, seen
            machine.wait(machine.conductor, lambda found: found != conductor and found in seen)
        finally:
            for session in machine.ask("GET", "/sessions"):
                machine.ask("DELETE", f"/sessions/{session['name']}")


@pytest.mark.parametrize("token", [None, TOKEN])
def test_the_hook_that_launch_passes_hands_over_ready_work(machine, tmp_path, token):
    hooked = tmp_path / "hook.json"
    programs = tmp_path / "bin"
    programs.mkdir()
    (programs / "claude").write_text(CLAUDE.format(python=sys.executable, log=str(hooked)))
    (programs / "claude").chmod(0o755)
    machine.env |= {"PATH": f"{programs}:{machine.env['PATH']}", "SHELL": "/bin/bash"}
    if token:
        machine.env["CAO_AUTH_LOCAL_TOKEN"] = token
    process, terminal = machine.init(wakes=b"y\n")
    with (tmp_path / "server.log").open("wb") as log:
        machine.server(log)
        code, seen = machine.finish(process, terminal, b"backlog_list")
        assert code == 0 and TOKEN not in seen, seen
        if token:
            assert machine.request("GET", "/backlog/status", {})[0] == 401
        machine.first_item(seen)

        code, seen = machine.launch(
            "--provider", "claude_code", "--headless", "--workplace", "demo"
        )
        assert code == 0 and TOKEN not in seen, seen
        (session,) = machine.ask("GET", "/sessions")
        try:
            assert machine.conductor() in seen
            calls = machine.wait(
                lambda: json.loads(hooked.read_text()) if hooked.exists() else [["", "", ""]],
                lambda found: found[-1][1],
            )
            assert {code for code, _, _ in calls} == {0}
            answer = json.loads(calls[-1][1])
            assert answer["decision"] == "block" and "first:hello" in answer["reason"]
            assert not (machine.folder / ".claude").exists()
            user = machine.home / ".claude" / "settings.json"
            assert not user.exists() or "hooks" not in json.loads(user.read_text())
        finally:
            machine.ask("DELETE", f"/sessions/{session['name']}")
