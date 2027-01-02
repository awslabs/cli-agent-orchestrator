"""Unit tests for ProviderManager."""

from unittest.mock import MagicMock, patch

import pytest

from cli_agent_orchestrator.models.kiro_engine import KiroEngine
from cli_agent_orchestrator.models.provider import ProviderType
from cli_agent_orchestrator.providers.codex import CodexProvider
from cli_agent_orchestrator.providers.copilot_cli import CopilotCliProvider
from cli_agent_orchestrator.providers.hermes import HermesProvider
from cli_agent_orchestrator.providers.kimi_cli import KimiCliProvider, KimiDialect
from cli_agent_orchestrator.providers.manager import ProviderManager
from cli_agent_orchestrator.providers.omp import OmpProvider


def test_create_provider_codex_stores_mapping():
    manager = ProviderManager()
    provider = manager.create_provider(
        ProviderType.CODEX.value,
        terminal_id="t1",
        tmux_session="s1",
        tmux_window="w1",
        agent_profile=None,
    )

    assert isinstance(provider, CodexProvider)
    assert manager.get_provider("t1") is provider


def test_create_provider_copilot_stores_mapping():
    manager = ProviderManager()
    provider = manager.create_provider(
        ProviderType.COPILOT_CLI.value,
        terminal_id="t1",
        tmux_session="s1",
        tmux_window="w1",
        agent_profile=None,
    )

    assert isinstance(provider, CopilotCliProvider)
    assert manager.get_provider("t1") is provider


def test_create_provider_hermes_stores_mapping():
    manager = ProviderManager()
    provider = manager.create_provider(
        ProviderType.HERMES.value,
        terminal_id="t1",
        tmux_session="s1",
        tmux_window="w1",
        agent_profile=None,
    )

    assert isinstance(provider, HermesProvider)
    assert manager.get_provider("t1") is provider


def test_create_provider_grok_forwards_launch_configuration():
    manager = ProviderManager()
    provider = MagicMock()

    with patch(
        "cli_agent_orchestrator.providers.manager.GrokCliProvider", return_value=provider
    ) as provider_cls:
        result = manager.create_provider(
            ProviderType.GROK_CLI.value,
            terminal_id="t1",
            tmux_session="s1",
            tmux_window="w1",
            agent_profile="reviewer",
            allowed_tools=["fs_read", "fs_list"],
            skill_prompt="runtime skill catalog",
            model="grok-4.5",
        )

    assert result is provider
    assert manager.get_provider("t1") is provider
    provider_cls.assert_called_once_with(
        "t1",
        "s1",
        "w1",
        "reviewer",
        ["fs_read", "fs_list"],
        skill_prompt="runtime skill catalog",
        model="grok-4.5",
    )


def test_create_provider_minimax_code_forwards_launch_configuration():
    from cli_agent_orchestrator.providers.minimax_code import MiniMaxCodeProvider

    manager = ProviderManager()
    provider = manager.create_provider(
        ProviderType.MINIMAX_CODE.value,
        terminal_id="t1",
        tmux_session="s1",
        tmux_window="w1",
        agent_profile="developer",
        allowed_tools=["fs_read", "fs_list"],
        skill_prompt="runtime skill catalog",
    )

    assert isinstance(provider, MiniMaxCodeProvider)
    assert manager.get_provider("t1") is provider


def test_create_provider_vibe_forwards_launch_configuration():
    """The manager passes the model and the effort through to the Vibe provider."""
    manager = ProviderManager()
    provider = MagicMock()

    with patch(
        "cli_agent_orchestrator.providers.manager.VibeCliProvider", return_value=provider
    ) as provider_cls:
        result = manager.create_provider(
            ProviderType.VIBE.value,
            terminal_id="t1",
            tmux_session="s1",
            tmux_window="w1",
            agent_profile="developer",
            allowed_tools=["fs_read"],
            skill_prompt="runtime skill catalog",
            model="model-x",
            effort="high",
        )

    assert result is provider
    assert manager.get_provider("t1") is provider
    provider_cls.assert_called_once_with(
        "t1",
        "s1",
        "w1",
        "developer",
        ["fs_read"],
        skill_prompt="runtime skill catalog",
        model="model-x",
        effort="high",
    )


