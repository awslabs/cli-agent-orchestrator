"""A Claude Code launch with telemetry off, on and broken. The launch line runs in a real shell."""

import asyncio
import json
import re
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
from itertools import product
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cli_agent_orchestrator.backends.base import TerminalCleanupOutcome, TerminalCleanupResult
from cli_agent_orchestrator.models.terminal import Terminal
from cli_agent_orchestrator.providers import claude_code
from cli_agent_orchestrator.services import settings_service
from cli_agent_orchestrator.services.config_service import ConfigService
from cli_agent_orchestrator.telemetry import coverage, intake
from cli_agent_orchestrator.telemetry import launch as telemetry

AGENT = "aaaa0001"
HOOK = '{"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "stop"}]}]}}'
FAKE = Path(__file__).with_name("fake_claude.py")
# What it gets as settings, a file or a text, goes to $SEEN. Only words that every shell has.
CLAUDE = """#!/bin/sh
if [ "$1" = --version ]; then echo "$TEST_VERSION"; exit 0; fi
while [ $# -gt 0 ]; do [ "$1" = --settings ] && last=$2; shift; done
if [ -f "$last" ]; then read -r last < "$last" || :; fi
echo "$last" > "$SEEN"
"""


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Isolate the launch from the host CLI, settings and socket directory.

    :param tmp_path: Temporary root for the fake CLI and both homes.
    :param monkeypatch: Redirect the launch paths and disable the optional inbox by default.
    :returns: The temporary root.
    """
    cao, user, work = tmp_path / "cao", tmp_path / "user", tmp_path / "user/work"
    for folder in (cao, user / ".claude", work / ".claude"):
        folder.mkdir(parents=True)
    monkeypatch.setattr(intake, "TELEMETRY_DIR", cao / "telemetry")
    monkeypatch.setattr(settings_service, "SETTINGS_FILE", cao / "settings.json")
    monkeypatch.setattr(telemetry, "MANAGED_SETTINGS", (tmp_path / "managed-settings.json",))
    odd = tmp_path / "a \\n'home"  # The same folder, with a name that is easy to get wrong.
    odd.symlink_to(user)
    monkeypatch.setattr(telemetry.Path, "home", lambda: odd)
    monkeypatch.setattr(claude_code, "stop_hook_settings", lambda name: HOOK)
    monkeypatch.setattr(claude_code, "_prepare_socket", lambda _: None)
    tools = tmp_path / "bin"
    tools.mkdir()
    for name in ("env", "sed", "grep", "awk", "mv", "sh"):
        (tools / name).symlink_to(shutil.which(name))
    (tools / "claude").write_text(CLAUDE)
    (tools / "claude").chmod(0o700)
    for name in ("https_proxy", "http_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)
    return tmp_path


@pytest.fixture
def on(home, monkeypatch):
    started, start = [], subprocess.Popen

    def popen(*args, **kwargs):
        started.append(start(*args, **kwargs))
        return started[-1]

    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(telemetry, "_child", None)
    monkeypatch.setattr(telemetry, "_problem", None)
    ConfigService.set("telemetry.enabled", True)
    yield home
    for one in started:  # Every one, also after a failed test.
        one.kill()
        one.wait()


@pytest.fixture
def running(on, monkeypatch):
    """Telemetry is on, and a receiver seems to run."""
    monkeypatch.setattr(intake, "receiver_port", lambda: 4318)
    return on


def wait_for(check):
    end = time.monotonic() + 15
    while not check():
        assert time.monotonic() < end, "not in time"
        time.sleep(0.05)


def said():
    """The state of the agent, and why."""
    found = telemetry.coverage_of(AGENT)
    return found and (found["state"], found.get("reason"))


async def launch(home, hook=None, shell="bash", start_up=None, *, pane=None, **variables):
    """Run the provider's version probe and launch command in a real shell.

    :param home: Isolated root with a fake Claude executable.
    :param hook: Workplace for the optional Stop hook.
    :param shell: Name of the launch shell.
    :param start_up: Optional shell startup commands.
    :param pane: Backend double for observing the launch.
    :param variables: Extra shell environment variables.
    :returns: The launch line and the settings Claude received.
    """
    if pane is None:
        pane = MagicMock()
    seen = home / "seen"
    pane.get_pane_working_directory.return_value = str(Path.home() / "work")
    pane.get_pane_shell.return_value = shell
    environment = {"PATH": str(home / "bin"), "HOME": str(Path.home()), "SEEN": str(seen)}
    environment.update(variables)
    command = [shutil.which(shell.lstrip("-") or "none") or shutil.which("bash")]
    if start_up is not None:
        for name in ("rc", ".zshrc"):
            (home / name).write_text(start_up)
        environment.update(ENV=str(home / "rc"), ZDOTDIR=str(home))
        command += ["--rcfile", str(home / "rc")] if shell == "bash" else []
        command.append("-i")

    def type_in(session, window, line):
        """Expose shell output to the provider's pane probe.

        :param session: Target session name.
        :param window: Target window name.
        :param line: Command sent by the provider.
        """
        run = [*command, "-c", line]
        done = subprocess.run(run, env=environment, capture_output=True, text=True, timeout=30)
        assert done.returncode == 0 and "PLANT" not in done.stdout + done.stderr
        pane.get_history.return_value = done.stdout

    pane.send_keys.side_effect = type_in
    provider = claude_code.ClaudeCodeProvider(AGENT, "s", "w", stop_hook_workplace=hook)
    ready = AsyncMock(return_value=True)
    with (
        patch.object(claude_code, "get_backend", return_value=pane),
        patch.object(claude_code, "wait_for_shell", ready),
        patch.object(claude_code, "wait_until_status", ready),
        patch.object(provider, "_handle_startup_prompts", AsyncMock()),
        patch.object(provider, "wait_until_input_ready", ready),
        patch.object(provider, "_ensure_skip_bypass_prompt_setting"),
    ):
        assert await provider.initialize() is True
    pane.shell_baseline = provider.shell_baseline
    return pane.send_keys.call_args.args[2], json.loads(seen.read_text().strip() or "null")


def gone(monkeypatch, outcome=TerminalCleanupOutcome.ABSENT):
    """A backend that says this about every pane."""
    backend = MagicMock()
    backend.cleanup_terminal_exact.return_value = TerminalCleanupResult(outcome)
    monkeypatch.setattr(telemetry, "get_backend", lambda: backend)
    return backend.cleanup_terminal_exact


def keys():
    return [file for file in intake.launches_dir().glob("*.*.json") if "seen" not in file.name]


@pytest.mark.asyncio
@pytest.mark.parametrize("used_before", [False, True])
async def test_off_is_the_default_and_reads_no_launch(home, monkeypatch, used_before):
    plain = claude_code.ClaudeCodeProvider(AGENT, "s", "w")._build_claude_command()
    if used_before:
        intake.TELEMETRY_DIR.mkdir(0o700)
        telemetry._register(AGENT, "claude_code", until=None)
    refuse = MagicMock(side_effect=AssertionError("not with telemetry off"))
    for name in "read_json launches prepare receiver_port not_ready".split():
        monkeypatch.setattr(intake, name, refuse)
    for name in "start_receiver _register existing_route".split():
        monkeypatch.setattr(telemetry, name, refuse)
    assert await launch(home) == (plain, None)
    assert (await launch(home, hook="demo"))[1] == json.loads(HOOK)
    telemetry.note_unsupported(AGENT, "codex", "dev")
    assert telemetry.coverage_of(AGENT) is None
    if not used_before:
        telemetry.look_after(refuse)
        assert not list((home / "cao").iterdir())  # No file, no folder, so no port either.
    refuse.assert_not_called()
    assert ConfigService.get("telemetry.enabled") is False
    fields = Terminal(id=AGENT, name="w", provider="claude_code", session_name="s").model_dump()
    assert "telemetry" not in fields


@pytest.mark.asyncio
async def test_on_from_the_launch_to_the_file(on, monkeypatch):
    pytest.importorskip("opentelemetry.proto")
    from test.telemetry.fake_claude import url_of

    telemetry.look_after(set)
    wait_for(intake.receiver_port)
    fake = f'{shlex.quote(sys.executable)} {shlex.quote(str(FAKE))} "$@"; echo > "$SEEN"'
    (on / "bin/claude").write_text(f"#!/bin/sh\n{fake}\n")
    command, _ = await launch(on, hook="demo", shell="-bash")
    assert telemetry.coverage_of(AGENT) == {"state": "received", "records": 3}
    path = intake.launches_dir() / f"{AGENT}.settings.json"
    assert str(path) in command and keys() == [path]
    assert json.loads(path.read_text())["hooks"] == json.loads(HOOK)["hooks"]
    assert path.stat().st_mode & 0o777 == 0o600 and path.parent.stat().st_mode & 0o777 == 0o700
    key = url_of(path).split("/")[5]
    # A new server finds the running receiver.
    lock = on / "cao/telemetry/receiver.lock"
    line, child = lock.read_text(), telemetry._child
    monkeypatch.setattr(telemetry, "_child", None)
    telemetry.look_after(lambda: {AGENT})
    assert lock.read_text() == line and path.exists()
    gone(monkeypatch)
    child.kill()
    child.wait()
    telemetry.look_after(set)  # A dead receiver is started again.
    wait_for(intake.receiver_port)
    assert lock.read_text() != line and not path.exists()
    for file in (on / "cao").rglob("*"):  # The key was only in that one file.
        assert file.is_dir() or key not in file.read_text(), file
    assert key not in command


@pytest.mark.asyncio
@pytest.mark.parametrize("proxy", ["", "example.invalid"])
@pytest.mark.parametrize("version", ["2.1.223", "2.1.224"])
async def test_socket_and_stop_hook_survive_telemetry_shell_check(
    running, monkeypatch, proxy, version
):
    """Keep the inbox and hook in both private files the shell can select.

    :param running: Isolated home with a telemetry receiver.
    :param monkeypatch: Reserve a deterministic socket path.
    :param proxy: A proxy blocks the telemetry route in the launch shell.
    :param version: The last unsupported or first supported inbox version.
    """
    path = running / "worker.sock"
    monkeypatch.setattr(claude_code, "_prepare_socket", lambda _: path)
    command, got = await launch(running, hook="demo", http_proxy=proxy, TEST_VERSION=version)
    assert command.count("--settings ") == 1
    assert ("--messaging-socket-path" in command) == (version == "2.1.224")
    assert got["hooks"] == json.loads(HOOK)["hooks"]
    if version == "2.1.224":
        assert got["crossSessionInbound"] == "accept"
    else:
        assert "crossSessionInbound" not in got
    assert ("env" in got) == (not proxy)


@pytest.mark.asyncio
async def test_a_telemetry_launch_settles_and_keeps_the_exit_guard(running):
    pane = MagicMock()
    pane.get_pane_current_command.side_effect = ["bash", "claude"]
    await launch(running, pane=pane, http_proxy="example.invalid")
    assert said() == ("kept_elsewhere", telemetry.OTHER_ROUTE)
    assert not (intake.launches_dir() / f"{AGENT}.key.json").exists()
    assert pane.shell_baseline == "bash"


HOW = ("missing", "false", "true")  # What stands in its place.
START_UP = {
    "nothing": ("", True),
    "a proxy": ("export http_proxy=PLANT", False),
    "a proxy for all": ("export ALL_PROXY=PLANT", False),
    "a proxy with a way around": ("export HTTPS_PROXY=PLANT NO_PROXY=x,127.0.0.1", True),
    "one of two lists": ("export https_proxy=PLANT NO_PROXY=127.0.0.1 no_proxy=x", False),
    "a similar address": ("export http_proxy=PLANT NO_PROXY=127.0.0.10,127x0.0.1", False),
    "a list with a name in mixed case": ("export http_proxy=PLANT No_Proxy=127.0.0.1", False),
    "a list with a tab": ("export http_proxy=PLANT NO_PROXY='x\t127.0.0.1'", True),
    "a list in another value": ("export http_proxy=PLANT X='\nNO_PROXY=127.0.0.1\n'", False),
    "another home": ("export HOME=/PLANT", False),
    "no home": ("unset HOME", False),
    "a line break more": ('export HOME="$HOME\n"', False),
    "a test that always holds": ("export http_proxy=PLANT; alias [=true test=true", False),
    "a trace": ("export HOME=/PLANT; set -x", False),
    "another folder": ("export CLAUDE_CONFIG_DIR=/PLANT", True),  # The line has always unset it.
    "it stays": ("export CLAUDE_CONFIG_DIR=/PLANT; grep() { :; }", False),
    "the switch stays": ("export CLAUDE_CODE_ENABLE_TELEMETRY=1; grep() { :; }", False),
    "other words": ("alias awk=true mv=true env=true; mv() { :; }; awk() { echo PLANT; }", True),
    "command is replaced": ("command() { :; }", False),
    **{f"{name} {how}": ("set -e", name == "env") for name in ("awk", "mv", "env") for how in HOW},
}


@pytest.mark.asyncio
@pytest.mark.parametrize("shell", telemetry.SHELLS)
@pytest.mark.parametrize("name", START_UP)
async def test_the_agents_own_shell_decides(running, shell, name):
    """Claude Code starts with the Stop hook in every case, with the key only on a free way."""
    if not shutil.which(shell):
        pytest.skip(f"no {shell} here")
    start_up, free = START_UP[name]
    program, _, how = name.partition(" ")
    if how in HOW:  # The check doesn't use ``env``. A ``mv`` that does nothing moves no key.
        (running / "bin" / program).unlink()
        if how != "missing":
            (running / "bin" / program).symlink_to(shutil.which(how))
    _, got = await launch(running, hook="demo", shell=shell, start_up=start_up)
    assert got["hooks"] == json.loads(HOOK)["hooks"] and ("env" in got) == free
    assert said() == (("waiting", None) if free else ("kept_elsewhere", telemetry.OTHER_ROUTE))
    path = intake.launches_dir() / f"{AGENT}.settings.json"
    assert keys() == [path] and ("/ingest/" in path.read_text()) == free


LISTS = ("", "x", "127.0.0.1", "127.0.0.10", "*", "x,*", "*,", " \t*\n", ",,127.0.0.1")
LISTS += tuple(f"x{space}127.0.0.1{space}y" for space in " \t\n\r\f\v,;")


@pytest.mark.parametrize("proxy", ["http_proxy", "HTTPS_PROXY", "all_proxy"])
@pytest.mark.parametrize("name", ["no_proxy", "NO_PROXY", "No_Proxy", "nO_pROXY"])
def test_the_shell_and_python_have_one_proxy_rule(name, proxy):
    """The line that the agent's shell runs, and ``--connect-claude``, on the same variables."""
    for text, more in product(LISTS, ({}, {"NO_PROXY": "127.0.0.1"}, {"no_proxy": "x"})):
        variables = {proxy: "PLANT", **more, name: text}
        command = [shutil.which("awk"), telemetry._CHECK, "/home"]
        status = subprocess.run(command, env={"HOME": "/home", **variables}).returncode
        assert status == (1 if intake.proxies_in_the_way(variables) else 7), variables


