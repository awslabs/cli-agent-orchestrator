"""Launch settings reach the provider command without starting a provider."""

import shlex
from unittest.mock import AsyncMock, Mock

import pytest

from cli_agent_orchestrator.models.agent_profile import AgentProfile, ContainerConfig
from cli_agent_orchestrator.providers import claude_code, codex
from cli_agent_orchestrator.services import terminal_service


@pytest.fixture(autouse=True)
def server_defaults(monkeypatch):
    defaults = {}
    monkeypatch.setattr(claude_code, "get_server_settings", lambda: defaults)
    monkeypatch.setattr(codex, "get_server_settings", lambda: defaults)
    return defaults


def _profile(**fields):
    return AgentProfile(name="worker", description="Worker", **fields)


@pytest.mark.parametrize("native_agent", [None, "native-worker"])
def test_claude_profile_ttl_overrides_server_and_inherits_server_limit(
    native_agent, server_defaults
):
    server_defaults.update(claude_prompt_cache_ttl="1h", claude_auto_compact_tokens=200000)
    profile = _profile(native_agent=native_agent, claudeConfig={"prompt_cache_ttl": "5m"})
    provider = claude_code.ClaudeCodeProvider("tid", "session", "pane", "worker")
    command = provider._build_claude_command(profile)
    args = shlex.split(command.split("; ")[-1])

    assert args[:2] == ["CLAUDE_CODE_PROMPT_CACHE_TTL=5m", "claude"]
    assert args[args.index("--autocompact") + 1] == "200000"
    if native_agent:
        assert args[args.index("--agent") + 1] == native_agent


def test_claude_server_ttl_and_profile_limit(server_defaults):
    server_defaults.update(claude_prompt_cache_ttl="1h", claude_auto_compact_tokens=200000)
    provider = claude_code.ClaudeCodeProvider("tid", "session", "pane", None)
    assert "CLAUDE_CODE_PROMPT_CACHE_TTL=1h" in provider._build_claude_command(None)
    assert "--autocompact 200000" in provider._build_claude_command(None)
    profile = _profile(claudeConfig={"auto_compact_tokens": 150000})
    assert "--autocompact 150000" in provider._build_claude_command(profile)


@pytest.mark.parametrize("named_profile", [None, "operator"])
@pytest.mark.parametrize("override", [None, 150000])
def test_codex_compaction_on_both_launch_paths(
    named_profile, override, server_defaults, monkeypatch
):
    server_defaults["codex_auto_compact_tokens"] = 200000
    profile = _profile(
        codexProfile=named_profile,
        codexConfig=None if override is None else {"model_auto_compact_token_limit": override},
    )
    monkeypatch.setattr(codex.agent_profiles, "load_agent_profile", lambda _: profile)
    provider = codex.CodexProvider("tid", "session", "pane", "worker")
    args = shlex.split(provider._build_codex_command())
    limits = [arg for arg in args if arg.startswith("model_auto_compact_token_limit=")]
    assert limits == [f"model_auto_compact_token_limit={override or 200000}"]
    assert ("--profile" if named_profile else "--yolo") in args