def test_create_provider_claude_code_passes_the_ephemeral_flag():
    """Only the caller's flag marks a Claude Code helper's launch."""
    from cli_agent_orchestrator.providers.claude_code import ClaudeCodeProvider

    manager = ProviderManager()
    helper = manager.create_provider(
        ProviderType.CLAUDE_CODE.value, "t1", "s1", "w1", agent_profile=None, ephemeral=True
    )
    installed = manager.create_provider(
        ProviderType.CLAUDE_CODE.value, "t2", "s1", "w2", agent_profile=None
    )
    assert isinstance(helper, ClaudeCodeProvider) and helper._ephemeral is True
    assert isinstance(installed, ClaudeCodeProvider) and installed._ephemeral is False


@pytest.mark.parametrize(
    "provider_type",
    [ProviderType.CODEX.value, ProviderType.KIRO_CLI.value, ProviderType.COPILOT_CLI.value],
)
def test_create_provider_refuses_the_ephemeral_flag_for_other_providers(provider_type):
    manager = ProviderManager()
    with pytest.raises(ValueError, match="only for the claude_code provider"):
        manager.create_provider(provider_type, "t1", "s1", "w1", agent_profile="a", ephemeral=True)
    assert "t1" not in manager._providers


@pytest.mark.parametrize("role", ["supervisor", "reviewer", "developer"])
@patch("cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile")
def test_installed_claude_code_role_grants_through_the_manager_get_no_helper_cut(mock_load, role):
    """An installed restricted grant, built by the real manager, keeps its own deny list."""
    import shlex

    from cli_agent_orchestrator.constants import ROLE_TOOL_DEFAULTS
    from cli_agent_orchestrator.utils.tool_mapping import get_disallowed_tools

    profile = MagicMock()
    profile.model = None
    profile.system_prompt = None
    profile.mcpServers = None
    profile.permissionMode = None
    mock_load.return_value = profile
    grant = list(ROLE_TOOL_DEFAULTS[role])
    manager = ProviderManager()
    provider = manager.create_provider(
        ProviderType.CLAUDE_CODE.value,
        f"t-{role}",
        "s1",
        "w1",
        agent_profile="agent",
        allowed_tools=grant,
    )
    assert provider._ephemeral is False
    args = shlex.split(provider._build_claude_command().split("; ")[-1])
    blocked = [args[i + 1] for i, arg in enumerate(args) if arg == "--disallowedTools"]
    for tool in ("Skill", "AskUserQuestion", "EnterPlanMode", "ExitPlanMode"):
        assert tool not in blocked, tool
    assert blocked == get_disallowed_tools("claude_code", grant)


def test_create_provider_unknown_type_raises():
    manager = ProviderManager()
    with pytest.raises(ValueError, match="Unknown provider type"):
        manager.create_provider(
            "unknown",
            terminal_id="t1",
            tmux_session="s1",
            tmux_window="w1",
            agent_profile=None,
        )


def test_get_provider_creates_on_demand_from_metadata():
    manager = ProviderManager()

    with patch(
        "cli_agent_orchestrator.providers.manager.get_terminal_metadata",
        return_value={
            "provider": ProviderType.CODEX.value,
            "tmux_session": "s1",
            "tmux_window": "w1",
            "agent_profile": None,
        },
    ):
        provider = manager.get_provider("t1")

    assert isinstance(provider, CodexProvider)
    assert manager.get_provider("t1") is provider


def test_get_provider_creates_copilot_on_demand_from_metadata():
    manager = ProviderManager()

    with patch(
        "cli_agent_orchestrator.providers.manager.get_terminal_metadata",
        return_value={
            "provider": ProviderType.COPILOT_CLI.value,
            "tmux_session": "s1",
            "tmux_window": "w1",
            "agent_profile": None,
        },
    ):
        provider = manager.get_provider("t1")

    assert isinstance(provider, CopilotCliProvider)
    assert manager.get_provider("t1") is provider