@pytest.mark.asyncio
@pytest.mark.parametrize("shell", ["fish", "tcsh", ""])
async def test_another_shell_keeps_its_usual_launch(running, shell):
    command, got = await launch(running, shell=shell)
    plain = claude_code.ClaudeCodeProvider(AGENT, "s", "w")._build_claude_command()
    assert (command, got) == (plain, None)
    assert said() == ("unsupported", telemetry.OTHER_SHELL) and not keys()


@pytest.mark.asyncio
async def test_the_longer_line_is_no_screen_of_claude_code(running):
    """However the terminal wraps it, it says no more than the line without telemetry."""
    command, _ = await launch(running, hook="demo")
    ConfigService.set("telemetry.enabled", False)
    plain, _ = await launch(running, hook="demo")
    provider = claude_code.ClaudeCodeProvider(AGENT, "s", "w")

    def status(line, width):
        shown = "user@host:~$ " + line
        return provider.get_status(
            "\n".join(shown[at : at + width] for at in range(0, len(shown), width))
        )

    for width in range(20, 260):
        assert status(command, width) == status(plain, width), width


PLACES = {
    "user/.claude/settings.json": "the user settings",
    "user/work/.claude/settings.json": "the project settings",
    "user/work/.claude/settings.local.json": "the local settings",
    "managed-settings.json": "the managed policy",
    "managed-settings.d/10-x.json": "the managed policy",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("where", PLACES)
@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ('{"env": {"OTEL_LOGS_EXPORTER": "PLANT"}}', "set up telemetry"),
        ('{"env": {"OTEL_PLANT": "x"}}', "set up telemetry"),
        ('{"env": {"CLAUDE_CODE_ENABLE_TELEMETRY": "0"}}', "set up telemetry"),
        ('{"otelHeadersHelper": "/PLANT"}', "set up telemetry"),
        ('{"env": ["OTEL"]}', "can't be read"),
        ("{not json", "can't be read"),
        ('{"env": {"HTTP_PROXY": "http://PLANT"}}', "set a proxy"),
        ('{"env": {"no_proxy": "PLANT"}}', "set a proxy"),
        ('{"allowManagedHooksOnly": true, "env": {"FOO": "1"}}', None),
    ],
)
async def test_an_existing_or_unclear_route_is_kept(running, where, text, reason):
    """The reason is one of a few fixed texts: it goes to the file and to the screen."""
    (running / where).parent.mkdir(exist_ok=True)
    (running / where).write_text(text)
    command, got = await launch(running, hook="demo")
    assert ("env" in got) == ("awk" in command) == bool(keys()) == (reason is None)
    assert got["hooks"] == json.loads(HOOK)["hooks"]
    assert said() == (
        ("kept_elsewhere", f"{PLACES[where]} {reason}") if reason else ("waiting", None)
    )