def test_unset_leaves_commands_unchanged(server_defaults):
    claude = claude_code.ClaudeCodeProvider("tid", "session", "pane", None)
    codex_provider = codex.CodexProvider("tid", "session", "pane", None)
    claude_cmd = claude._build_claude_command(None)
    codex_cmd = codex_provider._build_codex_command()
    assert shlex.split(claude_cmd.split("; ")[-1])[0] == "claude"
    assert "model_auto_compact_token_limit" not in codex_cmd

    server_defaults.update(
        claude_prompt_cache_ttl=None,
        claude_auto_compact_tokens=None,
        codex_auto_compact_tokens=None,
    )
    assert claude._build_claude_command(None) == claude_cmd
    assert codex_provider._build_codex_command() == codex_cmd


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "fields", "key"),
    [
        ("claude_code", {"claudeConfig": {"prompt_cache_ttl": "10m"}}, "prompt_cache_ttl"),
        ("claude_code", {"claudeConfig": {"auto_compact_tokens": 99999}}, "auto_compact_tokens"),
        (
            "codex",
            {"codexConfig": {"model_auto_compact_token_limit": True}},
            "model_auto_compact_token_limit",
        ),
        ("codex", {"codexConfig": {"prompt_cache_ttl": "1h"}}, "prompt_cache_ttl"),
    ],
)
async def test_create_rejects_bad_settings_for_selected_provider_before_allocating(
    provider, fields, key, monkeypatch
):
    profile = _profile(**fields)
    source = terminal_service.agent_profiles.ProfileSource.INSTALLED
    monkeypatch.setattr(
        terminal_service.agent_profiles, "load_launch_profile", lambda _: (profile, source)
    )
    backend = Mock(side_effect=AssertionError("a backend must not be allocated"))
    monkeypatch.setattr(terminal_service, "get_backend", backend)
    with pytest.raises(ValueError, match=key):
        await terminal_service.create_terminal(provider, "worker", session_name="session")
    backend.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "fields", "ignored"),
    [
        (
            "claude_code",
            {"codexConfig": {"model_auto_compact_token_limit": 180000}},
            "codexConfig.model_auto_compact_token_limit",
        ),
        (
            "claude_code",
            {
                "claudeConfig": {"prompt_cache_ttl": "1h"},
                "codexConfig": {"model_auto_compact_token_limit": 180000},
            },
            "codexConfig.model_auto_compact_token_limit",
        ),
        (
            "codex",
            {
                "claudeConfig": {"auto_compact_tokens": "invalid for Claude"},
                "codexConfig": {"model_auto_compact_token_limit": 180000},
            },
            "claudeConfig.auto_compact_tokens",
        ),
        ("mock_cli", {"claudeConfig": {"prompt_cache_ttl": "1h"}}, "claudeConfig.prompt_cache_ttl"),
    ],
)
async def test_create_launches_with_foreign_context_settings(
    provider, fields, ignored, monkeypatch, caplog
):
    profile = _profile(**fields)
    source = terminal_service.agent_profiles.ProfileSource.INSTALLED
    monkeypatch.setattr(
        terminal_service.agent_profiles, "load_launch_profile", lambda _: (profile, source)
    )
    backend = Mock(side_effect=RuntimeError("Reached backend in test"))
    monkeypatch.setattr(terminal_service, "get_backend", backend)
    with pytest.raises(RuntimeError, match="Reached backend in test"):
        await terminal_service.create_terminal(provider, "worker", session_name="session")
    backend.assert_called()
    assert any(ignored in message and provider in message for message in caplog.messages)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("config", "output", "error"),
    [
        ({"prompt_cache_ttl": "1h"}, "2.1.241", "prompt_cache_ttl.*2.1.242"),
        ({"auto_compact_tokens": 100000}, "2.1.220", "auto_compact_tokens.*2.1.221"),
        ({"prompt_cache_ttl": "1h"}, "", "Could not read the Claude Code version"),
        ({"prompt_cache_ttl": "1h"}, "unexpected-banner", "Could not read the Claude Code version"),
        (
            {"prompt_cache_ttl": "1h"},
            "2.1.242 t",
            "prompt_cache_ttl.*FORCE_PROMPT_CACHING_5M",
        ),
        (
            {"prompt_cache_ttl": "5m"},
            "2.1.242 c",
            "prompt_cache_ttl.*DISABLE_PROMPT_CACHING",
        ),
        (
            {"auto_compact_tokens": 100000},
            "2.1.242 a",
            "auto_compact_tokens.*DISABLE_AUTO_COMPACT",
        ),
        ({"prompt_cache_ttl": "1h"}, "2.1.242", None),
        ({"auto_compact_tokens": 100000}, "2.1.221", None),
        ({}, None, None),
        pytest.param(None, None, None, id="container"),
    ],
)
@pytest.mark.parametrize("telemetry_enabled", [False, True], ids=["telemetry-off", "telemetry-on"])
async def test_claude_launch_checks_requested_controls_in_the_pane(
    config, output, error, telemetry_enabled, monkeypatch, tmp_path
):
    """Share one pane probe across requested controls and the optional socket.

    :param config: Claude controls, or None for a container with no controls.
    :param output: Version and switches returned in the pane.
    :param error: Expected control failure, if any.
    :param telemetry_enabled: Whether telemetry supplies a private settings file.
    :param monkeypatch: Replace the pane and startup waits.
    :param tmp_path: Isolated socket location.
    """
    profile = _profile(claudeConfig=config or {}, permissionMode="default")
    if config is None:
        profile.container = ContainerConfig()
    monkeypatch.setattr(claude_code, "_prepare_socket", lambda _: tmp_path / "tid.sock")
    provider = claude_code.ClaudeCodeProvider("tid", "session", "pane", "worker")
    telemetry_settings = "/scratch/telemetry settings.json"
    monkeypatch.setattr(
        provider,
        "_prepare_telemetry",
        AsyncMock(return_value=telemetry_settings if telemetry_enabled else None),
    )
    monkeypatch.setattr(claude_code.telemetry_launch, "settle", AsyncMock())
    monkeypatch.setattr(provider, "_load_profile", lambda: profile)
    monkeypatch.setattr(provider, "_handle_startup_prompts", AsyncMock())
    monkeypatch.setattr(provider, "wait_until_input_ready", AsyncMock())
    monkeypatch.setattr(claude_code, "wait_for_shell", AsyncMock(return_value=True))
    monkeypatch.setattr(claude_code, "wait_until_status", AsyncMock(return_value=True))
    monkeypatch.setattr(claude_code, "uuid4", lambda: Mock(hex="123456789012"))
    backend = Mock()
    backend.get_history.return_value = (
        f"shell prompt\nCAO_CONTEXT_12345678 {output or ''}\nshell prompt"
    )
    monkeypatch.setattr(claude_code, "get_backend", lambda: backend)
    if error:
        with pytest.raises(claude_code.ProviderError, match=error):
            await provider.initialize()
        assert backend.send_keys.call_count == 1
    else:
        assert await provider.initialize()
        assert backend.send_keys.call_count == (1 if profile.container else 2)
        launch = backend.send_keys.call_args.args[2]
        assert "--permission-mode default" in launch
        assert (f"--settings {shlex.quote(telemetry_settings)}" in launch) is telemetry_enabled
        assert ("--messaging-socket-path" in launch) is (output == "2.1.242")
        assert ("--autocompact 100000" in launch) is (output == "2.1.221")
        assert ("CLAUDE_CODE_PROMPT_CACHE_TTL=1h" in launch) is (output == "2.1.242")
    if profile.container:
        backend.get_history.assert_not_called()
    else:
        assert "claude --version" in backend.send_keys.call_args_list[0].args[2]
        backend.get_history.assert_called_once()


