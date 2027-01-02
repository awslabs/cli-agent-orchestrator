"""Tests for agent profile utilities."""

import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from cli_agent_orchestrator.models.agent_profile import AgentProfile
from cli_agent_orchestrator.utils.agent_profiles import (
    load_agent_profile,
    parse_agent_profile_text,
    resolve_provider,
)


class TestLoadAgentProfile:
    """Tests for load_agent_profile function."""

    @pytest.fixture(autouse=True)
    def no_managed_env(self, monkeypatch):
        monkeypatch.setattr(
            "cli_agent_orchestrator.utils.agent_profiles.resolve_env_vars", lambda text: text
        )

    def test_load_agent_profile_from_local_store(self, tmp_path, monkeypatch):
        """Test loading agent profile from the local store."""
        local_store = tmp_path / "agent-store"
        local_store.mkdir()
        (local_store / "test-agent.md").write_text(
            "---\nname: test-agent\ndescription: Test agent\n---\nSystem prompt content"
        )
        monkeypatch.setattr(
            "cli_agent_orchestrator.utils.agent_profiles.LOCAL_AGENT_STORE_DIR", local_store
        )
        monkeypatch.setattr(
            "cli_agent_orchestrator.services.settings_service.get_agent_dirs", lambda: {}
        )
        monkeypatch.setattr(
            "cli_agent_orchestrator.services.settings_service.get_extra_agent_dirs", lambda: []
        )

        result = load_agent_profile("test-agent")

        assert result.name == "test-agent"
        assert result.description == "Test agent"
        assert result.system_prompt == "System prompt content"

    def test_load_agent_profile_from_builtin_store(self, tmp_path, monkeypatch):
        """Test loading agent profile from the built-in store when local store is empty."""
        # Point the local store at an empty directory so we fall through to built-in.
        monkeypatch.setattr(
            "cli_agent_orchestrator.utils.agent_profiles.LOCAL_AGENT_STORE_DIR",
            tmp_path / "empty-local",
        )
        monkeypatch.setattr(
            "cli_agent_orchestrator.services.settings_service.get_agent_dirs", lambda: {}
        )
        monkeypatch.setattr(
            "cli_agent_orchestrator.services.settings_service.get_extra_agent_dirs", lambda: []
        )

        # Fake built-in store backed by a real on-disk directory so `is_file()`
        # and `read_text()` behave like Traversable would.
        builtin_store = tmp_path / "builtin-store"
        builtin_store.mkdir()
        (builtin_store / "builtin-agent.md").write_text(
            "---\nname: builtin-agent\ndescription: Builtin agent\n---\nBuiltin prompt"
        )
        monkeypatch.setattr(
            "cli_agent_orchestrator.utils.agent_profiles.resources.files",
            lambda _pkg: builtin_store,
        )

        result = load_agent_profile("builtin-agent")

        assert result.name == "builtin-agent"
        assert result.description == "Builtin agent"
        assert result.system_prompt == "Builtin prompt"

    def test_load_agent_profile_not_found(self, tmp_path, monkeypatch):
        """Missing profile in every store should raise FileNotFoundError."""
        monkeypatch.setattr(
            "cli_agent_orchestrator.utils.agent_profiles.LOCAL_AGENT_STORE_DIR",
            tmp_path / "empty-local",
        )
        monkeypatch.setattr(
            "cli_agent_orchestrator.services.settings_service.get_agent_dirs", lambda: {}
        )
        monkeypatch.setattr(
            "cli_agent_orchestrator.services.settings_service.get_extra_agent_dirs", lambda: []
        )
        empty_builtin = tmp_path / "empty-builtin"
        empty_builtin.mkdir()
        monkeypatch.setattr(
            "cli_agent_orchestrator.utils.agent_profiles.resources.files",
            lambda _pkg: empty_builtin,
        )

        with pytest.raises(FileNotFoundError, match="Agent profile not found"):
            load_agent_profile("nonexistent")

    def test_load_agent_profile_exception_handling(self, tmp_path, monkeypatch):
        """Test exception handling in load_agent_profile wraps unexpected errors."""
        local_store = tmp_path / "agent-store"
        local_store.mkdir()
        profile = local_store / "test-agent.md"
        profile.write_text("---\nname: test-agent\ndescription: Test\n---\nprompt")

        monkeypatch.setattr(
            "cli_agent_orchestrator.utils.agent_profiles.LOCAL_AGENT_STORE_DIR", local_store
        )
        # Inject a failure during parsing to exercise the wrapping RuntimeError branch.
        monkeypatch.setattr(
            "cli_agent_orchestrator.utils.agent_profiles.parse_agent_profile_text",
            lambda *a, **kw: (_ for _ in ()).throw(Exception("parse error")),
        )

        with pytest.raises(RuntimeError, match="Failed to load agent profile"):
            load_agent_profile("test-agent")