def test_a_route_name_is_found_as_by_the_old_pattern():
    old = re.compile(
        r"(OTEL_|CLAUDE_CODE_OTEL_|(CLAUDE_CODE_)?(ENABLE|ENHANCED)_\w*TELEMETRY|\w*BETA_TRACING)\w*"
    )
    parts = "OTEL CLAUDE_CODE ENABLE ENHANCED TELEMETRY BETA_TRACING X é - \n".split(" ")
    names = [
        sep.join(some) + end
        for length in range(5)
        for some in product(parts, repeat=length)
        for sep in ("", "_")
        for end in ("", "_")
    ]
    names += ["otel_x", "Enable_TELEMETRY", "ENABLE_TELEMETR", "OTEL_x\n", "ENABLE_ TELEMETRY"]
    found = [name for name in names if telemetry._names_route(name)]
    assert found == [name for name in names if old.fullmatch(name)]
    assert 0 < len(found) < len(names)


@pytest.mark.parametrize("start", ["", "ENABLE_", "CLAUDE_CODE_ENHANCED_"])
@pytest.mark.parametrize("word", ["BETA_TRACING", "TELEMETRY"])
def test_a_crafted_name_in_a_project_costs_no_time(running, start, word):
    name = start + word * (telemetry.MAX_SETTINGS_BYTES // len(word) - 10) + "-"
    path = running / "user/work/.claude/settings.json"
    path.write_text(json.dumps({"env": {name: "1"}}))
    begin = time.process_time()
    assert telemetry.existing_route(str(Path.home() / "work")) is None
    assert time.process_time() - begin < 2  # The time of the old pattern grew with the square.


@pytest.mark.asyncio
async def test_a_policy_folder_that_can_not_be_listed_is_unclear(running):
    (running / "managed-settings.d").symlink_to("managed-settings.d")
    assert (await launch(running))[1] is None
    assert said() == ("kept_elsewhere", "the managed policy can't be read")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("broken", "effect", "state"),
    [
        ("receiver_port", {"side_effect": OSError("/PLANT/path")}, "intake_unavailable"),
        ("route", {"side_effect": ValueError("PLANT")}, "intake_unavailable"),
        ("prepare", {"side_effect": OSError("PLANT")}, None),
        ("enabled", {"side_effect": RuntimeError("PLANT")}, None),
    ],
)
async def test_broken_telemetry_never_fails_a_launch(running, caplog, broken, effect, state):
    with patch.object(intake, broken, **effect):
        assert (await launch(running, hook="demo"))[1] == json.loads(HOOK)
    assert (said() or [None])[0] == state and not keys()
    assert "PLANT" not in caplog.text + str(said()) and "not set up" in caplog.text