@pytest.mark.asyncio
async def test_claude_probe_quotes_the_posix_script_for_fish(monkeypatch):
    provider = claude_code.ClaudeCodeProvider("tid", "session", "pane", None)
    profile = _profile(claudeConfig={"prompt_cache_ttl": "1h"})
    monkeypatch.setattr(claude_code, "uuid4", lambda: Mock(hex="123456789012"))
    backend = Mock()
    backend.get_history.return_value = "CAO_CONTEXT_12345678 2.1.242"
    monkeypatch.setattr(claude_code, "get_backend", lambda: backend)

    await provider._check_context_launch(provider._build_claude_command(profile), timeout=1)

    probe = backend.send_keys.call_args.args[2]
    shell, option, script, argv0, version = shlex.split(probe)
    assert (shell, option, argv0) == ("sh", "-c", "sh")
    assert "'" not in script
    assert probe == f"sh -c '{script}' sh \"{version}\""
    assert version == "$(claude --version 2>/dev/null)"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "value", "warn_only"),
    [
        ("FORCE_PROMPT_CACHING_5M", "1", False),
        ("DISABLE_PROMPT_CACHING", "true", False),
        ("DISABLE_AUTO_COMPACT", "yes", False),
        ("DISABLE_COMPACT", "ON", False),
        ("DISABLE_PROMPT_CACHING_FABLE", "on", True),
        ("DISABLE_PROMPT_CACHING_HAIKU", "yes", True),
        ("DISABLE_PROMPT_CACHING_OPUS", "1", True),
        ("DISABLE_PROMPT_CACHING_SONNET", "true", True),
    ],
)
async def test_claude_probe_checks_switches(name, value, warn_only, tmp_path, monkeypatch, caplog):
    """Run the shell probe against a stand-in version command, with no provider."""
    import os
    import subprocess

    binary = tmp_path / "claude"
    binary.write_text("#!/bin/sh\nprintf '2.1.242 (Claude Code)\\n'\n")
    binary.chmod(0o755)
    provider = claude_code.ClaudeCodeProvider("tid", "session", "pane", None)
    profile = _profile(claudeConfig={"prompt_cache_ttl": "1h", "auto_compact_tokens": 100000})
    backend = Mock()

    def send_probe(_session, _pane, probe):
        result = subprocess.run(
            ["sh", "-c", probe],
            env={"PATH": str(tmp_path) + os.pathsep + os.defpath, name: value},
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
        backend.get_history.return_value = result.stdout

    backend.send_keys.side_effect = send_probe
    monkeypatch.setattr(claude_code, "get_backend", lambda: backend)
    command = provider._build_claude_command(profile)

    if warn_only:
        await provider._check_context_launch(command, timeout=1)
        assert name in caplog.text
    else:
        with pytest.raises(claude_code.ProviderError, match=name):
            await provider._check_context_launch(command, timeout=1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "wrapper",
    [
        "alias claude='printf \"2.1.242 (Claude Code)\\n\"'",
        "claude() { printf '2.1.242 (Claude Code)\\n'; }",
    ],
    ids=["alias", "function"],
)
async def test_claude_probe_resolves_wrapper_in_pane_shell(wrapper, tmp_path, monkeypatch):
    import subprocess
    from pathlib import Path

    provider = claude_code.ClaudeCodeProvider("tid", "session", "pane", None)
    profile = _profile(claudeConfig={"prompt_cache_ttl": "1h"})
    backend = Mock()
    # Keep a child sh available and make sure PATH has no real Claude executable.
    (tmp_path / "sh").symlink_to(Path("/bin/sh"))

    def send_probe(_session, _pane, probe):
        result = subprocess.run(
            ["/bin/sh", "-c", f"{wrapper}\n{probe}"],
            env={"PATH": str(tmp_path)},
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
        backend.get_history.return_value = result.stdout

    backend.send_keys.side_effect = send_probe
    monkeypatch.setattr(claude_code, "get_backend", lambda: backend)

    await provider._check_context_launch(provider._build_claude_command(profile), timeout=1)
    backend.send_keys.assert_called_once()