class TestResolveProvider:
    """Tests for resolve_provider function."""

    @patch("cli_agent_orchestrator.utils.agent_profiles.load_agent_profile")
    def test_returns_profile_provider_when_valid(self, mock_load):
        """Profile with a valid provider key should override the fallback."""
        mock_load.return_value = AgentProfile(
            name="developer", description="Dev agent", provider="claude_code"
        )

        result = resolve_provider("developer", fallback_provider="kiro_cli")

        assert result == "claude_code"
        mock_load.assert_called_once_with("developer")

    @patch("cli_agent_orchestrator.utils.agent_profiles.load_agent_profile")
    def test_returns_fallback_when_no_provider_key(self, mock_load):
        """Profile without a provider key should fall back to the caller's provider."""
        mock_load.return_value = AgentProfile(name="reviewer", description="Reviewer agent")

        result = resolve_provider("reviewer", fallback_provider="kiro_cli")

        assert result == "kiro_cli"

    @patch("cli_agent_orchestrator.utils.agent_profiles.load_agent_profile")
    def test_returns_fallback_when_provider_is_invalid(self, mock_load, caplog):
        """Profile with an invalid provider value should fall back and log a warning."""
        mock_load.return_value = AgentProfile(
            name="developer", description="Dev agent", provider="claud_code"
        )

        with caplog.at_level(logging.WARNING):
            result = resolve_provider("developer", fallback_provider="kiro_cli")

        assert result == "kiro_cli"
        assert "invalid provider" in caplog.text.lower()
        assert "claud_code" in caplog.text

    @patch("cli_agent_orchestrator.utils.agent_profiles.load_agent_profile")
    def test_returns_fallback_when_profile_not_found(self, mock_load):
        """Missing profile should fall back without raising."""
        mock_load.side_effect = RuntimeError("Failed to load agent profile 'ghost'")

        result = resolve_provider("ghost", fallback_provider="kiro_cli")

        assert result == "kiro_cli"

    @patch("cli_agent_orchestrator.utils.agent_profiles.load_agent_profile")
    def test_all_valid_provider_types_accepted(self, mock_load):
        """Each ProviderType enum value should be accepted as a valid provider."""
        from cli_agent_orchestrator.constants import PROVIDERS

        for provider_value in PROVIDERS:
            mock_load.return_value = AgentProfile(
                name="agent", description="test", provider=provider_value
            )
            result = resolve_provider("agent", fallback_provider="kiro_cli")
            assert result == provider_value

    @patch("cli_agent_orchestrator.utils.agent_profiles.load_agent_profile")
    def test_returns_fallback_when_provider_is_empty_string(self, mock_load):
        """Empty string provider should be treated as absent and fall back."""
        mock_load.return_value = AgentProfile(
            name="developer", description="Dev agent", provider=""
        )

        result = resolve_provider("developer", fallback_provider="kiro_cli")

        assert result == "kiro_cli"