@pytest.mark.asyncio
async def test_a_launch_never_waits_for_the_receiver_or_starts_it(on):
    """Also when another program has taken the port: nothing connects to it."""
    intake.prepare()
    start = MagicMock(side_effect=AssertionError)
    with (
        socket.socket() as other,
        patch.object(telemetry, "start_receiver", start),
        patch.object(telemetry, "existing_route", start),  # No other work, either.
    ):
        other.bind((intake.HOST, intake.intake_port()))
        other.listen()
        assert (await launch(on, hook="demo"))[1] == json.loads(HOOK)
        other.setblocking(False)
        with pytest.raises(BlockingIOError):
            other.accept()
    start.assert_not_called()
    assert said() == ("intake_unavailable", "the receiver was not running at the launch")
    assert not keys()


@pytest.mark.asyncio
@pytest.mark.parametrize("stuck", ["existing_route", "_register", "enabled"])
async def test_a_slow_setup_is_left_behind_and_leaves_no_key(running, monkeypatch, stuck):
    owner = intake if stuck == "enabled" else telemetry
    go, work = threading.Event(), getattr(owner, stuck)

    def slow(*args, **more):
        assert go.wait(20)
        return work(*args, **more)

    monkeypatch.setattr(owner, stuck, slow)
    monkeypatch.setattr(telemetry, "PREPARE_SECONDS", 0.2)
    start = time.monotonic()
    command, got = await launch(running, hook="demo")
    assert time.monotonic() - start < 5 and got == json.loads(HOOK) and "awk" not in command
    go.set()
    wait_for(lambda: said() == ("intake_unavailable", telemetry.TOO_SLOW))
    assert not keys() and "key_sha256" not in dict(intake.launches())[AGENT]