def test_get_provider_restores_kimi_runtime_variant_after_restart():
    """A reconstructed Kimi Code terminal must keep CODE spinner semantics."""

    manager = ProviderManager()
    with patch(
        "cli_agent_orchestrator.providers.manager.get_terminal_metadata",
        return_value={
            "provider": ProviderType.KIMI_CLI.value,
            "tmux_session": "s1",
            "tmux_window": "w1",
            "agent_profile": None,
            "provider_variant": "code",
            "engine": None,
            "shell_command": None,
        },
    ):
        provider = manager.get_provider("t-kimi")

    assert isinstance(provider, KimiCliProvider)
    assert provider._dialect is KimiDialect.CODE
    assert provider.runtime_variant == "code"


def test_get_provider_fails_closed_for_pre_variant_kimi_row():
    """Upgrade-era Kimi rows must never be reconstructed by guessing legacy."""

    manager = ProviderManager()
    with patch(
        "cli_agent_orchestrator.providers.manager.get_terminal_metadata",
        return_value={
            "provider": ProviderType.KIMI_CLI.value,
            "tmux_session": "s1",
            "tmux_window": "w1",
            "agent_profile": None,
            "provider_variant": None,
            "engine": None,
            "shell_command": None,
        },
    ):
        with pytest.raises(Exception, match="launch dialect was not persisted"):
            manager.get_provider("t-old-kimi")


def test_create_provider_rejects_unknown_persisted_kimi_variant():
    manager = ProviderManager()
    with pytest.raises(Exception, match="persisted Kimi dialect|UNKNOWN Kimi dialect"):
        manager.create_provider(
            ProviderType.KIMI_CLI.value,
            terminal_id="t-kimi",
            tmux_session="s1",
            tmux_window="w1",
            provider_variant="unknown",
        )


def test_cleanup_provider_calls_cleanup_and_removes():
    manager = ProviderManager()
    provider = MagicMock()
    manager._providers["t1"] = provider

    manager.cleanup_provider("t1")

    provider.cleanup.assert_called_once()
    assert manager._providers.get("t1") is None


def test_create_provider_kiro_cli_without_agent_profile_raises():
    """Test Kiro CLI provider requires agent_profile."""
    manager = ProviderManager()
    with pytest.raises(ValueError, match="Kiro CLI provider requires agent_profile parameter"):
        manager.create_provider(
            ProviderType.KIRO_CLI.value,
            terminal_id="t1",
            tmux_session="s1",
            tmux_window="w1",
            agent_profile=None,
        )


def test_create_provider_claude_code():
    """Test creating Claude Code provider."""
    from cli_agent_orchestrator.providers.claude_code import ClaudeCodeProvider

    manager = ProviderManager()
    provider = manager.create_provider(
        ProviderType.CLAUDE_CODE.value,
        terminal_id="t1",
        tmux_session="s1",
        tmux_window="w1",
        agent_profile=None,
    )

    assert isinstance(provider, ClaudeCodeProvider)
    assert manager.get_provider("t1") is provider


def test_get_provider_not_in_database_raises():
    """Test get_provider raises when terminal not found in database."""
    manager = ProviderManager()

    with patch(
        "cli_agent_orchestrator.providers.manager.get_terminal_metadata",
        return_value=None,
    ):
        with pytest.raises(ValueError, match="Terminal t1 not found in database"):
            manager.get_provider("t1")


def test_cleanup_provider_handles_exception():
    """Test cleanup_provider handles exceptions gracefully."""
    manager = ProviderManager()
    provider = MagicMock()
    provider.cleanup.side_effect = Exception("Cleanup failed")
    manager._providers["t1"] = provider

    # Should not raise
    manager.cleanup_provider("t1")

    provider.cleanup.assert_called_once()
    # Preserve the provider as a retry handle; silently dropping it would make
    # a deferred Grok private-home cleanup permanent.
    assert manager._providers["t1"] is provider


def test_cleanup_provider_retains_retryable_provider_until_cleanup_succeeds():
    manager = ProviderManager()
    provider = MagicMock()
    provider.cleanup.side_effect = [False, True]
    manager._providers["grok-terminal"] = provider

    assert manager.cleanup_provider("grok-terminal") is False
    assert manager._providers["grok-terminal"] is provider

    assert manager.cleanup_provider("grok-terminal") is True
    assert "grok-terminal" not in manager._providers


