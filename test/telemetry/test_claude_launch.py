"""A Claude Code launch with telemetry off, on and broken."""

import json
import os
import shlex
import socket
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cli_agent_orchestrator.models.terminal import Terminal
from cli_agent_orchestrator.providers import claude_code
from cli_agent_orchestrator.providers.manager import provider_manager
from cli_agent_orchestrator.services import settings_service
from cli_agent_orchestrator.services.config_service import ConfigService
from cli_agent_orchestrator.telemetry import coverage, intake
from cli_agent_orchestrator.telemetry import launch as telemetry

AGENT = "aaaa0001"
HOOK = '{"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "stop"}]}]}}'
FAKE = Path(__file__).with_name("fake_claude.py")


@pytest.fixture
def home(tmp_path, monkeypatch):
    cao, user, work = tmp_path / "cao", tmp_path / "user", tmp_path / "user/work"
    for folder in (cao, user / ".claude", work / ".claude"):
        folder.mkdir(parents=True)
    monkeypatch.setattr(intake, "TELEMETRY_DIR", cao / "telemetry")
    monkeypatch.setattr(settings_service, "SETTINGS_FILE", cao / "settings.json")
    monkeypatch.setattr(telemetry, "MANAGED_SETTINGS", (tmp_path / "managed-settings.json",))
    monkeypatch.setattr(telemetry.Path, "home", lambda: user)
    monkeypatch.setattr(claude_code, "stop_hook_settings", lambda name: HOOK)
    monkeypatch.setattr(telemetry, "pane_environment", lambda terminal_id: {})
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


def wait_for_receiver():
    end = time.monotonic() + 15
    while not intake.receiver_port():
        assert time.monotonic() < end, "no receiver"
        time.sleep(0.05)


async def launch(home, backend="tmux", hook=None):
    """Run the provider's real ``initialize`` and return the command that it types."""
    pane = MagicMock(name=backend)
    pane.get_pane_working_directory.return_value = str(home / "user/work")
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
    return pane.send_keys.call_args.args[2]


def settings_of(command):
    parts = shlex.split(command.split("; ", 1)[1])
    return parts[parts.index("--settings") + 1] if "--settings" in parts else None


@pytest.mark.asyncio
@pytest.mark.parametrize("used_before", [False, True])
async def test_off_is_the_default_and_reads_no_launch(home, monkeypatch, used_before):
    plain = claude_code.ClaudeCodeProvider(AGENT, "s", "w")._build_claude_command()
    if used_before:
        intake.TELEMETRY_DIR.mkdir(0o700)
        telemetry._register(AGENT, "claude_code", until=None)
    refuse = MagicMock(side_effect=AssertionError("not with telemetry off"))
    for owner, name in (
        (subprocess, "Popen"),
        (intake, "read_json"),
        (intake, "launches"),
        (intake, "prepare"),
        (intake, "receiver_port"),
        (telemetry, "existing_route"),
        (telemetry, "_end"),
    ):
        monkeypatch.setattr(owner, name, refuse)
    assert await launch(home) == plain
    assert settings_of(await launch(home, hook="demo")) == HOOK
    telemetry.note_unsupported(AGENT, "codex", "dev")
    provider_manager.cleanup_provider(AGENT)
    assert telemetry.coverage_of(AGENT) is None
    if not used_before:
        telemetry.look_after(refuse)
        assert not list((home / "cao").iterdir())  # No file, no folder, so no port either.
    refuse.assert_not_called()
    assert ConfigService.get("telemetry.enabled") is False
    fields = Terminal(id=AGENT, name="w", provider="claude_code", session_name="s").model_dump()
    assert "telemetry" not in fields


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["tmux", "herdr"])
async def test_on_from_the_launch_to_the_file(on, backend, monkeypatch):
    pytest.importorskip("opentelemetry.proto")
    from test.telemetry.fake_claude import url_of

    telemetry.look_after(set)
    wait_for_receiver()
    command = await launch(on, backend, hook="demo")
    path = Path(settings_of(command))
    data = json.loads(path.read_text())
    assert data["hooks"] == json.loads(HOOK)["hooks"]
    assert path.stat().st_mode & 0o777 == 0o600 and path.parent.stat().st_mode & 0o777 == 0o700
    key = url_of(path).split("/")[5]
    # A new server finds the running receiver; then the agent sends to the old address.
    lock = on / "cao/telemetry/receiver.lock"
    pid = lock.read_text()
    monkeypatch.setattr(telemetry, "NEW_LAUNCH_SECONDS", -1)
    monkeypatch.setattr(telemetry, "_child", None)
    telemetry.look_after(lambda: {AGENT})
    line = command.replace("; claude ", f"; {sys.executable} {shlex.quote(str(FAKE))} ")
    done = subprocess.run(["bash", "-c", line], capture_output=True, text=True, timeout=30)
    assert done.stdout == "fake claude ready\n" and done.returncode == 0
    assert telemetry.coverage_of(AGENT) == {"state": "received", "records": 3}
    assert lock.read_text() == pid
    provider_manager.cleanup_provider(AGENT)
    assert not path.exists()
    for file in (on / "cao").rglob("*"):  # The key was only in that one file.
        assert file.is_dir() or key not in file.read_text(), file
    assert key not in command