class TestListAgentProfiles:
    """Tests for list_agent_profiles function."""

    @patch("cli_agent_orchestrator.services.settings_service.get_extra_agent_dirs", return_value=[])
    @patch("cli_agent_orchestrator.services.settings_service.get_agent_dirs")
    @patch("cli_agent_orchestrator.utils.agent_profiles._scan_directory")
    @patch("cli_agent_orchestrator.utils.agent_profiles.LOCAL_AGENT_STORE_DIR")
    @patch("cli_agent_orchestrator.utils.agent_profiles.resources")
    def test_list_agent_profiles_discovers_from_multiple_directories(
        self, mock_resources, mock_local_dir, mock_scan, mock_get_agent_dirs, mock_get_extra_dirs
    ):
        """Test that list_agent_profiles discovers profiles from multiple directories."""
        from cli_agent_orchestrator.utils.agent_profiles import list_agent_profiles

        # Setup built-in store with one profile
        mock_builtin_file = MagicMock()
        mock_builtin_file.name = "builtin-agent.md"
        mock_builtin_file.read_text.return_value = "---\ndescription: A built-in agent\n---\nPrompt"
        mock_agent_store = MagicMock()
        mock_agent_store.iterdir.return_value = [mock_builtin_file]
        mock_resources.files.return_value = mock_agent_store

        # Setup local store dir
        mock_local_dir.exists.return_value = True
        mock_local_dir.resolve.return_value = Path(
            "/home/user/.aws/cli-agent-orchestrator/agent-store"
        )

        # Setup provider dirs: kiro_cli dir with a third profile
        mock_get_agent_dirs.return_value = {
            "kiro_cli": "/home/user/.kiro/agents",
        }

        def fake_scan(
            directory, source_label, profiles, name_sources=None, dir_profiles_loadable=True
        ):
            if source_label == "local":
                profiles["local-agent"] = {
                    "name": "local-agent",
                    "description": "A local agent",
                    "source": "local",
                }
            elif source_label == "kiro":
                profiles["kiro-agent"] = {
                    "name": "kiro-agent",
                    "description": "A Kiro agent",
                    "source": "kiro",
                }

        mock_scan.side_effect = fake_scan

        result = list_agent_profiles()

        # Should have built-in + local + kiro profiles
        names = [p["name"] for p in result]
        assert "builtin-agent" in names
        assert "local-agent" in names
        assert "kiro-agent" in names

    @patch("cli_agent_orchestrator.services.settings_service.get_extra_agent_dirs", return_value=[])
    @patch("cli_agent_orchestrator.services.settings_service.get_agent_dirs", return_value={})
    @patch("cli_agent_orchestrator.utils.agent_profiles._scan_directory")
    @patch("cli_agent_orchestrator.utils.agent_profiles.LOCAL_AGENT_STORE_DIR")
    @patch("cli_agent_orchestrator.utils.agent_profiles.resources")
    def test_list_agent_profiles_deduplicates_profiles_with_same_name(
        self, mock_resources, mock_local_dir, mock_scan, mock_get_agent_dirs, mock_get_extra_dirs
    ):
        """Same-named profile in built-in + on-disk: the on-disk copy wins, because
        built-in is scanned last to match the loader (_read_agent_profile_source)."""
        from cli_agent_orchestrator.utils.agent_profiles import list_agent_profiles

        # Built-in store has "developer" profile
        mock_builtin_file = MagicMock()
        mock_builtin_file.name = "developer.md"
        mock_builtin_file.read_text.return_value = (
            "---\ndescription: Built-in developer\n---\nPrompt"
        )
        mock_agent_store = MagicMock()
        mock_agent_store.iterdir.return_value = [mock_builtin_file]
        mock_resources.files.return_value = mock_agent_store

        # Local store also has "developer" profile — this WINS; built-in is scanned last.
        mock_local_dir.exists.return_value = True
        mock_local_dir.resolve.return_value = Path(
            "/home/user/.aws/cli-agent-orchestrator/agent-store"
        )

        def fake_scan(
            directory, source_label, profiles, name_sources=None, dir_profiles_loadable=True
        ):
            if source_label == "local":
                # Mirror _scan_directory: record the source AND keep first-found.
                if name_sources is not None:
                    name_sources.setdefault("developer", []).append("local")
                if "developer" not in profiles:
                    profiles["developer"] = {
                        "name": "developer",
                        "description": "Local developer",
                        "source": "local",
                    }

        mock_scan.side_effect = fake_scan

        result = list_agent_profiles()

        # Exactly one "developer", and it's the on-disk (local) copy — matches what loads.
        developer_profiles = [p for p in result if p["name"] == "developer"]
        assert len(developer_profiles) == 1
        assert developer_profiles[0]["source"] == "local"
        # built-in is scanned last, so it lands in duplicated_in — not as the winner.
        assert developer_profiles[0]["duplicated_in"] == ["built-in"]

    @patch("cli_agent_orchestrator.services.settings_service.get_extra_agent_dirs", return_value=[])
    @patch("cli_agent_orchestrator.services.settings_service.get_agent_dirs", return_value={})
    @patch("cli_agent_orchestrator.utils.agent_profiles._scan_directory")
    @patch("cli_agent_orchestrator.utils.agent_profiles.LOCAL_AGENT_STORE_DIR")
    @patch("cli_agent_orchestrator.utils.agent_profiles.resources")
    def test_list_agent_profiles_includes_builtin_profiles(
        self, mock_resources, mock_local_dir, mock_scan, mock_get_agent_dirs, mock_get_extra_dirs
    ):
        """Test that built-in profiles are included and marked with source 'built-in'."""
        from cli_agent_orchestrator.utils.agent_profiles import list_agent_profiles

        # Setup two built-in profiles
        mock_file1 = MagicMock()
        mock_file1.name = "developer.md"
        mock_file1.read_text.return_value = "---\ndescription: Developer agent\n---\nPrompt"
        mock_file2 = MagicMock()
        mock_file2.name = "reviewer.md"
        mock_file2.read_text.return_value = "---\ndescription: Reviewer agent\n---\nPrompt"
        mock_agent_store = MagicMock()
        mock_agent_store.iterdir.return_value = [mock_file1, mock_file2]
        mock_resources.files.return_value = mock_agent_store

        # No local, provider, or extra dirs
        mock_local_dir.exists.return_value = False

        result = list_agent_profiles()

        # Verify built-in profiles are present with correct source
        names = {p["name"] for p in result}
        assert "developer" in names
        assert "reviewer" in names
        for p in result:
            assert p["source"] == "built-in"

    @patch("cli_agent_orchestrator.services.settings_service.get_extra_agent_dirs")
    @patch("cli_agent_orchestrator.services.settings_service.get_agent_dirs")
    @patch("cli_agent_orchestrator.utils.agent_profiles._scan_directory")
    @patch("cli_agent_orchestrator.utils.agent_profiles.LOCAL_AGENT_STORE_DIR")
    @patch("cli_agent_orchestrator.utils.agent_profiles.resources")
    def test_list_agent_profiles_handles_nonexistent_directories(
        self, mock_resources, mock_local_dir, mock_scan, mock_get_agent_dirs, mock_get_extra_dirs
    ):
        """Test that nonexistent directories are handled gracefully without errors."""
        from cli_agent_orchestrator.utils.agent_profiles import list_agent_profiles

        # No built-in profiles (simulate error)
        mock_resources.files.side_effect = Exception("Package not found")

        # Local store does not exist
        mock_local_dir.exists.return_value = False

        # Provider dirs point to nonexistent paths
        mock_get_agent_dirs.return_value = {
            "kiro_cli": "/nonexistent/kiro/agents",
            "cao_installed": "/nonexistent/cao/agents",
        }
        mock_get_extra_dirs.return_value = ["/nonexistent/extra/dir"]

        result = list_agent_profiles()

        # Should return empty list without raising any exceptions
        assert isinstance(result, list)

    @patch("cli_agent_orchestrator.services.settings_service.get_extra_agent_dirs")
    @patch("cli_agent_orchestrator.services.settings_service.get_agent_dirs", return_value={})
    @patch("cli_agent_orchestrator.utils.agent_profiles._scan_directory")
    @patch("cli_agent_orchestrator.utils.agent_profiles.LOCAL_AGENT_STORE_DIR")
    @patch("cli_agent_orchestrator.utils.agent_profiles.resources")
    def test_list_agent_profiles_scans_extra_dirs_from_settings(
        self, mock_resources, mock_local_dir, mock_scan, mock_get_agent_dirs, mock_get_extra_dirs
    ):
        """Test that extra_dirs from settings service are scanned for profiles."""
        from cli_agent_orchestrator.utils.agent_profiles import list_agent_profiles

        # No built-in profiles
        mock_agent_store = MagicMock()
        mock_agent_store.iterdir.return_value = []
        mock_resources.files.return_value = mock_agent_store

        # No local store
        mock_local_dir.exists.return_value = False

        # Extra dirs from settings
        mock_get_extra_dirs.return_value = [
            "/custom/agents/dir1",
            "/custom/agents/dir2",
        ]

        scan_calls = []

        def track_scan(
            directory, source_label, profiles, name_sources=None, dir_profiles_loadable=True
        ):
            scan_calls.append((str(directory), source_label))
            if str(directory) == "/custom/agents/dir1":
                profiles["custom-agent1"] = {
                    "name": "custom-agent1",
                    "description": "Custom agent 1",
                    "source": "custom",
                }
            elif str(directory) == "/custom/agents/dir2":
                profiles["custom-agent2"] = {
                    "name": "custom-agent2",
                    "description": "Custom agent 2",
                    "source": "custom",
                }

        mock_scan.side_effect = track_scan

        result = list_agent_profiles()

        # Verify extra dirs were scanned with "custom" source label
        extra_scans = [(d, l) for d, l in scan_calls if l == "custom"]
        assert len(extra_scans) == 2
        assert ("/custom/agents/dir1", "custom") in extra_scans
        assert ("/custom/agents/dir2", "custom") in extra_scans

        # Verify profiles from extra dirs are returned
        names = [p["name"] for p in result]
        assert "custom-agent1" in names
        assert "custom-agent2" in names

    @patch("cli_agent_orchestrator.services.settings_service.get_extra_agent_dirs", return_value=[])
    @patch("cli_agent_orchestrator.services.settings_service.get_agent_dirs", return_value={})
    @patch("cli_agent_orchestrator.utils.agent_profiles._scan_directory")
    @patch("cli_agent_orchestrator.utils.agent_profiles.LOCAL_AGENT_STORE_DIR")
    @patch("cli_agent_orchestrator.utils.agent_profiles.resources")
    def test_list_agent_profiles_returns_sorted_by_name(
        self, mock_resources, mock_local_dir, mock_scan, mock_get_agent_dirs, mock_get_extra_dirs
    ):
        """Test that returned profiles are sorted alphabetically by name."""
        from cli_agent_orchestrator.utils.agent_profiles import list_agent_profiles

        # Built-in profiles in non-alphabetical order
        mock_file_z = MagicMock()
        mock_file_z.name = "zebra.md"
        mock_file_z.read_text.return_value = "---\ndescription: Zebra\n---\nPrompt"
        mock_file_a = MagicMock()
        mock_file_a.name = "alpha.md"
        mock_file_a.read_text.return_value = "---\ndescription: Alpha\n---\nPrompt"
        mock_file_m = MagicMock()
        mock_file_m.name = "middle.md"
        mock_file_m.read_text.return_value = "---\ndescription: Middle\n---\nPrompt"
        mock_agent_store = MagicMock()
        mock_agent_store.iterdir.return_value = [mock_file_z, mock_file_a, mock_file_m]
        mock_resources.files.return_value = mock_agent_store

        mock_local_dir.exists.return_value = False

        result = list_agent_profiles()

        names = [p["name"] for p in result]
        assert names == sorted(names)
        assert names == ["alpha", "middle", "zebra"]