def test_cleanup_provider_nonexistent_terminal():
    """Test cleanup_provider with nonexistent terminal."""
    manager = ProviderManager()

    # Should not raise
    manager.cleanup_provider("nonexistent")


def test_cleanup_provider_recovers_grok_home_after_restart():
    """A restart leaves no provider map entry but terminal metadata survives."""
    manager = ProviderManager()
    cleanup_only_provider = MagicMock()
    with (
        patch(
            "cli_agent_orchestrator.providers.manager.get_terminal_metadata",
            return_value={
                "provider": ProviderType.GROK_CLI.value,
                "tmux_session": "s1",
                "tmux_window": "w1",
                "agent_profile": "developer",
            },
        ),
        patch(
            "cli_agent_orchestrator.providers.manager.GrokCliProvider",
            return_value=cleanup_only_provider,
        ) as provider_cls,
    ):
        manager.cleanup_provider("restored-grok")

    provider_cls.assert_called_once_with("restored-grok", "s1", "w1", "developer")
    cleanup_only_provider.cleanup.assert_called_once()


def test_cleanup_provider_recovers_devin_mcp_entries_after_restart():
    """Devin's project-local MCP entries are cleaned up by a restored instance."""
    manager = ProviderManager()
    cleanup_only_provider = MagicMock()
    with (
        patch(
            "cli_agent_orchestrator.providers.manager.get_terminal_metadata",
            return_value={
                "provider": ProviderType.DEVIN_CLI.value,
                "tmux_session": "s1",
                "tmux_window": "w1",
                "agent_profile": "developer",
            },
        ),
        patch(
            "cli_agent_orchestrator.providers.manager.DevinCliProvider",
            return_value=cleanup_only_provider,
        ) as provider_cls,
    ):
        manager.cleanup_provider("restored-devin")

    provider_cls.assert_called_once_with("restored-devin", "s1", "w1", "developer")
    cleanup_only_provider.cleanup.assert_called_once()


def test_cleanup_provider_recovers_minimax_code_data_after_restart():
    manager = ProviderManager()
    cleanup_only_provider = MagicMock()
    with (
        patch(
            "cli_agent_orchestrator.providers.manager.get_terminal_metadata",
            return_value={
                "provider": ProviderType.MINIMAX_CODE.value,
                "tmux_session": "s1",
                "tmux_window": "w1",
                "agent_profile": "developer",
            },
        ),
        patch(
            "cli_agent_orchestrator.providers.manager.MiniMaxCodeProvider",
            return_value=cleanup_only_provider,
        ) as provider_cls,
    ):
        manager.cleanup_provider("restored-mcode")

    provider_cls.assert_called_once_with("restored-mcode", "s1", "w1", "developer")
    cleanup_only_provider.cleanup.assert_called_once()


def test_cleanup_provider_removes_a_restored_vibe_terminals_files(tmp_path):
    """After a restart, deleting a Vibe terminal removes its agent file and MCP overlay, not its session."""
    overlay = tmp_path / "home" / "tmp" / "vibe" / "restored-vibe"
    session = tmp_path / "logs" / "vibe" / "restored-vibe"
    overlay.mkdir(parents=True)
    (overlay / "mcp.json").write_text("[]", encoding="utf-8")
    session.mkdir(parents=True)
    with (
        patch("cli_agent_orchestrator.providers.vibe_cli.CAO_HOME_DIR", tmp_path / "home"),
        patch("cli_agent_orchestrator.providers.vibe_cli.LOG_DIR", tmp_path / "logs"),
        patch(
            "cli_agent_orchestrator.providers.manager.get_terminal_metadata",
            return_value={
                "provider": ProviderType.VIBE.value,
                "tmux_session": "s1",
                "tmux_window": "w1",
                "agent_profile": "developer",
            },
        ),
    ):
        assert ProviderManager().cleanup_provider("restored-vibe") is True

    assert not overlay.exists()
    assert session.exists()