@pytest.mark.asyncio
async def test_a_late_thread_with_telemetry_off_writes_nothing(home, monkeypatch):
    go, late, enabled = threading.Event(), [], intake.enabled

    def slow(**more):
        assert go.wait(20)
        late.append(enabled(**more))
        return late[-1]

    monkeypatch.setattr(intake, "enabled", slow)
    monkeypatch.setattr(telemetry, "PREPARE_SECONDS", 0.2)
    assert (await launch(home, hook="demo"))[1] == json.loads(HOOK)
    assert not late  # The launch did not wait for it.
    go.set()
    await asyncio.get_running_loop().shutdown_default_executor()
    assert late == [False] and not list((home / "cao").iterdir())


@pytest.mark.asyncio
async def test_a_late_attempt_leaves_a_newer_one_alone(running, monkeypatch):
    go, answers = threading.Event(), iter([lambda: go.wait(20), lambda: None])
    monkeypatch.setattr(telemetry, "existing_route", lambda _: next(answers)() and None)
    monkeypatch.setattr(telemetry, "PREPARE_SECONDS", 0.2)
    assert (await launch(running))[1] is None
    assert "env" in (await launch(running))[1]
    before = [(file, file.read_text()) for file in intake.launches_dir().iterdir()]
    go.set()
    await asyncio.get_running_loop().shutdown_default_executor()
    assert [(file, file.read_text()) for file in intake.launches_dir().iterdir()] == before