class TestScanDirectory:
    """Tests for _scan_directory helper function."""

    def test_scan_directory_skips_nonexistent_directory(self, tmp_path):
        """Test that _scan_directory does nothing for nonexistent directories."""
        from cli_agent_orchestrator.utils.agent_profiles import _scan_directory

        nonexistent = tmp_path / "does_not_exist"
        profiles = {}
        _scan_directory(nonexistent, "test", profiles)
        assert profiles == {}

    def test_scan_directory_finds_md_files(self, tmp_path):
        """Test that _scan_directory finds .md files in a directory."""
        from cli_agent_orchestrator.utils.agent_profiles import _scan_directory

        # Create a .md file with frontmatter
        md_file = tmp_path / "my-agent.md"
        md_file.write_text("---\ndescription: My agent\n---\nSystem prompt")

        profiles = {}
        _scan_directory(tmp_path, "local", profiles)

        assert "my-agent" in profiles
        assert profiles["my-agent"]["name"] == "my-agent"
        assert profiles["my-agent"]["description"] == "My agent"
        assert profiles["my-agent"]["source"] == "local"

    def test_scan_directory_finds_subdirectory_profiles(self, tmp_path):
        """Test that _scan_directory finds agent.md inside subdirectories."""
        from cli_agent_orchestrator.utils.agent_profiles import _scan_directory

        # Create a subdirectory with agent.md
        agent_dir = tmp_path / "sub-agent"
        agent_dir.mkdir()
        agent_md = agent_dir / "agent.md"
        agent_md.write_text("---\ndescription: Sub agent\n---\nPrompt content")

        profiles = {}
        _scan_directory(tmp_path, "kiro", profiles)

        assert "sub-agent" in profiles
        assert profiles["sub-agent"]["description"] == "Sub agent"
        assert profiles["sub-agent"]["source"] == "kiro"

    def test_scan_directory_does_not_overwrite_existing_profile(self, tmp_path):
        """Test that _scan_directory does not overwrite an already-discovered profile."""
        from cli_agent_orchestrator.utils.agent_profiles import _scan_directory

        md_file = tmp_path / "existing.md"
        md_file.write_text("---\ndescription: New version\n---\nPrompt")

        profiles = {
            "existing": {
                "name": "existing",
                "description": "Original version",
                "source": "built-in",
            }
        }
        _scan_directory(tmp_path, "local", profiles)

        # Should retain the original profile
        assert profiles["existing"]["description"] == "Original version"
        assert profiles["existing"]["source"] == "built-in"