def test_cleanup_provider_retains_restored_grok_metadata_when_cleanup_is_deferred():
    """After restart, the DB row remains the retry handle for a private home."""

    manager = ProviderManager()
    cleanup_only_provider = MagicMock()
    cleanup_only_provider.cleanup.return_value = False
    with (
        patch(
            "cli_agent_orchestrator.providers.manager.get_terminal_metadata",
            return_value={
                "provider": ProviderType.GROK_CLI.value,
                "tmux_session": "s1",
                "tmux_window": "w1",
                "agent_profile": "developer",
            },
        ),
        patch(
            "cli_agent_orchestrator.providers.manager.GrokCliProvider",
            return_value=cleanup_only_provider,
        ),
    ):
        assert manager.cleanup_provider("restored-grok") is False


def test_cleanup_provider_retains_restored_vibe_metadata_when_cleanup_is_deferred():
    """After a restart, a Vibe directory that cannot be deleted keeps the DB row for a retry."""

    manager = ProviderManager()
    cleanup_only_provider = MagicMock()
    cleanup_only_provider.cleanup.return_value = False
    with (
        patch(
            "cli_agent_orchestrator.providers.manager.get_terminal_metadata",
            return_value={
                "provider": ProviderType.VIBE.value,
                "tmux_session": "s1",
                "tmux_window": "w1",
                "agent_profile": "developer",
            },
        ),
        patch(
            "cli_agent_orchestrator.providers.manager.VibeCliProvider",
            return_value=cleanup_only_provider,
        ),
    ):
        assert manager.cleanup_provider("restored-vibe") is False


def test_list_providers():
    """Test list_providers returns correct mapping."""

    manager = ProviderManager()
    manager.create_provider(
        ProviderType.CODEX.value,
        terminal_id="t1",
        tmux_session="s1",
        tmux_window="w1",
        agent_profile=None,
    )
    manager.create_provider(
        ProviderType.CLAUDE_CODE.value,
        terminal_id="t2",
        tmux_session="s2",
        tmux_window="w2",
        agent_profile=None,
    )

    result = manager.list_providers()

    assert result == {
        "t1": "CodexProvider",
        "t2": "ClaudeCodeProvider",
    }


def test_get_provider_restores_shell_baseline_from_metadata():
    """get_provider sets shell_baseline on the provider when DB metadata has shell_command."""
    manager = ProviderManager()

    with patch(
        "cli_agent_orchestrator.providers.manager.get_terminal_metadata",
        return_value={
            "provider": ProviderType.KIRO_CLI.value,
            "tmux_session": "s1",
            "tmux_window": "w1",
            "agent_profile": "developer",
            "shell_command": "bash",
        },
    ):
        provider = manager.get_provider("t1")

    assert provider.shell_baseline == "bash"


def test_get_provider_marks_kiro_initialized_on_restore():
    """Restoration path must set _initialized=True so KiroCliProvider's
    post-launch shell-baseline IDLE check trusts the restored baseline.

    Without this, a terminal restored from the DB after cao-server restart
    would have shell_baseline set but _initialized=False, and get_status()
    would report PROCESSING indefinitely once kiro exited back to the shell.
    """
    manager = ProviderManager()

    with patch(
        "cli_agent_orchestrator.providers.manager.get_terminal_metadata",
        return_value={
            "provider": ProviderType.KIRO_CLI.value,
            "tmux_session": "s1",
            "tmux_window": "w1",
            "agent_profile": "developer",
            "shell_command": "zsh",
        },
    ):
        provider = manager.get_provider("t1")

    assert provider.shell_baseline == "zsh"
    assert provider._initialized is True


@pytest.mark.parametrize("stored", ["v3", "kas"])
def test_get_provider_restores_a_persisted_v3_terminal(stored):
    """A persisted v3 row (either spelling) restores a v3 provider: no relaunch, no re-check."""
    manager = ProviderManager()

    with (
        patch(
            "cli_agent_orchestrator.providers.manager.get_terminal_metadata",
            return_value={
                "provider": ProviderType.KIRO_CLI.value,
                "tmux_session": "s1",
                "tmux_window": "w1",
                "agent_profile": "developer",
                "engine": stored,
            },
        ),
        patch.object(manager, "create_provider") as create_provider,
    ):
        manager.get_provider("t1")

    assert create_provider.call_args.kwargs["engine"] is KiroEngine.V3