@pytest.mark.asyncio
async def test_another_version_of_the_receiver_gets_no_agent(on, monkeypatch):
    monkeypatch.setattr(intake, "_receiver", lambda: (4318, False))
    assert (await launch(on))[1] is None  # Before the first round, too.
    assert said() == ("intake_unavailable", intake.OTHER_VERSION)
    telemetry.look_after(set)
    (intake.launches_dir() / f"{AGENT}.json").unlink()
    ConfigService.set("telemetry.enabled", False)
    telemetry.look_after(set)
    assert telemetry._child is None and intake.launches_dir().exists()  # It still uses the folder.


@pytest.mark.asyncio
@pytest.mark.parametrize("telemetry_on", [False, True])
async def test_the_launch_line_removes_the_switch_of_the_shell(running, telemetry_on):
    """So a route that is only in the shell is never active in a CAO pane, and none is taken over."""
    ConfigService.set("telemetry.enabled", telemetry_on)
    (running / "bin/claude").write_text('#!/bin/sh\nenv > "$SEEN.env"; echo > "$SEEN"\n')
    command, _ = await launch(running, CLAUDE_CODE_ENABLE_TELEMETRY="1", A="1")
    assert ("--settings" in command) == telemetry_on
    environment = (running / "seen.env").read_text()
    assert "A=1\n" in environment and "TELEMETRY" not in environment