def put_settings(home, where, text):
    places = {
        "user": home / "user/.claude/settings.json",
        "project": home / "user/work/.claude/settings.json",
        "local": home / "user/work/.claude/settings.local.json",
        "managed": home / "managed-settings.json",
    }
    places[where].write_text(text)


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["user", "project", "local", "managed"])
@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ('{"env": {"OTEL_LOGS_EXPORTER": "otlp"}}', "set OTEL_LOGS_EXPORTER"),
        ('{"env": {"CLAUDE_CODE_ENABLE_TELEMETRY": "0"}}', "set CLAUDE_CODE_ENABLE_TELEMETRY"),
        ('{"otelHeadersHelper": "/x"}', "set otelHeadersHelper"),
        ('{"env": ["OTEL"]}', "can't be read"),
        ("{not json", "can't be read"),
        ('{"env": {"HTTP_PROXY": "http://proxy"}}', "a proxy is set"),
    ],
)
async def test_an_existing_or_unclear_route_is_kept(running, where, text, reason):
    put_settings(running, where, text)
    assert settings_of(await launch(running, hook="demo")) == HOOK
    found = telemetry.coverage_of(AGENT)
    assert found["state"] == "kept_elsewhere" and reason in found["reason"]


@pytest.mark.asyncio
async def test_the_proxy_check_reads_the_environment_of_the_pane(running, monkeypatch):
    monkeypatch.setattr(telemetry, "pane_environment", lambda name: {"http_proxy": "PLANT"})
    assert settings_of(await launch(running)) is None
    reason = "a proxy is set (http_proxy) and NO_PROXY does not name 127.0.0.1"
    assert telemetry.coverage_of(AGENT) == {"state": "kept_elsewhere", "reason": reason}
    # What cao-server itself has counts too: the environment of the pane may be unreadable.
    monkeypatch.setattr(telemetry, "pane_environment", lambda name: {})
    monkeypatch.setenv("HTTPS_PROXY", "PLANT")
    assert settings_of(await launch(running)) is None
    assert "HTTPS_PROXY" in telemetry.coverage_of(AGENT)["reason"]
    put_settings(running, "user", '{"env": {"NO_PROXY": "127.0.0.1"}}')
    assert settings_of(await launch(running)).endswith(".settings.json")


def test_the_environment_of_a_pane_is_found():
    environment = {**os.environ, "CAO_TERMINAL_ID": "abcd9999", "http_proxy": "p"}
    shell = subprocess.Popen(["sleep", "30"], env=environment)
    try:
        assert telemetry.pane_environment("abcd9999")["http_proxy"] == "p"
        assert telemetry.pane_environment("abcd9998") == {}
    finally:
        shell.kill()
        shell.wait()


@pytest.mark.asyncio
async def test_a_policy_that_only_blocks_hooks_does_not_stop_telemetry(running):
    put_settings(running, "managed", '{"allowManagedHooksOnly": true, "env": {"FOO": "1"}}')
    assert settings_of(await launch(running)).endswith(".settings.json")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("broken", "effect", "state"),
    [
        ("receiver_port", {"side_effect": OSError("/secret/path")}, "intake_unavailable"),
        ("route", {"side_effect": ValueError("x")}, "intake_unavailable"),
        ("prepare", {"side_effect": OSError("full")}, None),
        ("enabled", {"side_effect": RuntimeError("x")}, None),
    ],
)
async def test_broken_telemetry_never_fails_a_launch(running, caplog, broken, effect, state):
    with patch.object(intake, broken, **effect):
        assert settings_of(await launch(running, hook="demo")) == HOOK
    assert (telemetry.coverage_of(AGENT) or {}).get("state") == state
    assert "secret" not in caplog.text


