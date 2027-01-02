"""`stop_hook_workplace` on POST /sessions (#1648): from the request to Claude Code's arguments."""

import json
import os
import shlex
import subprocess
from unittest.mock import AsyncMock, patch

import pytest

from cli_agent_orchestrator.models.agent_profile import AgentProfile
from cli_agent_orchestrator.models.terminal import Terminal
from cli_agent_orchestrator.providers import claude_code
from cli_agent_orchestrator.providers.claude_code import ClaudeCodeProvider
from cli_agent_orchestrator.providers.manager import ProviderManager
from cli_agent_orchestrator.services import session_service, terminal_service

TERMINAL = f"{0x1A2B3C4D:08x}"
STUB = Terminal(
    id=TERMINAL, name="w", session_name="s", provider="claude_code", agent_profile="dev"
)


@pytest.fixture
def hook(tmp_path, monkeypatch):
    """Install a fake Stop hook and isolate the provider's temporary files.

    :param tmp_path: Private installation directory.
    :param monkeypatch: Redirect the provider and hook environment.
    :returns: Executable hook path.
    """
    from cli_agent_orchestrator.utils import stop_hook

    monkeypatch.setattr(claude_code, "CAO_HOME_DIR", tmp_path)
    program = tmp_path / "a dir" / "cao-stop-hook"
    program.parent.mkdir()
    program.write_text('#!/bin/sh\necho "$CAO_API_HOST $CAO_API_PORT $*"\nexit 2\n')
    program.chmod(0o755)
    monkeypatch.setattr(stop_hook.sys, "executable", str(program.with_name("python")))
    for name in ("CAO_API_HOST", "CAO_HOME_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CAO_API_PORT", "4567")
    return program


@pytest.fixture
def create():
    with patch(
        "cli_agent_orchestrator.api.main.session_service.create_session",
        new=AsyncMock(return_value=STUB),
    ) as found:
        yield found


def post(client, body, **params):
    params = {"agent_profile": "dev", "provider": "claude_code"} | params
    return client.post("/sessions", params=params, json=body)


# ------------------------------------------------------------------ the request


def test_the_opt_in_reaches_the_service_only_when_sent(client, hook, create):
    assert post(client, {"stop_hook_workplace": "demo"}).status_code == 201
    assert create.call_args.kwargs["stop_hook_workplace"] == "demo"
    assert post(client, {}).status_code == 201
    assert "stop_hook_workplace" not in create.call_args.kwargs


@pytest.mark.parametrize("slug", ["", "Demo", "a b", "x;id", "x" * 65, "demo\n", 1])
def test_a_name_outside_the_slug_rule_is_refused(client, hook, create, slug):
    assert post(client, {"stop_hook_workplace": slug}).status_code == 422
    create.assert_not_called()


@pytest.mark.parametrize(
    ("body", "params"),
    [
        ({}, {"caller_id": TERMINAL}),
        ({"launched_from_terminal_id": TERMINAL}, {}),
        ({"caller_ceiling": ["fs_read"]}, {}),
        ({}, {"provider": "codex"}),
    ],
)
def test_only_an_operator_and_only_claude_code(client, hook, create, body, params):
    answer = post(client, {"stop_hook_workplace": "demo"} | body, **params)
    assert answer.status_code == 400 and "stop_hook_workplace" in answer.json()["detail"]
    create.assert_not_called()


@pytest.mark.parametrize(("provider", "status"), [("claude_code", 201), ("codex", 400)])
def test_the_profiles_provider_counts_when_none_is_sent(client, hook, create, provider, status):
    with patch("cli_agent_orchestrator.api.main.resolve_provider", return_value=provider):
        answer = client.post(
            "/sessions", params={"agent_profile": "dev"}, json={"stop_hook_workplace": "demo"}
        )
    assert answer.status_code == status


def test_an_install_without_the_program_is_refused(client, hook, create):
    hook.unlink()
    assert post(client, {"stop_hook_workplace": "demo"}).status_code == 400
    create.assert_not_called()


# ------------------------------------------------------------------ the services


@pytest.mark.asyncio
async def test_the_session_service_passes_it_on_only_when_set(monkeypatch):
    create = AsyncMock(return_value=STUB)
    monkeypatch.setattr(session_service, "create_terminal", create)
    await session_service.create_session("claude_code", "dev", stop_hook_workplace="demo")
    assert create.call_args.kwargs["stop_hook_workplace"] == "demo"
    await session_service.create_session("claude_code", "dev")
    assert "stop_hook_workplace" not in create.call_args.kwargs