def test_a_missing_extra_is_said_once(on, caplog):
    with patch.object(telemetry.importlib.util, "find_spec", side_effect=ModuleNotFoundError):
        telemetry.look_after(set)
        telemetry.look_after(set)
    assert caplog.text.count("pip install 'cli-agent-orchestrator[otel]'") == 1
    assert intake.receiver_port() is None and telemetry._problem == intake.NO_EXTRA


@pytest.mark.asyncio
async def test_a_receiver_that_ends_at_once_is_said_once(on, monkeypatch, caplog):
    pytest.importorskip("opentelemetry.proto")
    monkeypatch.setattr(telemetry.sys, "executable", shutil.which("false"))
    children = []
    for _ in range(3):  # Each round starts a new one.
        telemetry.look_after(set)
        children.append(telemetry._child)
        children[-1].wait()
    assert len(set(children)) == 3 and caplog.text.count(telemetry.ENDED) == 1
    await launch(on)
    assert said() == ("intake_unavailable", telemetry.ENDED)


def test_a_round_ends_the_launches_whose_pane_is_proven_gone(running, monkeypatch):
    monkeypatch.setattr(coverage, "DRAIN_SECONDS", 0)
    for agent in (AGENT, "bbbb0002"):
        telemetry._register(agent, "claude_code", key_sha256="x", until=None)
        for end in ("key", "settings"):
            intake.write_json(telemetry._file(agent, end), {})

    def ended():
        return [agent for agent, found in intake.launches() if found["until"] is not None]

    # The row went, but the pane could not be closed: the agent still works, and so does its key.
    for outcome in (TerminalCleanupOutcome.UNKNOWN, TerminalCleanupOutcome.STILL_PRESENT):
        look = gone(monkeypatch, outcome)
        telemetry.look_after(lambda: {AGENT})
        look.assert_called_once_with("bbbb0002", close=False)
        assert not ended() and len(keys()) == 4
    look = gone(monkeypatch)
    telemetry.look_after(lambda: {AGENT})
    assert ended() == ["bbbb0002"] and len(keys()) == 2
    telemetry.look_after(lambda: {AGENT})
    assert look.call_count == 1  # Nobody looks at an ended launch again.
    ConfigService.set("telemetry.enabled", False)
    monkeypatch.setattr(intake, "receiver_port", lambda: None)
    monkeypatch.setattr(intake, "LAST_WORD_SECONDS", -100)
    telemetry.look_after(set)
    assert not intake.launches_dir().exists()


@pytest.mark.parametrize("error", [intake.NotPrivate("/PLANT is open"), OSError(13, "PLANT")])
def test_why_the_receiver_can_not_start_is_a_fixed_text(on, monkeypatch, caplog, error):
    with patch.object(telemetry, "start_receiver", side_effect=error):
        telemetry.look_after(set)
    assert "PLANT" not in telemetry._problem and telemetry._problem in caplog.text
    assert ("/PLANT is open" in caplog.text) == isinstance(error, intake.NotPrivate)


def test_session_status_shows_one_line():
    from click.testing import CliRunner

    from cli_agent_orchestrator.cli.commands import session

    found = {"state": "kept_elsewhere", "reason": "r"}
    target = {"id": AGENT, "status": "idle", "telemetry": found}
    with (
        patch.object(session, "_get_terminal", return_value=target),
        patch.object(session, "_get_terminal_output", return_value={}),
    ):
        shown = CliRunner().invoke(session.status, ["s", "--terminal", AGENT]).output
    assert "Telemetry: kept elsewhere (r)\n" in shown