class TestLoadAgentProfileEnvResolution:
    """Tests for env var resolution during agent profile loading."""

    @staticmethod
    def _write_profile(profile_path: Path, body: str) -> None:
        profile_path.write_text(
            "---\n"
            "name: service-agent\n"
            "description: Service agent\n"
            "mcpServers:\n"
            "  service:\n"
            "    command: service-mcp\n"
            "    env:\n"
            "      API_TOKEN: ${API_TOKEN}\n"
            "      OPTIONAL_VALUE: ${OPTIONAL_VALUE}\n"
            "---\n"
            f"{body}\n"
        )

    @patch("cli_agent_orchestrator.services.settings_service.get_extra_agent_dirs", return_value=[])
    @patch("cli_agent_orchestrator.services.settings_service.get_agent_dirs", return_value={})
    def test_load_agent_profile_resolves_vars_in_mcp_servers_and_body(
        self, mock_get_agent_dirs, mock_get_extra_dirs, tmp_path, monkeypatch
    ):
        """Vars in frontmatter and body should resolve from the managed env file."""
        local_store_dir = tmp_path / "agent-store"
        local_store_dir.mkdir()
        env_file = tmp_path / ".env"
        env_file.write_text("API_TOKEN=resolved-secret\nOPTIONAL_VALUE=resolved-optional\n")
        profile_path = local_store_dir / "service-agent.md"
        self._write_profile(profile_path, "Body token: ${API_TOKEN}")

        monkeypatch.setattr(
            "cli_agent_orchestrator.utils.agent_profiles.LOCAL_AGENT_STORE_DIR", local_store_dir
        )
        monkeypatch.setattr("cli_agent_orchestrator.utils.env.CAO_ENV_FILE", env_file)

        profile = load_agent_profile("service-agent")

        assert profile.system_prompt == "Body token: resolved-secret"
        assert profile.mcpServers is not None
        assert profile.mcpServers["service"]["env"] == {
            "API_TOKEN": "resolved-secret",
            "OPTIONAL_VALUE": "resolved-optional",
        }

    @patch("cli_agent_orchestrator.services.settings_service.get_extra_agent_dirs", return_value=[])
    @patch("cli_agent_orchestrator.services.settings_service.get_agent_dirs", return_value={})
    def test_load_agent_profile_leaves_missing_vars_intact(
        self, mock_get_agent_dirs, mock_get_extra_dirs, tmp_path, monkeypatch
    ):
        """Missing vars should remain as placeholders without raising."""
        local_store_dir = tmp_path / "agent-store"
        local_store_dir.mkdir()
        profile_path = local_store_dir / "service-agent.md"
        self._write_profile(profile_path, "Body token: ${API_TOKEN}")

        monkeypatch.setattr(
            "cli_agent_orchestrator.utils.agent_profiles.LOCAL_AGENT_STORE_DIR", local_store_dir
        )
        monkeypatch.setattr("cli_agent_orchestrator.utils.env.CAO_ENV_FILE", tmp_path / ".env")

        profile = load_agent_profile("service-agent")

        assert profile.system_prompt == "Body token: ${API_TOKEN}"
        assert profile.mcpServers is not None
        assert profile.mcpServers["service"]["env"]["API_TOKEN"] == "${API_TOKEN}"

    @patch("cli_agent_orchestrator.services.settings_service.get_extra_agent_dirs", return_value=[])
    @patch("cli_agent_orchestrator.services.settings_service.get_agent_dirs", return_value={})
    def test_load_agent_profile_without_placeholders_matches_existing_behavior(
        self, mock_get_agent_dirs, mock_get_extra_dirs, tmp_path, monkeypatch
    ):
        """Profiles without placeholders should load unchanged."""
        local_store_dir = tmp_path / "agent-store"
        local_store_dir.mkdir()
        profile_path = local_store_dir / "plain-agent.md"
        profile_path.write_text(
            "---\nname: plain-agent\ndescription: Plain agent\n---\nPlain system prompt\n"
        )

        monkeypatch.setattr(
            "cli_agent_orchestrator.utils.agent_profiles.LOCAL_AGENT_STORE_DIR", local_store_dir
        )
        monkeypatch.setattr("cli_agent_orchestrator.utils.env.CAO_ENV_FILE", tmp_path / ".env")

        profile = load_agent_profile("plain-agent")

        assert profile.name == "plain-agent"
        assert profile.description == "Plain agent"
        assert profile.system_prompt == "Plain system prompt"

    @patch("cli_agent_orchestrator.services.settings_service.get_extra_agent_dirs", return_value=[])
    @patch("cli_agent_orchestrator.services.settings_service.get_agent_dirs", return_value={})
    @patch("cli_agent_orchestrator.utils.agent_profiles.resources.files")
    def test_load_agent_profile_builtin_store_fallback_resolves_vars(
        self, mock_files, mock_get_agent_dirs, mock_get_extra_dirs, tmp_path, monkeypatch
    ):
        """Built-in store fallback should apply env resolution before parsing."""
        builtin_store_dir = tmp_path / "builtin-store"
        builtin_store_dir.mkdir()
        env_file = tmp_path / ".env"
        env_file.write_text("API_TOKEN=builtin-secret\n")
        profile_path = builtin_store_dir / "service-agent.md"
        self._write_profile(profile_path, "Body token: ${API_TOKEN}")

        mock_files.return_value = builtin_store_dir
        monkeypatch.setattr(
            "cli_agent_orchestrator.utils.agent_profiles.LOCAL_AGENT_STORE_DIR",
            tmp_path / "missing-local-store",
        )
        monkeypatch.setattr("cli_agent_orchestrator.utils.env.CAO_ENV_FILE", env_file)

        profile = load_agent_profile("service-agent")

        assert profile.system_prompt == "Body token: builtin-secret"
        assert profile.mcpServers is not None
        assert profile.mcpServers["service"]["env"]["API_TOKEN"] == "builtin-secret"