def test_get_provider_no_shell_baseline_when_metadata_missing_shell_command():
    """get_provider leaves shell_baseline as None when DB metadata has no shell_command."""
    manager = ProviderManager()

    with patch(
        "cli_agent_orchestrator.providers.manager.get_terminal_metadata",
        return_value={
            "provider": ProviderType.KIRO_CLI.value,
            "tmux_session": "s1",
            "tmux_window": "w1",
            "agent_profile": "developer",
        },
    ):
        provider = manager.get_provider("t1")

    assert provider.shell_baseline is None


def test_get_provider_marks_a_restored_claude_code_provider_initialized():
    """A Claude Code row can have no shell_command, and a terminal that outlived a
    cao-server restart is taken to have finished startup. The rebuilt provider
    must accept input while processing, or eager inbox delivery is refused for
    that terminal. A restart during initialize() is a known, accepted gap."""
    from cli_agent_orchestrator.providers.claude_code import ClaudeCodeProvider

    manager = ProviderManager()

    with patch(
        "cli_agent_orchestrator.providers.manager.get_terminal_metadata",
        return_value={
            "provider": ProviderType.CLAUDE_CODE.value,
            "tmux_session": "s1",
            "tmux_window": "w1",
            "agent_profile": None,
            "shell_command": None,
        },
    ):
        provider = manager.get_provider("t-claude")

    assert isinstance(provider, ClaudeCodeProvider)
    assert provider.accepts_input_while_processing is True
    assert provider.shell_baseline is None


def test_create_provider_claude_code_starts_uninitialized():
    """The startup guard: a freshly created Claude Code provider has not run
    initialize(), so it must not accept input while processing."""
    manager = ProviderManager()

    provider = manager.create_provider(
        ProviderType.CLAUDE_CODE.value,
        terminal_id="t-fresh",
        tmux_session="s1",
        tmux_window="w1",
        agent_profile=None,
    )

    assert provider.accepts_input_while_processing is False


def test_get_provider_leaves_a_restored_kiro_provider_without_shell_command_uninitialized():
    """Only Claude Code is marked initialized without a shell_command; Kiro's
    restore still keys off the persisted shell baseline."""
    manager = ProviderManager()

    with patch(
        "cli_agent_orchestrator.providers.manager.get_terminal_metadata",
        return_value={
            "provider": ProviderType.KIRO_CLI.value,
            "tmux_session": "s1",
            "tmux_window": "w1",
            "agent_profile": "developer",
            "shell_command": None,
        },
    ):
        provider = manager.get_provider("t-kiro")

    assert provider._initialized is False
    assert provider.shell_baseline is None


def test_create_provider_mock_cli_stores_mapping():
    """The credentials-free mock_cli provider branch (test/CI infra) is wired
    through create_provider and stored in the terminal->provider mapping."""
    from cli_agent_orchestrator.providers.mock_cli import MockCliProvider

    manager = ProviderManager()
    provider = manager.create_provider(
        ProviderType.MOCK_CLI.value,
        terminal_id="t1",
        tmux_session="s1",
        tmux_window="w1",
        agent_profile=None,
    )

    assert isinstance(provider, MockCliProvider)
    assert manager.get_provider("t1") is provider


def test_create_provider_omp_stores_mapping():
    manager = ProviderManager()
    provider = manager.create_provider(
        ProviderType.OMP.value,
        terminal_id="t1",
        tmux_session="s1",
        tmux_window="w1",
        agent_profile="developer",
        skill_prompt="skill catalog",
    )

    assert isinstance(provider, OmpProvider)
    assert manager.get_provider("t1") is provider


def test_create_provider_resume_session_id_reaches_claude_code():
    from cli_agent_orchestrator.providers.claude_code import ClaudeCodeProvider

    manager = ProviderManager()
    provider = manager.create_provider(
        ProviderType.CLAUDE_CODE.value,
        terminal_id="t-resume",
        tmux_session="s1",
        tmux_window="w1",
        agent_profile=None,
        resume_session_id="11d55034-bb41-46ca-8686-59a9dbff16b5",
    )

    assert isinstance(provider, ClaudeCodeProvider)
    assert provider._resume_session_id == "11d55034-bb41-46ca-8686-59a9dbff16b5"