def test_a_retry_with_another_hook_is_another_request():
    base = dict.fromkeys(
        ("provider", "agent_profile", "session_name", "working_directory", "caller_id", "model")
        + ("engine", "allowed_tools", "env_vars", "resume_session_id", "initial_message")
        + ("initial_message_orchestration_type",)
    )
    prints = [
        terminal_service._request_fingerprint(**base, use_worktree=False, **extra)
        for extra in ({}, {"stop_hook_workplace": "a"}, {"stop_hook_workplace": "b"})
    ]
    assert len(set(prints)) == 3
    assert prints[0] == terminal_service._request_fingerprint(
        **base, use_worktree=False, stop_hook_workplace=None
    )


# ------------------------------------------------------------------ the provider


def command(profile=None, socket_path=None, **kwargs):
    """Build the launch with a deterministic socket choice.

    :param profile: Optional agent profile.
    :param socket_path: Inbox location, or None for terminal paste.
    :param kwargs: Provider options.
    :returns: Claude Code arguments.
    """
    provider = ClaudeCodeProvider(TERMINAL, "s", "w", "dev", ["*"], **kwargs)
    with patch.object(claude_code, "_prepare_socket", return_value=socket_path):
        return shlex.split(provider._build_claude_command(profile).split("; ", 1)[1])


PROFILES = {
    "full": AgentProfile(name="dev", description="d", system_prompt="p"),
    "native": AgentProfile(name="dev", description="d", native_agent="n"),
    "none": None,
}


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize("socket_enabled", [False, True])
def test_claude_code_gets_the_hook_once_and_nothing_else_changes(hook, profile, socket_enabled):
    """Adding the Stop hook preserves the inbox settings and other launch flags.

    :param hook: Isolated hook program.
    :param profile: Profile routing case.
    :param socket_enabled: Whether the launch requests a socket.
    """
    socket_path = hook.parent / "inbox.sock" if socket_enabled else None
    plain = command(PROFILES[profile], socket_path)
    found = command(PROFILES[profile], socket_path, stop_hook_workplace="demo")
    at = found.index("--settings")
    settings = json.loads(found[at + 1])
    assert plain.count("--settings") == int(socket_enabled)
    if socket_enabled:
        assert plain[plain.index("--messaging-socket-path") + 1] == str(socket_path)
        assert json.loads(plain[at + 1]) == {"crossSessionInbound": "accept"}
        assert settings.pop("crossSessionInbound") == "accept"
        del plain[at : at + 2]
    assert found[:at] + found[at + 2 :] == plain and found.count("--settings") == 1
    ((entry,),) = [group["hooks"] for group in settings["hooks"]["Stop"]]
    assert list(settings) == ["hooks"] and list(settings["hooks"]) == ["Stop"]
    assert (entry["type"], entry["timeout"]) == ("command", 10)


@pytest.mark.parametrize("missing", [False, True])
def test_the_command_runs_this_installs_program_and_always_exits_0(hook, missing):
    """Run the hook without a socket even when its program disappears.

    :param hook: Isolated hook program.
    :param missing: Whether to remove the executable before invocation.
    """
    found = command(socket_path=None, stop_hook_workplace="demo")
    settings = json.loads(found[found.index("--settings") + 1])
    line = settings["hooks"]["Stop"][0]["hooks"][0]["command"]
    if missing:
        hook.unlink()
    env = {k: v for k, v in os.environ.items() if not k.startswith("CAO_")}
    done = subprocess.run(["/bin/sh", "-c", line], capture_output=True, text=True, env=env)
    assert done.returncode == 0
    assert done.stdout == ("" if missing else " 4567 --workplace demo\n")


def test_the_manager_gives_it_to_claude_code(hook):
    manager = ProviderManager()
    made = manager.create_provider(
        "claude_code", TERMINAL, "s", "w", "dev", stop_hook_workplace="demo"
    )
    assert "--workplace demo" in made._build_claude_command(None)


def test_the_program_of_another_install_is_not_used(hook, monkeypatch, tmp_path):
    from cli_agent_orchestrator.utils import stop_hook

    assert stop_hook.find_stop_hook() == str(hook)
    monkeypatch.setattr(stop_hook, "BUILT_PATHS", frozenset())
    assert stop_hook.find_stop_hook() is None
    monkeypatch.undo()
    monkeypatch.setenv("PATH", str(hook.parent))
    monkeypatch.setattr(stop_hook.sys, "executable", str(tmp_path / "python"))
    assert stop_hook.find_stop_hook() is None
    monkeypatch.setattr(stop_hook.sys, "executable", "")
    assert stop_hook.find_stop_hook() is None