class TestCodexConfigParsing:
    """codexConfig frontmatter parses into the AgentProfile field."""

    def test_codex_config_parses_dotted_keys_and_mixed_value_types(self):
        text = (
            "---\n"
            "name: codex-agent\n"
            "description: Codex agent with inline config\n"
            "provider: codex\n"
            "codexConfig:\n"
            '  model_reasoning_effort: "xhigh"\n'
            '  service_tier: "fast"\n'
            "  features.fast_mode: true\n"
            "---\n"
            "System prompt content"
        )

        profile = parse_agent_profile_text(text, "codex-agent")

        assert profile.codexConfig == {
            "model_reasoning_effort": "xhigh",
            "service_tier": "fast",
            "features.fast_mode": True,
        }

    def test_codex_config_defaults_to_none_when_absent(self):
        text = (
            "---\n"
            "name: codex-agent\n"
            "description: Codex agent without inline config\n"
            "provider: codex\n"
            "---\n"
            "System prompt content"
        )

        profile = parse_agent_profile_text(text, "codex-agent")

        assert profile.codexConfig is None


class TestGrokNativeWorkflowsParsing:
    """Grok's native-workflow opt-in is a typed profile setting."""

    def test_grok_native_workflows_is_opt_in(self):
        text = (
            "---\n"
            "name: grok-native\n"
            "description: Grok agent with native workers\n"
            "provider: grok_cli\n"
            "grokNativeWorkflows: true\n"
            "---\n"
            "System prompt content"
        )

        profile = parse_agent_profile_text(text, "grok-native")

        assert profile.grokNativeWorkflows is True

    def test_omitted_grok_native_workflows_preserves_profile_api_compatibility(self):
        profile = AgentProfile(name="grok-default", description="Grok agent")

        assert profile.grokNativeWorkflows is None


class TestWorkspaceTrustAutoAccept:
    """``workspace_trust_auto_accept`` takes only a YAML boolean (#2227)."""

    @staticmethod
    def _text(value: str) -> str:
        return f"---\nname: w\ndescription: d\nworkspace_trust_auto_accept: {value}\n---\nPrompt"

    @pytest.mark.parametrize("value, expected", [("true", True), ("false", False)])
    def test_boolean_is_read(self, value, expected):
        assert parse_agent_profile_text(self._text(value), "w").workspace_trust_auto_accept is (
            expected
        )

    @pytest.mark.parametrize("value", ['"false"', "0"])
    def test_other_types_are_refused(self, value):
        with pytest.raises(ValueError, match="workspace_trust_auto_accept"):
            parse_agent_profile_text(self._text(value), "w")