@pytest.mark.asyncio
async def test_a_launch_never_waits_for_the_receiver_or_starts_it(on):
    """Also when another program has taken the port: nothing connects to it."""
    intake.prepare()
    with socket.socket() as other, patch.object(subprocess, "Popen", side_effect=AssertionError):
        other.bind((intake.HOST, intake.intake_port()))
        other.listen()
        with patch.object(telemetry.time, "sleep", side_effect=AssertionError("a wait")):
            assert settings_of(await launch(on, hook="demo")) == HOOK
        other.setblocking(False)
        with pytest.raises(BlockingIOError):
            other.accept()
    found = telemetry.coverage_of(AGENT)
    reason = "the receiver was not running at the launch"
    assert found == {"state": "intake_unavailable", "reason": reason}
    assert not list(intake.launches_dir().glob("*.settings.json"))


def test_a_dead_receiver_is_started_again_in_the_next_round(on):
    pytest.importorskip("opentelemetry.proto")
    lock, pids = on / "cao/telemetry/receiver.lock", []
    for _ in range(2):
        telemetry.look_after(set)
        wait_for_receiver()
        pids.append(lock.read_text().split()[0])
        telemetry._child.kill()
        telemetry._child.wait()
    assert pids[0] != pids[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("telemetry_on", [False, True])
async def test_the_launch_line_removes_the_switch_of_the_shell(running, telemetry_on):
    """So a route that is only in the shell is never active in a CAO pane, and none is taken over."""
    ConfigService.set("telemetry.enabled", telemetry_on)
    command = await launch(running)
    assert (settings_of(command) is not None) == telemetry_on
    command = command.replace("; claude ", "; env #")
    environment = {"CLAUDE_CODE_ENABLE_TELEMETRY": "1", "PATH": os.environ["PATH"], "A": "1"}
    done = subprocess.run(["bash", "-c", command], env=environment, capture_output=True, text=True)
    assert "A=1\n" in done.stdout and "TELEMETRY" not in done.stdout


def test_a_missing_extra_is_said_once(on, caplog):
    with patch.object(telemetry.importlib.util, "find_spec", side_effect=ModuleNotFoundError):
        telemetry.look_after(set)
        telemetry.look_after(set)
    assert caplog.text.count("pip install 'cli-agent-orchestrator[otel]'") == 1
    assert intake.receiver_port() is None and telemetry._problem == intake.NO_EXTRA


def test_a_round_ends_the_launches_whose_terminal_is_gone(running, monkeypatch):
    monkeypatch.setattr(coverage, "DRAIN_SECONDS", 0)
    long_ago = time.time() - 1_000
    for agent in (AGENT, "bbbb0002", "cccc0003"):
        telemetry._register(agent, "claude_code", key_sha256="x", until=None)
        if agent != "cccc0003":  # That one is new: its terminal may not be in the database yet.
            launch_file = intake.launches_dir() / f"{agent}.json"
            intake.write_json(launch_file, {**intake.read_json(launch_file), "started": long_ago})
    telemetry.look_after(lambda: {AGENT})
    ended = {agent: found["until"] is not None for agent, found in intake.launches()}
    assert ended == {AGENT: False, "bbbb0002": True, "cccc0003": False}
    # Telemetry is turned off: nobody reads these on the way any more, so the rounds clean up.
    ConfigService.set("telemetry.enabled", False)
    monkeypatch.setattr(intake, "receiver_port", lambda: None)
    monkeypatch.setattr(telemetry, "NEW_LAUNCH_SECONDS", -1)
    monkeypatch.setattr(intake, "LAST_WORD_SECONDS", -100)
    telemetry.look_after(set)
    assert not intake.launches_dir().exists()


def test_the_key_file_goes_also_if_the_record_is_broken(running, caplog):
    telemetry._register(AGENT, "claude_code", key_sha256="x", until=None)
    record, key = (intake.launches_dir() / f"{AGENT}{end}" for end in (".json", ".settings.json"))
    record.write_text("{broken")
    key.write_text("{}")
    telemetry.end_launch(AGENT)
    assert not key.exists() and record.read_text() == "{broken"  # Not written over.
    assert f"terminal {AGENT} not ended" in caplog.text


def test_session_status_shows_one_line():
    from click.testing import CliRunner

    from cli_agent_orchestrator.cli.commands import session

    target = {
        "id": AGENT,
        "status": "idle",
        "telemetry": {"state": "kept_elsewhere", "reason": "r"},
    }
    with (
        patch.object(session, "_get_terminal", return_value=target),
        patch.object(session, "_get_terminal_output", return_value={}),
    ):
        shown = CliRunner().invoke(session.status, ["s", "--terminal", AGENT]).output
    assert "Telemetry: kept elsewhere (r)\n" in shown