def test_create_provider_resume_session_id_rejected_for_other_providers():
    """resume_session_id is claude_code-only; other providers must fail closed
    instead of silently starting a fresh conversation."""
    manager = ProviderManager()
    with pytest.raises(Exception, match="resume_session_id is only supported"):
        manager.create_provider(
            ProviderType.CODEX.value,
            terminal_id="t-bad",
            tmux_session="s1",
            tmux_window="w1",
            agent_profile=None,
            resume_session_id="11d55034-bb41-46ca-8686-59a9dbff16b5",
        )


def test_create_provider_session_id_reaches_claude_code():
    """Issue #1082: a fresh-launch session_id reaches ClaudeCodeProvider."""
    from cli_agent_orchestrator.providers.claude_code import ClaudeCodeProvider

    manager = ProviderManager()
    provider = manager.create_provider(
        ProviderType.CLAUDE_CODE.value,
        terminal_id="t-fresh",
        tmux_session="s1",
        tmux_window="w1",
        agent_profile=None,
        session_id="11d55034-bb41-46ca-8686-59a9dbff16b5",
    )

    assert isinstance(provider, ClaudeCodeProvider)
    assert provider._session_id == "11d55034-bb41-46ca-8686-59a9dbff16b5"


def test_create_provider_session_id_rejected_for_other_providers():
    """session_id is claude_code-only, same restriction as resume_session_id."""
    manager = ProviderManager()
    with pytest.raises(Exception, match="session_id is only supported"):
        manager.create_provider(
            ProviderType.CODEX.value,
            terminal_id="t-bad",
            tmux_session="s1",
            tmux_window="w1",
            agent_profile=None,
            session_id="11d55034-bb41-46ca-8686-59a9dbff16b5",
        )


# A decided per-launch effort (#1068 C, #1083 ruling) reaches only the two providers that
# honor it; every other provider still constructs with the parameter ignored.


def test_create_provider_effort_reaches_claude_code():
    from cli_agent_orchestrator.providers.claude_code import ClaudeCodeProvider

    manager = ProviderManager()
    provider = manager.create_provider(
        ProviderType.CLAUDE_CODE.value,
        terminal_id="t-effort-cc",
        tmux_session="s1",
        tmux_window="w1",
        agent_profile=None,
        effort="high",
    )

    assert isinstance(provider, ClaudeCodeProvider)
    assert provider._effort == "high"


def test_create_provider_effort_reaches_codex():
    manager = ProviderManager()
    provider = manager.create_provider(
        ProviderType.CODEX.value,
        terminal_id="t-effort-codex",
        tmux_session="s1",
        tmux_window="w1",
        agent_profile=None,
        effort="high",
    )

    assert isinstance(provider, CodexProvider)
    assert provider._effort == "high"


@pytest.mark.parametrize(
    "provider_type",
    [
        ProviderType.COPILOT_CLI.value,
        ProviderType.HERMES.value,
        ProviderType.OMP.value,
        ProviderType.MOCK_CLI.value,
    ],
)
def test_create_provider_effort_is_ignored_by_other_providers(provider_type):
    # None of these providers declare an effort config; passing effort must not raise.
    manager = ProviderManager()
    provider = manager.create_provider(
        provider_type,
        terminal_id="t-effort-other",
        tmux_session="s1",
        tmux_window="w1",
        agent_profile=None,
        effort="high",
    )

    assert manager.get_provider("t-effort-other") is provider


def test_create_provider_qwen_cli_stores_mapping():
    from cli_agent_orchestrator.providers.qwen_cli import QwenCliProvider

    manager = ProviderManager()
    provider = manager.create_provider(
        ProviderType.QWEN_CLI.value,
        terminal_id="t1",
        tmux_session="s1",
        tmux_window="w1",
        agent_profile=None,
        model="qwen3-coder-plus",
    )

    assert isinstance(provider, QwenCliProvider)
    assert provider._model == "qwen3-coder-plus"
    assert manager.get_provider("t1") is provider