class TestMcpServersNonFiniteNumbers:
    """A non-finite number in ``mcpServers`` is refused once, when the profile loads (#1831).

    YAML reads ``.inf``, ``-.inf``, ``.nan`` and an overflowing float such as
    ``1.0e+400`` as non-finite floats. Providers write ``mcpServers`` out with
    ``json.dumps``, which turns them into ``Infinity`` or ``NaN``: not JSON, so the
    CLI that reads the file starts without its MCP servers.
    """

    @staticmethod
    def _profile_text(mcp_block: str) -> str:
        return (
            "---\n"
            "name: nonfinite-agent\n"
            "description: Agent with an MCP server block\n"
            "mcpServers:\n"
            f"{mcp_block}"
            "---\n"
            "System prompt content"
        )

    @pytest.mark.parametrize(
        "mcp_block, key_path",
        [
            pytest.param(
                "  foo:\n    command: foo-server\n    env:\n      TIMEOUT: .inf\n",
                "mcpServers.foo.env.TIMEOUT",
                id="inf-nested-in-env",
            ),
            pytest.param(
                "  foo:\n    command: foo-server\n    env:\n      TIMEOUT: -.inf\n",
                "mcpServers.foo.env.TIMEOUT",
                id="negative-inf-nested-in-env",
            ),
            pytest.param(
                "  foo:\n    command: foo-server\n    env:\n      TIMEOUT: .nan\n",
                "mcpServers.foo.env.TIMEOUT",
                id="nan-nested-in-env",
            ),
            pytest.param(
                "  foo:\n    command: foo-server\n    env:\n      TIMEOUT: 1.0e+400\n",
                "mcpServers.foo.env.TIMEOUT",
                id="overflowing-float-nested-in-env",
            ),
            pytest.param(
                "  foo:\n    command: foo-server\n    timeout: .inf\n",
                "mcpServers.foo.timeout",
                id="inf-directly-under-server",
            ),
            pytest.param(
                "  foo:\n    command: foo-server\n    args:\n      - --ok\n      - .nan\n",
                "mcpServers.foo.args[1]",
                id="nan-inside-a-list",
            ),
            pytest.param(
                "  foo:\n    command: foo-server\n    args:\n      - - 1\n        - -.inf\n",
                "mcpServers.foo.args[0][1]",
                id="negative-inf-inside-nested-lists",
            ),
        ],
    )
    def test_non_finite_number_is_rejected_with_its_key_path(self, mcp_block, key_path):
        with pytest.raises(ValueError) as excinfo:
            parse_agent_profile_text(self._profile_text(mcp_block), "nonfinite-agent")

        message = str(excinfo.value)
        assert key_path in message
        assert "nonfinite-agent" in message
        assert "fix the profile" in message.lower()

    def test_load_agent_profile_keeps_the_error_type_for_invalid_profiles(
        self, tmp_path, monkeypatch
    ):
        """``load_agent_profile`` re-raises a ``ValueError`` as is, so the error type does not change."""
        local_store = tmp_path / "agent-store"
        local_store.mkdir()
        (local_store / "nonfinite-agent.md").write_text(
            self._profile_text("  foo:\n    command: foo-server\n    timeout: .inf\n")
        )
        monkeypatch.setattr(
            "cli_agent_orchestrator.utils.agent_profiles.LOCAL_AGENT_STORE_DIR", local_store
        )
        monkeypatch.setattr(
            "cli_agent_orchestrator.services.settings_service.get_agent_dirs", lambda: {}
        )
        monkeypatch.setattr(
            "cli_agent_orchestrator.services.settings_service.get_extra_agent_dirs", lambda: []
        )
        monkeypatch.setattr(
            "cli_agent_orchestrator.utils.agent_profiles.resolve_env_vars", lambda text: text
        )

        with pytest.raises(ValueError, match=r"mcpServers\.foo\.timeout"):
            load_agent_profile("nonfinite-agent")

    def test_model_built_directly_is_checked_too(self):
        """Every route to ``AgentProfile`` passes the check, not only the text parser."""
        with pytest.raises(ValueError, match=r"mcpServers\.foo\.timeout"):
            AgentProfile(
                name="direct", description="d", mcpServers={"foo": {"timeout": float("inf")}}
            )

    def test_self_referencing_mcp_servers_do_not_hang_the_check(self):
        """A YAML anchor can make a mapping contain itself; the walk must still end."""
        servers: dict = {"foo": {"command": "foo-server"}}
        servers["foo"]["self"] = servers["foo"]

        profile = AgentProfile(name="cyclic", description="d", mcpServers=servers)

        assert profile.mcpServers is not None

    def test_valid_numbers_booleans_and_strings_still_load(self):
        text = self._profile_text(
            "  foo:\n"
            "    command: foo-server\n"
            "    timeout: 30\n"
            "    ratio: 1.5\n"
            "    negative: -2.25\n"
            "    enabled: true\n"
            "    args:\n"
            "      - --port\n"
            "      - 8080\n"
            "      - 0.5\n"
            "    env:\n"
            '      NAME: "inf"\n'
            '      OTHER: ".nan"\n'
        )

        profile = parse_agent_profile_text(text, "nonfinite-agent")

        assert profile.mcpServers == {
            "foo": {
                "command": "foo-server",
                "timeout": 30,
                "ratio": 1.5,
                "negative": -2.25,
                "enabled": True,
                "args": ["--port", 8080, 0.5],
                "env": {"NAME": "inf", "OTHER": ".nan"},
            }
        }

    def test_error_message_without_named_profile(self):
        """When profile name is empty or falsy, the error message does not quote it."""
        with pytest.raises(ValueError) as excinfo:
            AgentProfile(name="", description="d", mcpServers={"foo": {"timeout": float("inf")}})

        message = str(excinfo.value)
        assert "agent profile has" in message
        assert "agent profile ''" not in message  # Must not quote the empty name
        assert "mcpServers.foo.timeout" in message
        assert "fix the profile" in message.lower()

    def test_none_mcp_servers_is_accepted(self):
        """An explicitly-passed None for mcpServers is accepted and preserved."""
        profile = AgentProfile(name="demo", description="d", mcpServers=None)

        assert profile.mcpServers is None

    def test_shared_list_object_in_mcp_servers_does_not_hang_check(self):
        """When the same list object is reused in mcpServers, the cycle walk skips it on second visit."""
        shared_args = ["--server", "1234"]
        servers = {
            "first": {"command": "cmd1", "args": shared_args},
            "second": {"command": "cmd2", "args": shared_args},
        }

        profile = AgentProfile(name="shared-list", description="d", mcpServers=servers)

        assert profile.mcpServers is not None
        assert profile.mcpServers["first"]["args"] is shared_args
        assert profile.mcpServers["second"]["args"] is shared_args

    def test_tuple_holding_inf_is_rejected_with_path(self):
        """Tuples containing non-finite numbers are rejected with the correct path."""
        with pytest.raises(ValueError) as excinfo:
            AgentProfile(
                name="tuple-test",
                description="d",
                mcpServers={"f": {"t": (float("inf"),)}},
            )

        message = str(excinfo.value)
        assert "mcpServers.f.t[0]" in message
        assert "tuple-test" in message
        assert "fix the profile" in message.lower()


class TestMcpServersErrorsKeepValuesOut:
    """A validation error never quotes ``mcpServers`` values (review finding on #1840).

    ``load_agent_profile`` resolves ``${VAR}`` from the managed ``.env`` before it builds
    ``AgentProfile``, so by the time a validator raises, ``mcpServers`` may hold a real
    credential. Pydantic puts a truncated repr of the failing input into the error text,
    keeping the start and the end of it, and that text reaches HTTP responses
    (``detail=str(e)``) and logs.

    ``LEAK_MARKER`` stands in for that credential. It is a deliberately fake, low-entropy
    string, so the secret scanner has nothing to flag, and its last 12 characters are
    checked on their own because the truncated repr keeps the end of the input.
    """

    LEAK_MARKER = "planted-value-zzzzzzzzzzzz-tail-marker"
    LEAK_TAIL = LEAK_MARKER[-12:]

    @staticmethod
    def _use_store(tmp_path, monkeypatch, text, env_values=None):
        """Point ``load_agent_profile`` at one profile; resolve ``${NAME}`` from ``env_values``."""
        local_store = tmp_path / "agent-store"
        local_store.mkdir()
        (local_store / "leaky-agent.md").write_text(text)
        monkeypatch.setattr(
            "cli_agent_orchestrator.utils.agent_profiles.LOCAL_AGENT_STORE_DIR", local_store
        )
        monkeypatch.setattr(
            "cli_agent_orchestrator.services.settings_service.get_agent_dirs", lambda: {}
        )
        monkeypatch.setattr(
            "cli_agent_orchestrator.services.settings_service.get_extra_agent_dirs", lambda: []
        )

        def resolve(raw: str) -> str:
            for name, value in (env_values or {}).items():
                raw = raw.replace("${" + name + "}", value)
            return raw

        monkeypatch.setattr("cli_agent_orchestrator.utils.agent_profiles.resolve_env_vars", resolve)

    def test_resolved_env_secret_is_not_in_the_error_for_a_non_finite_number(
        self, tmp_path, monkeypatch
    ):
        """The planted value comes last in the dict, where the truncated repr keeps it."""
        text = (
            "---\n"
            "name: leaky-agent\n"
            "description: Agent whose MCP block fails validation\n"
            "mcpServers:\n"
            "  foo:\n"
            "    command: foo-server\n"
            "    timeout: .inf\n"
            "    env:\n"
            "      API_TOKEN: ${API_TOKEN}\n"
            "---\n"
            "System prompt content"
        )
        self._use_store(tmp_path, monkeypatch, text, {"API_TOKEN": self.LEAK_MARKER})

        with pytest.raises(ValueError) as excinfo:
            load_agent_profile("leaky-agent")

        message = str(excinfo.value)
        assert "mcpServers.foo.timeout" in message  # the useful part is still there
        assert self.LEAK_MARKER not in message
        assert self.LEAK_TAIL not in message  # no tail of it either
        assert "input_value" not in message

    def test_authorization_header_is_not_in_the_error_for_a_non_finite_number(
        self, tmp_path, monkeypatch
    ):
        text = (
            "---\n"
            "name: leaky-agent\n"
            "description: Agent whose MCP block fails validation\n"
            "mcpServers:\n"
            "  remote:\n"
            "    url: https://mcp.example.com\n"
            "    retry_delay: -.inf\n"
            "    headers:\n"
            "      Authorization: Bearer ${API_TOKEN}\n"
            "---\n"
            "System prompt content"
        )
        self._use_store(tmp_path, monkeypatch, text, {"API_TOKEN": self.LEAK_MARKER})

        with pytest.raises(ValueError) as excinfo:
            load_agent_profile("leaky-agent")

        message = str(excinfo.value)
        assert "mcpServers.remote.retry_delay" in message
        assert self.LEAK_MARKER not in message
        assert self.LEAK_TAIL not in message
        assert "input_value" not in message

    def test_type_error_on_mcp_servers_does_not_quote_the_value(self):
        """The built-in type check (no custom validator) must not echo the input either."""
        with pytest.raises(ValueError) as excinfo:
            AgentProfile(name="typed", description="d", mcpServers=self.LEAK_MARKER)

        message = str(excinfo.value)
        assert "mcpServers" in message
        assert self.LEAK_MARKER not in message
        assert "input_value" not in message
