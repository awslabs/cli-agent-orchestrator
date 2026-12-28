"""Tests for the install service."""

import json
import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

import frontmatter
import pytest
import requests  # type: ignore[import-untyped]

from cli_agent_orchestrator.constants import DEFAULT_PROVIDER
from cli_agent_orchestrator.models.agent_profile import AgentProfile
from cli_agent_orchestrator.services.install_service import (
    InstallResult,
    install_agent,
    installed_kiro_tools,
    kiro_install_predates_native_enforcement,
)
from cli_agent_orchestrator.utils.skill_injection import refresh_agent_md_prompt
from cli_agent_orchestrator.utils.tool_mapping import kiro_agent_tools


def _profile_text(*, name: str, include_prompt: bool = True, provider: str | None = None) -> str:
    """Build a profile fixture with env placeholders in prompt and MCP config."""
    prompt_lines = "Fallback prompt\n" if include_prompt else ""
    provider_line = f"provider: {provider}\n" if provider else ""
    return (
        "---\n"
        f"name: {name}\n"
        "description: Test agent\n"
        f"{provider_line}"
        "role: developer\n"
        "mcpServers:\n"
        "  service:\n"
        "    command: service-mcp\n"
        "    env:\n"
        "      API_TOKEN: ${API_TOKEN}\n"
        "      BASE_URL: ${BASE_URL}\n"
        f"prompt: |\n  {prompt_lines}"
        "---\n"
        "Use the service at ${BASE_URL} with token ${API_TOKEN}.\n"
    )


@pytest.fixture
def install_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Path]:
    """Patch install-related filesystem paths into a temp workspace."""
    local_store_dir = tmp_path / "agent-store"
    context_dir = tmp_path / "agent-context"
    kiro_dir = tmp_path / "kiro"
    copilot_dir = tmp_path / "copilot"
    provider_dir = tmp_path / "provider"
    extra_dir = tmp_path / "extra"
    env_file = tmp_path / ".env"

    for path in (
        local_store_dir,
        context_dir,
        kiro_dir,
        copilot_dir,
        provider_dir,
        extra_dir,
    ):
        path.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(
        "cli_agent_orchestrator.services.profile_store.LOCAL_AGENT_STORE_DIR",
        local_store_dir,
    )
    monkeypatch.setattr(
        "cli_agent_orchestrator.utils.agent_profiles.LOCAL_AGENT_STORE_DIR",
        local_store_dir,
    )
    monkeypatch.setattr(
        "cli_agent_orchestrator.services.install_service.AGENT_CONTEXT_DIR",
        context_dir,
    )
    monkeypatch.setattr("cli_agent_orchestrator.services.install_service.KIRO_AGENTS_DIR", kiro_dir)
    monkeypatch.setattr(
        "cli_agent_orchestrator.services.install_service.COPILOT_AGENTS_DIR",
        copilot_dir,
    )
    monkeypatch.setattr("cli_agent_orchestrator.utils.env.CAO_ENV_FILE", env_file)
    monkeypatch.setattr(
        "cli_agent_orchestrator.services.settings_service.get_agent_dirs",
        lambda: {"kiro_cli": str(provider_dir)},
    )
    monkeypatch.setattr(
        "cli_agent_orchestrator.services.settings_service.get_extra_agent_dirs",
        lambda: [str(extra_dir)],
    )

    return {
        "local_store_dir": local_store_dir,
        "context_dir": context_dir,
        "kiro_dir": kiro_dir,
        "copilot_dir": copilot_dir,
        "provider_dir": provider_dir,
        "extra_dir": extra_dir,
        "env_file": env_file,
    }


class TestInstallAgent:
    """Tests for install_service.install_agent."""

    def test_install_from_name_uses_provider_dirs_and_writes_context_only(
        self, install_paths: dict[str, Path]
    ) -> None:
        """Bare profile names should resolve from configured provider directories."""
        provider_profile = install_paths["provider_dir"] / "service-agent" / "agent.md"
        provider_profile.parent.mkdir(parents=True, exist_ok=True)
        provider_profile.write_text(_profile_text(name="service-agent"), encoding="utf-8")

        result = install_agent("service-agent", "claude_code")

        assert result.success is True
        assert result.agent_name == "service-agent"
        assert result.agent_file is None
        assert result.unresolved_vars == ["API_TOKEN", "BASE_URL"]
        context_text = (install_paths["context_dir"] / "service-agent.md").read_text(
            encoding="utf-8"
        )
        assert "${API_TOKEN}" in context_text
        assert "${BASE_URL}" in context_text

    def test_unresolved_vars_leave_out_escapes_and_values(
        self, install_paths: dict[str, Path]
    ) -> None:
        """``$${NAME}`` is literal text, and so is ``${NAME}`` in a value."""
        profile = install_paths["provider_dir"] / "service-agent" / "agent.md"
        profile.parent.mkdir(parents=True, exist_ok=True)
        text = _profile_text(name="service-agent")
        profile.write_text(f"{text}\n$${{LITERAL}} $${{BASE_URL}} ${{MISSING}}\n", encoding="utf-8")

        result = install_agent(
            "service-agent",
            "claude_code",
            env_vars={"BASE_URL": "http://h/${IN_VALUE}", "API_TOKEN": "x"},
        )

        assert result.success is True
        assert result.unresolved_vars == ["MISSING"]

    def test_install_from_flat_profile_in_provider_dir(
        self, install_paths: dict[str, Path]
    ) -> None:
        """Flat <provider_dir>/<name>.md layout should be resolved correctly."""
        flat_profile = install_paths["provider_dir"] / "flat-agent.md"
        flat_profile.write_text(_profile_text(name="flat-agent"), encoding="utf-8")

        result = install_agent("flat-agent", "claude_code")

        assert result.success is True
        assert result.agent_name == "flat-agent"

    def test_install_from_extra_dir_flat_profile(self, install_paths: dict[str, Path]) -> None:
        """Flat <extra_dir>/<name>.md layout in extra dirs should be resolved correctly."""
        flat_profile = install_paths["extra_dir"] / "extra-agent.md"
        flat_profile.write_text(_profile_text(name="extra-agent"), encoding="utf-8")

        result = install_agent("extra-agent", "claude_code")

        assert result.success is True
        assert result.agent_name == "extra-agent"

    def test_install_from_extra_dir_nested_profile(self, install_paths: dict[str, Path]) -> None:
        """Nested <extra_dir>/<name>/agent.md layout should be resolved correctly."""
        nested_dir = install_paths["extra_dir"] / "nested-agent"
        nested_dir.mkdir()
        (nested_dir / "agent.md").write_text(_profile_text(name="nested-agent"), encoding="utf-8")

        result = install_agent("nested-agent", "claude_code")

        assert result.success is True
        assert result.agent_name == "nested-agent"

    def test_install_from_url_downloads_and_writes_kiro_config(
        self, install_paths: dict[str, Path]
    ) -> None:
        """URL sources should be downloaded into the local store and installed for Kiro CLI."""
        mock_response = MagicMock()
        mock_response.text = _profile_text(name="downloaded-agent")
        mock_response.is_redirect = False
        mock_response.raise_for_status.return_value = None

        with patch(
            "cli_agent_orchestrator.services.install_service.requests.get",
            return_value=mock_response,
        ) as mock_get:
            result = install_agent(
                "https://raw.githubusercontent.com/org/repo/main/downloaded-agent.md",
                "kiro_cli",
                {"API_TOKEN": "secret-token"},
            )

        assert result.success is True
        assert result.agent_name == "downloaded-agent"
        assert result.source_kind == "url"
        assert result.unresolved_vars == ["BASE_URL"]
        mock_get.assert_called_once_with(
            "https://raw.githubusercontent.com/org/repo/main/downloaded-agent.md",
            timeout=(5, 30),
            allow_redirects=False,
        )
        assert (install_paths["local_store_dir"] / "downloaded-agent.md").exists()

        kiro_config = json.loads((install_paths["kiro_dir"] / "downloaded-agent.json").read_text())
        assert kiro_config["mcpServers"]["service"]["env"]["API_TOKEN"] == "secret-token"
        assert kiro_config["mcpServers"]["service"]["env"]["BASE_URL"] == "${BASE_URL}"

    def test_install_from_local_store_writes_copilot_config(
        self, install_paths: dict[str, Path]
    ) -> None:
        """Bare names resolved from the local store should be converted for Copilot.

        File-path handling moved to the CLI (``_read_local_profile``)
        so the service only ever sees the bare stem. That's the shape under
        test here.
        """
        local_profile = install_paths["local_store_dir"] / "copilot-agent.md"
        local_profile.write_text(_profile_text(name="copilot-agent"), encoding="utf-8")

        result = install_agent("copilot-agent", "copilot_cli", {"API_TOKEN": "secret-token"})

        assert result.success is True
        assert result.source_kind == "name"
        agent_file = install_paths["copilot_dir"] / "copilot-agent.agent.md"
        assert agent_file.exists()
        post = frontmatter.loads(agent_file.read_text(encoding="utf-8"))
        assert post.metadata["name"] == "copilot-agent"
        assert post.metadata["description"] == "Test agent"
        assert "secret-token" in post.content

    def test_install_from_builtin_writes_kiro_config(
        self, install_paths: dict[str, Path], tmp_path: Path
    ) -> None:
        """Built-in profiles should install correctly for Kiro CLI."""
        built_in_dir = tmp_path / "builtin-agent-store"
        built_in_dir.mkdir()
        (built_in_dir / "developer.md").write_text(
            _profile_text(name="developer"), encoding="utf-8"
        )

        with patch(
            "cli_agent_orchestrator.utils.agent_profiles.resources.files",
            return_value=built_in_dir,
        ):
            result = install_agent("developer", "kiro_cli", {"API_TOKEN": "secret-token"})

        assert result.success is True
        kiro_config = json.loads((install_paths["kiro_dir"] / "developer.json").read_text())
        assert kiro_config["name"] == "developer"
        assert kiro_config["mcpServers"]["service"]["env"]["API_TOKEN"] == "secret-token"

    @pytest.mark.parametrize(
        ("frontmatter_line", "expected"),
        [
            pytest.param("", False, id="unset-means-false-as-before"),
            pytest.param("useLegacyMcpJson: true\n", True, id="profile-true-reaches-the-spec"),
            pytest.param("useLegacyMcpJson: false\n", False, id="profile-false-reaches-the-spec"),
        ],
    )
    def test_install_writes_kiro_mcp_json_flag_under_its_current_name(
        self,
        install_paths: dict[str, Path],
        tmp_path: Path,
        frontmatter_line: str,
        expected: bool,
    ) -> None:
        """The installed spec carries ``includeMcpJson`` only, with the profile's value (#1026).

        Kiro CLI retired ``useLegacyMcpJson`` and rejects a spec that carries both
        spellings, so the retired one must never be written. The profile keeps the
        historical spelling; before this test its value never reached the spec at
        all, so the ``true`` case is the one that would have failed either way.
        """
        built_in_dir = tmp_path / "builtin-agent-store"
        built_in_dir.mkdir()
        (built_in_dir / "mcp-json-agent.md").write_text(
            "---\n"
            "name: mcp-json-agent\n"
            "description: Test agent\n"
            "role: developer\n"
            f"{frontmatter_line}"
            "---\n"
            "Body.\n",
            encoding="utf-8",
        )

        with patch(
            "cli_agent_orchestrator.utils.agent_profiles.resources.files",
            return_value=built_in_dir,
        ):
            result = install_agent("mcp-json-agent", "kiro_cli")

        assert result.success is True, result.message
        kiro_config = json.loads((install_paths["kiro_dir"] / "mcp-json-agent.json").read_text())
        assert kiro_config["includeMcpJson"] is expected
        assert "useLegacyMcpJson" not in kiro_config

    def test_install_kiro_resolves_bundled_mcp_command_persisted(
        self, install_paths: dict[str, Path]
    ) -> None:
        """The bare cao-mcp-server command in a profile is resolved with
        persisted=True (PATH launcher preferred over the versioned venv
        sibling) in the written Kiro agent JSON — the config is consumed
        verbatim by kiro at later launches, so resolution must happen here.
        Wiring guard: dropping the resolve call in install_agent fails this."""
        profile_text = (
            "---\n"
            "name: cao-agent\n"
            "description: Test agent\n"
            "role: developer\n"
            "mcpServers:\n"
            "  cao-mcp-server:\n"
            "    command: cao-mcp-server\n"
            "    args: []\n"
            "prompt: |\n  Do work\n"
            "---\n"
            "Body.\n"
        )
        local_profile = install_paths["local_store_dir"] / "cao-agent.md"
        local_profile.write_text(profile_text, encoding="utf-8")

        MOD = "cli_agent_orchestrator.utils.mcp_resolution"
        with (
            patch(f"{MOD}._sibling_script", return_value="/versioned/venv/bin/cao-mcp-server"),
            patch(f"{MOD}.shutil.which", return_value="/home/u/.local/bin/cao-mcp-server"),
        ):
            result = install_agent("cao-agent", "kiro_cli")

        assert result.success is True
        kiro_config = json.loads((install_paths["kiro_dir"] / "cao-agent.json").read_text())
        entry = kiro_config["mcpServers"]["cao-mcp-server"]
        # persisted=True prefers the stable PATH launcher.
        assert entry["command"] == "/home/u/.local/bin/cao-mcp-server"

    def test_install_writes_the_universal_file_for_a_kas_profile(
        self, install_paths: dict[str, Path]
    ) -> None:
        """``engine: kas`` reads as v3, whose install writes one universal file (#1167)."""
        profile_path = install_paths["local_store_dir"] / "kas-agent.md"
        profile_path.write_text(
            "---\n"
            "name: kas-agent\n"
            "description: KAS agent\n"
            "engine: kas\n"
            "allowedTools: [fs_read]\n"
            "---\n"
            "KAS profile.\n",
            encoding="utf-8",
        )

        result = install_agent("kas-agent", "kiro_cli")

        assert result.success is True, result.message
        written = json.loads((install_paths["kiro_dir"] / "kas-agent.json").read_text())
        assert written["allowedTools"] == ["fs_read"]
        assert {"excludedTools", "permissions"} <= set(written)

    def test_one_bad_env_name_stores_none_of_the_env_values(
        self, install_paths: dict[str, Path]
    ) -> None:
        """A name that cannot be stored refuses the install before the first write."""
        local_profile = install_paths["local_store_dir"] / "developer.md"
        local_profile.write_text(_profile_text(name="developer"), encoding="utf-8")

        with patch("cli_agent_orchestrator.services.install_service.set_env_var") as persist:
            result = install_agent("developer", "claude_code", {"GOOD": "a", "BAD NAME": "b"})

        assert result.success is False
        assert "Invalid env var name" in result.message
        persist.assert_not_called()

    def test_install_resolves_env_vars_before_parsing_and_persists_them_after_the_guard(
        self, install_paths: dict[str, Path]
    ) -> None:
        """``--env`` values take part in resolution (so a ``${VAR}`` in the profile,
        including its ``name:``, is seen resolved) but are persisted to the managed
        .env file only once the ownership guard has accepted the install, so a
        refused install leaves no env side effect (round-7 review of #493)."""
        local_profile = install_paths["local_store_dir"] / "developer.md"
        local_profile.write_text(_profile_text(name="developer"), encoding="utf-8")

        call_order: list[str] = []
        parsed_texts: list[str] = []

        def track_set_env_var(key: str, value: str) -> None:
            call_order.append(f"set:{key}")

        def track_parse_agent_profile_text(resolved_text: str, profile_name: str):
            call_order.append(f"parse:{profile_name}")
            parsed_texts.append(resolved_text)
            from cli_agent_orchestrator.utils.agent_profiles import parse_agent_profile_text

            return parse_agent_profile_text(resolved_text, profile_name)

        with (
            patch(
                "cli_agent_orchestrator.services.install_service.set_env_var",
                side_effect=track_set_env_var,
            ),
            patch(
                "cli_agent_orchestrator.services.install_service.parse_agent_profile_text",
                side_effect=track_parse_agent_profile_text,
            ),
        ):
            result = install_agent("developer", "claude_code", {"API_TOKEN": "secret-token"})

        assert result.success is True
        assert call_order == ["parse:developer", "set:API_TOKEN"]
        assert "secret-token" in parsed_texts[0]
        assert "${API_TOKEN}" not in parsed_texts[0]

    def test_install_returns_failure_for_invalid_source(
        self, install_paths: dict[str, Path]
    ) -> None:
        """Missing sources should be returned as structured failures."""
        result = install_agent("missing-agent", "kiro_cli")

        assert result == InstallResult(
            success=False, message="Agent profile not found: missing-agent"
        )

    def test_install_returns_failure_for_invalid_provider(
        self, install_paths: dict[str, Path]
    ) -> None:
        """Unknown providers should fail before any source or env side effects."""
        result = install_agent("missing-agent", "bad_provider", {"API_TOKEN": "secret"})

        assert result.success is False
        assert result.message.startswith("Invalid provider 'bad_provider'.")
        assert "kiro_cli" in result.message
        assert not install_paths["env_file"].exists()

    def test_install_returns_failure_for_download_errors(
        self, install_paths: dict[str, Path]
    ) -> None:
        """Request failures should be returned as structured download errors."""
        with patch(
            "cli_agent_orchestrator.services.install_service.requests.get",
            side_effect=requests.RequestException("boom"),
        ):
            result = install_agent(
                "https://raw.githubusercontent.com/org/repo/main/missing-agent.md",
                "kiro_cli",
            )

        assert result.success is False
        assert result.message == "Failed to download agent: boom"

    def test_install_returns_failure_when_copilot_prompt_missing(
        self, install_paths: dict[str, Path]
    ) -> None:
        """Copilot installs should fail when both system_prompt and prompt are empty."""
        local_profile = install_paths["local_store_dir"] / "empty-copilot.md"
        local_profile.write_text(
            "---\nname: empty-copilot\ndescription: Test agent\nprompt: '   '\n---\n   \n",
            encoding="utf-8",
        )

        result = install_agent("empty-copilot", "copilot_cli")

        assert result.success is False
        assert "has no usable prompt content for Copilot" in result.message

    def test_install_rejects_url_without_md_suffix(self, install_paths: dict[str, Path]) -> None:
        """URL sources must point at a .md file."""
        mock_response = MagicMock()
        mock_response.text = "not a profile"
        mock_response.is_redirect = False
        mock_response.raise_for_status.return_value = None

        with patch(
            "cli_agent_orchestrator.services.install_service.requests.get",
            return_value=mock_response,
        ):
            result = install_agent(
                "https://raw.githubusercontent.com/org/repo/main/agent.txt",
                "kiro_cli",
            )

        assert result.success is False
        # Path regex is the first sanitiser on the URL branch and rejects non-.md
        # paths before the explicit suffix check is reached. Either message is a
        # correct failure — assert on the stable prefix.
        assert "Failed to install agent:" in result.message
        assert ".md" in result.message

    def test_install_returns_failure_for_unexpected_errors(
        self, install_paths: dict[str, Path]
    ) -> None:
        """Unexpected exceptions during profile processing should return a structured failure."""
        local_profile = install_paths["local_store_dir"] / "developer.md"
        local_profile.write_text(_profile_text(name="developer"), encoding="utf-8")

        with patch(
            "cli_agent_orchestrator.services.install_service.parse_agent_profile_text",
            side_effect=RuntimeError("Unexpected error"),
        ):
            result = install_agent("developer", "kiro_cli")

        assert result.success is False
        assert "Failed to install agent" in result.message
        assert "Unexpected error" in result.message


class TestInstallProviderResolution:
    """Tests for provider precedence: explicit flag > frontmatter > default (GH #414)."""

    def test_explicit_provider_wins_over_frontmatter(self, install_paths: dict[str, Path]) -> None:
        """An explicit provider argument should override the profile's frontmatter."""
        local_profile = install_paths["local_store_dir"] / "fm-agent.md"
        local_profile.write_text(
            _profile_text(name="fm-agent", provider="claude_code"), encoding="utf-8"
        )

        result = install_agent("fm-agent", "kiro_cli")

        assert result.success is True
        assert result.provider == "kiro_cli"
        assert (install_paths["kiro_dir"] / "fm-agent.json").exists()

    def test_frontmatter_provider_used_when_flag_absent(
        self, install_paths: dict[str, Path]
    ) -> None:
        """Without an explicit provider, the profile's frontmatter provider wins."""
        local_profile = install_paths["local_store_dir"] / "fm-agent.md"
        local_profile.write_text(
            _profile_text(name="fm-agent", provider="claude_code"), encoding="utf-8"
        )

        result = install_agent("fm-agent")

        assert result.success is True
        assert result.provider == "claude_code"
        # claude_code installs write a context file only — no kiro config,
        # which is exactly what the pre-fix behaviour would have produced.
        assert result.agent_file is None
        assert not (install_paths["kiro_dir"] / "fm-agent.json").exists()

    def test_default_provider_used_when_flag_and_frontmatter_absent(
        self, install_paths: dict[str, Path]
    ) -> None:
        """No flag and no frontmatter provider should fall back to DEFAULT_PROVIDER."""
        local_profile = install_paths["local_store_dir"] / "plain-agent.md"
        local_profile.write_text(_profile_text(name="plain-agent"), encoding="utf-8")

        result = install_agent("plain-agent")

        assert result.success is True
        assert result.provider == DEFAULT_PROVIDER
        assert (install_paths["kiro_dir"] / "plain-agent.json").exists()

    def test_invalid_frontmatter_provider_warns_and_falls_back(
        self, install_paths: dict[str, Path], caplog: pytest.LogCaptureFixture
    ) -> None:
        """A bogus frontmatter provider should log a warning and use the default."""
        local_profile = install_paths["local_store_dir"] / "bogus-agent.md"
        local_profile.write_text(
            _profile_text(name="bogus-agent", provider="bogus_provider"), encoding="utf-8"
        )

        with caplog.at_level(
            logging.WARNING, logger="cli_agent_orchestrator.services.install_service"
        ):
            result = install_agent("bogus-agent")

        assert result.success is True
        assert result.provider == DEFAULT_PROVIDER
        assert (install_paths["kiro_dir"] / "bogus-agent.json").exists()
        assert "invalid provider 'bogus_provider'" in caplog.text

    def test_explicit_invalid_provider_fails_before_download(
        self, install_paths: dict[str, Path]
    ) -> None:
        """An explicit bad provider must fail fast BEFORE any URL download."""
        with patch("cli_agent_orchestrator.services.install_service.requests.get") as mock_get:
            result = install_agent(
                "https://raw.githubusercontent.com/org/repo/main/agent.md",
                "bad_provider",
            )

        assert result.success is False
        assert result.message.startswith("Invalid provider 'bad_provider'.")
        mock_get.assert_not_called()

    def test_builtin_profile_without_frontmatter_provider_uses_default(
        self, install_paths: dict[str, Path], tmp_path: Path
    ) -> None:
        """Built-in store profiles carry no frontmatter provider — bare installs keep the default."""
        built_in_dir = tmp_path / "builtin-agent-store"
        built_in_dir.mkdir()
        (built_in_dir / "developer.md").write_text(
            _profile_text(name="developer"), encoding="utf-8"
        )

        with patch(
            "cli_agent_orchestrator.utils.agent_profiles.resources.files",
            return_value=built_in_dir,
        ):
            result = install_agent("developer")

        assert result.success is True
        assert result.provider == DEFAULT_PROVIDER
        assert (install_paths["kiro_dir"] / "developer.json").exists()


class TestInstallAgentHardening:
    """Tests covering the SSRF / path-injection hardening on install_agent."""

    def test_rejects_http_url(self, install_paths: dict[str, Path]) -> None:
        result = install_agent(
            "http://raw.githubusercontent.com/org/repo/main/agent.md", "kiro_cli"
        )
        assert result.success is False
        assert "https://" in result.message

    def test_rejects_url_with_disallowed_host(self, install_paths: dict[str, Path]) -> None:
        result = install_agent("https://evil.example.com/agent.md", "kiro_cli")
        assert result.success is False
        assert "not in the allowed downloader hosts" in result.message

    def test_rejects_url_with_traversal_filename(self, install_paths: dict[str, Path]) -> None:
        result = install_agent(
            "https://raw.githubusercontent.com/x/..%2Fetc%2Fpasswd.md",
            "kiro_cli",
        )
        assert result.success is False

    def test_rejects_url_redirect_response(self, install_paths: dict[str, Path]) -> None:
        mock_response = MagicMock()
        mock_response.is_redirect = True
        with patch(
            "cli_agent_orchestrator.services.install_service.requests.get",
            return_value=mock_response,
        ):
            result = install_agent(
                "https://raw.githubusercontent.com/org/repo/main/agent.md",
                "kiro_cli",
            )
        assert result.success is False
        assert "Redirects are not allowed" in result.message

    def test_env_var_extends_host_allowlist(
        self, install_paths: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CAO_PROFILE_ALLOWED_HOSTS", "profiles.internal.corp")
        mock_response = MagicMock()
        mock_response.text = _profile_text(name="corp-agent")
        mock_response.is_redirect = False
        mock_response.raise_for_status.return_value = None

        with patch(
            "cli_agent_orchestrator.services.install_service.requests.get",
            return_value=mock_response,
        ):
            result = install_agent("https://profiles.internal.corp/corp-agent.md", "kiro_cli")

        assert result.success is True
        assert result.agent_name == "corp-agent"

    def test_service_rejects_local_file_path(
        self, install_paths: dict[str, Path], tmp_path: Path
    ) -> None:
        """install_agent() rejects every file-path-shaped source.

        File handling lives in the CLI entry point only. Any caller into the
        service layer (HTTP, MCP, direct) that passes a filesystem path must
        be refused — otherwise the HTTP-reachable surface could be coerced
        into reading arbitrary ``.md`` files from the server's disk.
        """
        source_profile = tmp_path / "developer.md"
        source_profile.write_text(_profile_text(name="developer"), encoding="utf-8")

        result = install_agent(str(source_profile), "kiro_cli")

        assert result.success is False
        # Absolute paths contain `/`, which fails _PROFILE_NAME_RE. The URL
        # branch only fires for http(s):// prefixes, so a bare /tmp/... path
        # lands on the name branch and is rejected there.
        assert "Invalid profile name" in result.message

    def test_rejects_profile_name_with_traversal(self, install_paths: dict[str, Path]) -> None:
        result = install_agent("../../etc/passwd", "kiro_cli")
        assert result.success is False
        assert "Invalid profile name" in result.message

    def test_rejects_profile_name_with_slash(self, install_paths: dict[str, Path]) -> None:
        result = install_agent("foo/bar", "kiro_cli")
        assert result.success is False
        assert "Invalid profile name" in result.message

    def test_rejects_traversal_shaped_source(self, install_paths: dict[str, Path]) -> None:
        """Traversal-looking strings hit the service and are refused.

        ``../../etc/passwd.md`` is neither a valid profile name (slashes and
        dots fail ``_PROFILE_NAME_RE``) nor a URL (no scheme), so the service
        layer rejects it at the boundary. File-path handling — if any — must
        happen inside the CLI entry point before the service sees the string.
        """
        for traversal in ("../../etc/passwd.md", "/tmp/foo/../etc/passwd.md"):
            result = install_agent(traversal, "kiro_cli")
            assert result.success is False


def _create_skill(folder: Path, name: str, description: str, body: str = "# Skill\n\nBody") -> None:
    """Create a skill folder with SKILL.md for catalog-baking tests."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "SKILL.md").write_text(
        "---\n" f"name: {name}\n" f"description: {description}\n" "---\n\n" f"{body}\n"
    )


class TestInstallSkillCatalogBaking:
    """Tests for skill catalog injection during install_agent."""

    @pytest.fixture
    def install_workspace(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
        """Patch install and skills paths into a temp workspace."""
        monkeypatch.setattr("cli_agent_orchestrator.utils.env.load_env_vars", lambda: {})
        local_store_dir = tmp_path / "agent-store"
        context_dir = tmp_path / "agent-context"
        kiro_dir = tmp_path / "kiro"
        copilot_dir = tmp_path / "copilot"
        skills_dir = tmp_path / "skills"

        for d in (local_store_dir, context_dir, kiro_dir, copilot_dir, skills_dir):
            d.mkdir()

        monkeypatch.setattr(
            "cli_agent_orchestrator.services.profile_store.LOCAL_AGENT_STORE_DIR",
            local_store_dir,
        )
        monkeypatch.setattr(
            "cli_agent_orchestrator.utils.agent_profiles.LOCAL_AGENT_STORE_DIR",
            local_store_dir,
        )
        monkeypatch.setattr(
            "cli_agent_orchestrator.services.install_service.AGENT_CONTEXT_DIR", context_dir
        )
        monkeypatch.setattr(
            "cli_agent_orchestrator.services.install_service.KIRO_AGENTS_DIR", kiro_dir
        )
        monkeypatch.setattr(
            "cli_agent_orchestrator.services.install_service.COPILOT_AGENTS_DIR", copilot_dir
        )
        monkeypatch.setattr(
            "cli_agent_orchestrator.services.install_service.SKILLS_DIR", skills_dir
        )
        monkeypatch.setattr("cli_agent_orchestrator.utils.skills.SKILLS_DIR", skills_dir)
        monkeypatch.setattr(
            "cli_agent_orchestrator.services.settings_service.get_agent_dirs", lambda: {}
        )
        monkeypatch.setattr(
            "cli_agent_orchestrator.services.settings_service.get_extra_agent_dirs", lambda: []
        )

        return {
            "local_store_dir": local_store_dir,
            "context_dir": context_dir,
            "kiro_dir": kiro_dir,
            "copilot_dir": copilot_dir,
            "skills_dir": skills_dir,
        }

    @staticmethod
    def _write_profile(profile_path: Path, frontmatter_body: str, system_prompt: str) -> None:
        profile_path.write_text(f"---\n{frontmatter_body}---\n{system_prompt}\n", encoding="utf-8")

    def test_install_kiro_uses_skill_resources_not_baked_prompt(
        self, install_workspace: dict
    ) -> None:
        """Kiro installs should use skill:// glob in resources instead of baking catalog."""
        _create_skill(
            install_workspace["skills_dir"] / "python-testing",
            "python-testing",
            "Pytest conventions",
        )
        self._write_profile(
            install_workspace["local_store_dir"] / "test-agent.md",
            "name: test-agent\ndescription: Test agent\nprompt: Build things\n",
            "System prompt",
        )

        result = install_agent("test-agent", "kiro_cli")

        assert result.success is True
        agent_json = json.loads((install_workspace["kiro_dir"] / "test-agent.json").read_text())
        assert agent_json["prompt"] == "Build things"
        assert "Available Skills" not in agent_json["prompt"]
        skill_resources = [r for r in agent_json["resources"] if r.startswith("skill://")]
        # Two globs. `*/SKILL.md` is what guarantees a projected agent-plugin
        # skill (a symlink into the plugin store) is found whatever `**` means to
        # Kiro's glob; `**/SKILL.md` keeps Kiro's native nested-directory support.
        assert len(skill_resources) == 2
        assert [r.rsplit("/skills", 1)[-1] for r in skill_resources] == [
            "/**/SKILL.md",
            "/*/SKILL.md",
        ]

    def test_install_kiro_keeps_prompt_clean_with_skill_resources(
        self, install_workspace: dict
    ) -> None:
        """Kiro installs keep the profile prompt clean and expose skills via resources."""
        _create_skill(
            install_workspace["skills_dir"] / "python-testing",
            "python-testing",
            "Pytest conventions",
        )
        self._write_profile(
            install_workspace["local_store_dir"] / "test-agent.md",
            "name: test-agent\ndescription: Test agent\nprompt: Build things\n",
            "System prompt",
        )

        result = install_agent("test-agent", "kiro_cli")

        assert result.success is True
        agent_json = json.loads((install_workspace["kiro_dir"] / "test-agent.json").read_text())
        assert agent_json["prompt"] == "Build things"
        assert "Available Skills" not in agent_json["prompt"]
        skill_resources = [r for r in agent_json["resources"] if r.startswith("skill://")]
        assert len(skill_resources) == 2

    def test_install_kiro_omits_prompt_field_when_profile_prompt_is_empty(
        self, install_workspace: dict
    ) -> None:
        """Empty profile prompt should omit prompt field; skill:// glob still in resources."""
        self._write_profile(
            install_workspace["local_store_dir"] / "test-agent.md",
            "name: test-agent\ndescription: Test agent\n",
            "System prompt",
        )

        result = install_agent("test-agent", "kiro_cli")

        assert result.success is True
        agent_path = install_workspace["kiro_dir"] / "test-agent.json"
        agent_json = json.loads(agent_path.read_text())
        assert "prompt" not in agent_json
        skill_resources = [r for r in agent_json["resources"] if r.startswith("skill://")]
        assert len(skill_resources) == 2

    def test_install_non_ascii_prompt_round_trips_through_refresh_without_byte_drift(
        self, install_workspace: dict
    ) -> None:
        """Non-ASCII prompt content should survive install and refresh with byte-identical output."""
        _create_skill(
            install_workspace["skills_dir"] / "unicode-skill",
            "unicode-skill",
            "Unicode skill",
        )
        self._write_profile(
            install_workspace["local_store_dir"] / "unicode-agent.md",
            "name: unicode-agent\ndescription: Test agent\nprompt: こんにちは 🚀\n",
            "こんにちは 🚀",
        )

        result = install_agent("unicode-agent", "copilot_cli")

        assert result.success is True
        agent_path = install_workspace["copilot_dir"] / "unicode-agent.agent.md"
        before_refresh = agent_path.read_bytes()

        refreshed = refresh_agent_md_prompt(
            agent_path,
            AgentProfile(name="unicode-agent", description="Test agent", prompt="こんにちは 🚀"),
        )

        assert refreshed is True
        assert agent_path.read_bytes() == before_refresh


class TestInstallAgentEnvBehaviour:
    """Tests for env var injection, context file secret isolation, and unresolved var detection.

    These cover the behaviours originally tested in upstream's TestInstallCommandEnvFlags,
    ported to the service layer now that install logic lives in install_service.install_agent.
    """

    @staticmethod
    def _write_profile(profile_path: Path, body: str = "Token: ${API_TOKEN}") -> None:
        """Write a local profile with ${API_TOKEN}, ${BASE_URL}, ${URL} placeholders."""
        profile_path.write_text(
            "---\n"
            "name: test-agent\n"
            "description: Test agent\n"
            "mcpServers:\n"
            "  service:\n"
            "    command: service-mcp\n"
            "    env:\n"
            "      API_TOKEN: ${API_TOKEN}\n"
            "      BASE_URL: ${BASE_URL}\n"
            "      URL: ${URL}\n"
            "---\n"
            f"{body}\n",
            encoding="utf-8",
        )

    def test_install_with_env_resolves_provider_config_and_preserves_context_placeholders(
        self, install_paths: dict[str, Path]
    ) -> None:
        """Env vars should resolve in provider config JSON but NOT in the context file."""
        self._write_profile(install_paths["local_store_dir"] / "test-agent.md")

        result = install_agent("test-agent", "kiro_cli", {"API_TOKEN": "secret-token"})

        assert result.success is True
        assert result.unresolved_vars is not None
        assert "BASE_URL" in result.unresolved_vars
        assert "URL" in result.unresolved_vars

        context_text = (install_paths["context_dir"] / "test-agent.md").read_text(encoding="utf-8")
        assert "${API_TOKEN}" in context_text
        assert "secret-token" not in context_text

        kiro_config = json.loads((install_paths["kiro_dir"] / "test-agent.json").read_text())
        assert kiro_config["mcpServers"]["service"]["env"]["API_TOKEN"] == "secret-token"
        assert kiro_config["mcpServers"]["service"]["env"]["BASE_URL"] == "${BASE_URL}"

    def test_install_with_multiple_env_vars_all_written(
        self, install_paths: dict[str, Path]
    ) -> None:
        """Multiple env vars should all be persisted and resolved in the provider config."""
        self._write_profile(install_paths["local_store_dir"] / "test-agent.md")

        result = install_agent(
            "test-agent",
            "kiro_cli",
            {"API_TOKEN": "secret-token", "BASE_URL": "http://localhost:27124"},
        )

        assert result.success is True
        assert result.unresolved_vars == ["URL"]

        kiro_config = json.loads((install_paths["kiro_dir"] / "test-agent.json").read_text())
        assert kiro_config["mcpServers"]["service"]["env"]["API_TOKEN"] == "secret-token"
        assert kiro_config["mcpServers"]["service"]["env"]["BASE_URL"] == "http://localhost:27124"

    def test_install_with_env_value_containing_equals_preserves_full_value(
        self, install_paths: dict[str, Path]
    ) -> None:
        """The first '=' splits the assignment; subsequent '=' chars remain in the value."""
        self._write_profile(install_paths["local_store_dir"] / "test-agent.md", body="URL: ${URL}")

        result = install_agent("test-agent", "kiro_cli", {"URL": "http://host?a=b"})

        assert result.success is True
        kiro_config = json.loads((install_paths["kiro_dir"] / "test-agent.json").read_text())
        assert kiro_config["mcpServers"]["service"]["env"]["URL"] == "http://host?a=b"

    def test_install_without_env_does_not_create_env_file(
        self, install_paths: dict[str, Path]
    ) -> None:
        """Omitting env vars should leave the .env file untouched / not create it."""
        profile_path = install_paths["local_store_dir"] / "test-agent.md"
        profile_path.write_text(
            "---\nname: test-agent\ndescription: Test agent\n---\nPlain system prompt\n",
            encoding="utf-8",
        )

        result = install_agent("test-agent", "kiro_cli")

        assert result.success is True
        assert not install_paths["env_file"].exists()

    def test_install_warns_about_unresolved_env_vars(self, install_paths: dict[str, Path]) -> None:
        """Placeholders not supplied via env_vars should appear in result.unresolved_vars."""
        self._write_profile(install_paths["local_store_dir"] / "test-agent.md")

        result = install_agent("test-agent", "kiro_cli", {"API_TOKEN": "secret"})

        assert result.success is True
        assert result.unresolved_vars is not None
        assert "BASE_URL" in result.unresolved_vars
        assert "URL" in result.unresolved_vars
        assert "API_TOKEN" not in result.unresolved_vars

    def test_install_no_warning_when_all_env_vars_resolved(
        self, install_paths: dict[str, Path]
    ) -> None:
        """result.unresolved_vars should be None when all placeholders are resolved."""
        profile_path = install_paths["local_store_dir"] / "test-agent.md"
        profile_path.write_text(
            "---\nname: test-agent\ndescription: Test agent\n"
            "mcpServers:\n  svc:\n    command: svc\n    env:\n      KEY: ${KEY}\n---\nPrompt\n",
            encoding="utf-8",
        )

        result = install_agent("test-agent", "kiro_cli", {"KEY": "value"})

        assert result.success is True
        assert result.unresolved_vars is None

    def test_install_no_warning_when_profile_has_no_placeholders(
        self, install_paths: dict[str, Path]
    ) -> None:
        """Profiles without any ${VAR} syntax should return unresolved_vars=None."""
        profile_path = install_paths["local_store_dir"] / "test-agent.md"
        profile_path.write_text(
            "---\nname: test-agent\ndescription: Test agent\n---\nPlain prompt\n",
            encoding="utf-8",
        )

        result = install_agent("test-agent", "kiro_cli")

        assert result.success is True
        assert result.unresolved_vars is None

    def test_install_keeps_shell_variables_in_the_prompt(
        self, install_paths: dict[str, Path]
    ) -> None:
        """A script in the prompt must not change because a managed variable has its name."""
        install_paths["env_file"].write_text("REGION=eu-west-1\nTOKEN=secret\n", encoding="utf-8")
        script = 'aws logs tail --region "$REGION" & echo $$ > pid\nNever print $TOKEN.'
        (install_paths["local_store_dir"] / "ops.md").write_text(
            f"---\nname: ops\ndescription: Runs in ${{REGION}}\n---\n{script}\n", encoding="utf-8"
        )

        result = install_agent("ops", "copilot_cli")

        assert result.success is True
        assert result.unresolved_vars is None
        installed = (install_paths["copilot_dir"] / "ops.agent.md").read_text(encoding="utf-8")
        assert "Runs in eu-west-1" in installed
        assert script in installed

    def test_install_end_to_end_keeps_placeholders_in_context_file(
        self, install_paths: dict[str, Path]
    ) -> None:
        """Context file must preserve ${VAR} placeholders; resolved secrets must not appear."""
        install_paths["env_file"].write_text(
            "API_TOKEN=integration-secret\nSERVICE_URL=http://127.0.0.1:27124\n",
            encoding="utf-8",
        )
        local_profile = install_paths["local_store_dir"] / "service-agent.md"
        local_profile.write_text(
            "---\n"
            "name: service-agent\n"
            "description: Integration test profile\n"
            "mcpServers:\n"
            "  service:\n"
            "    command: service-mcp\n"
            "    env:\n"
            "      API_TOKEN: ${API_TOKEN}\n"
            "      SERVICE_URL: ${SERVICE_URL}\n"
            "---\n"
            "Use the service endpoint at ${SERVICE_URL}.\n",
            encoding="utf-8",
        )

        result = install_agent("service-agent", "claude_code")

        assert result.success is True
        installed_text = (install_paths["context_dir"] / "service-agent.md").read_text(
            encoding="utf-8"
        )
        assert "${API_TOKEN}" in installed_text
        assert "${SERVICE_URL}" in installed_text
        assert "integration-secret" not in installed_text


class TestInjectKiroMcpTimeout:
    """Tests for _inject_kiro_mcp_timeout — raising kiro's per-server tool-call
    timeout for cao-mcp-server so long handoff RPCs are not cancelled client-side.
    """

    def test_injects_timeout_on_cao_mcp_server(self):
        from cli_agent_orchestrator.services.install_service import (
            _KIRO_MCP_TOOL_TIMEOUT_MS,
            _inject_kiro_mcp_timeout,
        )

        servers = {
            "cao-mcp-server": {
                "type": "stdio",
                "command": "uvx",
                "args": [
                    "--from",
                    "git+https://github.com/awslabs/cli-agent-orchestrator.git@main",
                    "cao-mcp-server",
                ],
            }
        }
        out = _inject_kiro_mcp_timeout(servers)
        assert out["cao-mcp-server"]["timeout"] == _KIRO_MCP_TOOL_TIMEOUT_MS
        # Original dict must not be mutated
        assert "timeout" not in servers["cao-mcp-server"]

    def test_detects_cao_by_args_even_with_different_key(self):
        from cli_agent_orchestrator.services.install_service import (
            _KIRO_MCP_TOOL_TIMEOUT_MS,
            _inject_kiro_mcp_timeout,
        )

        servers = {"orchestrator": {"command": "uvx", "args": ["--from", "x", "cao-mcp-server"]}}
        out = _inject_kiro_mcp_timeout(servers)
        assert out["orchestrator"]["timeout"] == _KIRO_MCP_TOOL_TIMEOUT_MS

    def test_detects_cao_by_command_even_with_different_key(self):
        from cli_agent_orchestrator.services.install_service import (
            _KIRO_MCP_TOOL_TIMEOUT_MS,
            _inject_kiro_mcp_timeout,
        )

        # Bare console script (bundled profile form) and a resolved absolute
        # path (what resolve_mcp_server_config writes) both carry the marker
        # in the command, not the args.
        for command in ("cao-mcp-server", "/home/u/.local/bin/cao-mcp-server"):
            servers = {"orchestrator": {"command": command, "args": []}}
            out = _inject_kiro_mcp_timeout(servers)
            assert out["orchestrator"]["timeout"] == _KIRO_MCP_TOOL_TIMEOUT_MS

    def test_detects_cao_module_entrypoint_fallback(self):
        from cli_agent_orchestrator.services.install_service import (
            _KIRO_MCP_TOOL_TIMEOUT_MS,
            _inject_kiro_mcp_timeout,
        )

        # The resolver's last-resort form: <python> -m <module>.
        servers = {
            "orchestrator": {
                "command": "/venv/bin/python3",
                "args": ["-m", "cli_agent_orchestrator.mcp_server.server"],
            }
        }
        out = _inject_kiro_mcp_timeout(servers)
        assert out["orchestrator"]["timeout"] == _KIRO_MCP_TOOL_TIMEOUT_MS

    def test_leaves_non_cao_servers_untouched(self):
        from cli_agent_orchestrator.services.install_service import _inject_kiro_mcp_timeout

        servers = {"tavily": {"command": "npx", "args": ["-y", "tavily-mcp@latest"]}}
        out = _inject_kiro_mcp_timeout(servers)
        assert "timeout" not in out["tavily"]

    def test_respects_operator_set_timeout(self):
        from cli_agent_orchestrator.services.install_service import _inject_kiro_mcp_timeout

        servers = {
            "cao-mcp-server": {"command": "uvx", "args": ["cao-mcp-server"], "timeout": 5000}
        }
        out = _inject_kiro_mcp_timeout(servers)
        # Explicit operator value is never overwritten
        assert out["cao-mcp-server"]["timeout"] == 5000

    def test_none_and_empty_are_passthrough(self):
        from cli_agent_orchestrator.services.install_service import _inject_kiro_mcp_timeout

        assert _inject_kiro_mcp_timeout(None) is None
        assert _inject_kiro_mcp_timeout({}) == {}


def test_install_omp_writes_context_only(install_paths: dict[str, Path]) -> None:
    profile = install_paths["local_store_dir"] / "omp-agent.md"
    profile.write_text(_profile_text(name="omp-agent"), encoding="utf-8")

    result = install_agent("omp-agent", "omp")

    assert result.success is True
    assert result.provider == "omp"
    assert result.agent_file is None
    assert (install_paths["context_dir"] / "omp-agent.md").exists()


def _kiro_profile_text(
    *, name: str, role: str | None, allowed_tools: str | None, tools: str | None
) -> str:
    """A minimal profile whose tool policy is the thing under test."""
    role_line = f"role: {role}\n" if role else ""
    allowed_line = f"allowedTools: {allowed_tools}\n" if allowed_tools else ""
    tools_line = f"tools: {tools}\n" if tools else ""
    return (
        "---\n"
        f"name: {name}\n"
        "description: Test agent\n"
        f"{role_line}{allowed_line}{tools_line}"
        "mcpServers:\n"
        "  cao-mcp-server:\n"
        "    command: cao-mcp-server\n"
        "prompt: |\n  Probe\n"
        "---\n"
        "Probe body.\n"
    )


class TestKiroToolsWrittenAtInstall:
    """``cao install --provider kiro_cli`` writes the resolved policy into ``tools``.

    On Kiro ``tools`` is availability and ``allowedTools`` only suppresses
    prompts (CAO launches --trust-all-tools), so ``tools`` is the only field
    that restricts anything. See ``kiro_agent_tools`` for the translation.
    """

    def _install(self, install_paths, tmp_path, text, name):
        built_in_dir = tmp_path / "builtin-agent-store"
        built_in_dir.mkdir(exist_ok=True)
        (built_in_dir / f"{name}.md").write_text(text, encoding="utf-8")
        with patch(
            "cli_agent_orchestrator.utils.agent_profiles.resources.files",
            return_value=built_in_dir,
        ):
            result = install_agent(name, "kiro_cli", {})
        assert result.success is True, result
        return json.loads((install_paths["kiro_dir"] / f"{name}.json").read_text())

    def test_restricted_role_writes_a_tools_list_without_a_shell(self, install_paths, tmp_path):
        cfg = self._install(
            install_paths,
            tmp_path,
            _kiro_profile_text(name="sup", role="supervisor", allowed_tools=None, tools=None),
            "sup",
        )
        assert cfg["tools"] != ["*"]
        assert cfg["tools"] == kiro_agent_tools(cfg["allowedTools"])
        assert not ({"shell", "execute_bash", "subagent", "use_aws"} & set(cfg["tools"])), cfg
        assert "@cao-mcp-server" in cfg["tools"]
        assert {"read", "fs_read", "glob", "grep"} <= set(cfg["tools"])

    def test_unrestricted_policy_writes_wildcard(self, install_paths, tmp_path):
        cfg = self._install(
            install_paths,
            tmp_path,
            _kiro_profile_text(name="dev", role=None, allowed_tools='["*"]', tools=None),
            "dev",
        )
        assert cfg["tools"] == ["*"]

    def test_developer_role_grants_the_shell(self, install_paths, tmp_path):
        cfg = self._install(
            install_paths,
            tmp_path,
            _kiro_profile_text(name="dev2", role="developer", allowed_tools=None, tools=None),
            "dev2",
        )
        assert {"shell", "write", "read", "web_fetch"} <= set(cfg["tools"]), cfg

    def test_explicit_profile_tools_win(self, install_paths, tmp_path):
        cfg = self._install(
            install_paths,
            tmp_path,
            _kiro_profile_text(
                name="own", role="supervisor", allowed_tools=None, tools='["read", "shell"]'
            ),
            "own",
        )
        assert cfg["tools"] == ["read", "shell"]

    def test_a_pinned_allowlist_keeps_the_cao_callback_tools(self, install_paths, tmp_path):
        """The tool gate allows ``workflow_return`` and the other callback tools to every
        bound terminal. Kiro hides any tool ``tools`` leaves out, so the install adds them."""
        cfg = self._install(
            install_paths,
            tmp_path,
            _kiro_profile_text(
                name="aws", role=None, allowed_tools='["execute_bash", "fs_read"]', tools=None
            ),
            "aws",
        )
        refs = [
            "@cao-mcp-server/answer_user_prompt",
            "@cao-mcp-server/complete_assignment",
            "@cao-mcp-server/send_message",
            "@cao-mcp-server/workflow_return",
        ]
        assert cfg["allowedTools"] == ["execute_bash", "fs_read", *refs]
        assert [t for t in cfg["tools"] if t.startswith("@cao-mcp-server")] == refs
        assert cfg["tools"] == kiro_agent_tools(cfg["allowedTools"])

    def test_builtin_in_the_policy_does_not_reach_tools_verbatim(self, install_paths, tmp_path):
        """A bare ``@builtin`` in Kiro's ``tools`` means every built-in, shell included."""
        cfg = self._install(
            install_paths,
            tmp_path,
            _kiro_profile_text(name="rev", role="reviewer", allowed_tools=None, tools=None),
            "rev",
        )
        assert "@builtin" in cfg["allowedTools"]
        assert "@builtin" not in cfg["tools"]
        assert not ({"shell", "execute_bash", "write", "code"} & set(cfg["tools"])), cfg


class TestKiroInstallPredatesNativeEnforcement:
    def test_wildcard_tools_with_a_restricted_policy_is_stale(self, install_paths):
        (install_paths["kiro_dir"] / "sup.json").write_text(
            json.dumps({"name": "sup", "tools": ["*"], "allowedTools": ["fs_read"]})
        )
        assert installed_kiro_tools("sup") == ["*"]
        assert kiro_install_predates_native_enforcement("sup", ["fs_read"]) is True

    def test_a_written_policy_is_not_stale(self, install_paths):
        (install_paths["kiro_dir"] / "sup.json").write_text(
            json.dumps({"name": "sup", "tools": ["read"], "allowedTools": ["fs_read"]})
        )
        assert kiro_install_predates_native_enforcement("sup", ["fs_read"]) is False

    def test_unrestricted_request_is_never_stale(self, install_paths):
        (install_paths["kiro_dir"] / "dev.json").write_text(json.dumps({"tools": ["*"]}))
        assert kiro_install_predates_native_enforcement("dev", ["*"]) is False
        assert kiro_install_predates_native_enforcement("dev", None) is False

    def test_missing_or_unreadable_agent_file_is_not_reported(self, install_paths):
        assert installed_kiro_tools("nope") is None
        assert kiro_install_predates_native_enforcement("nope", ["fs_read"]) is False
        (install_paths["kiro_dir"] / "bad.json").write_text("{not json")
        assert installed_kiro_tools("bad") is None
        (install_paths["kiro_dir"] / "odd.json").write_text(json.dumps({"tools": "*"}))
        assert installed_kiro_tools("odd") is None

    @pytest.mark.parametrize(
        "profile_name,filename",
        [
            ("a/b", "a__b.json"),
            (r"a\b", "a__b.json"),
            ("../../outside", "..__..__outside.json"),
            (r"..\..\outside", "..__..__outside.json"),
            (r"C:\outside", "C:__outside.json"),
            ("caf\u00e9 reviewer", "caf\u00e9 reviewer.json"),
        ],
    )
    def test_profile_name_is_flattened_like_the_installer_does(
        self, install_paths, profile_name, filename
    ):
        (install_paths["kiro_dir"] / filename).write_text(json.dumps({"tools": ["read"]}))
        assert installed_kiro_tools(profile_name) == ["read"]

    @pytest.mark.parametrize("outside_dir", ["outside", "kiro-neighbor"])
    def test_outside_symlink_is_refused_before_reading(self, install_paths, tmp_path, outside_dir):
        outside = tmp_path / outside_dir / "agent.json"
        outside.parent.mkdir()
        outside.write_text(json.dumps({"tools": ["*"]}))
        (install_paths["kiro_dir"] / "linked.json").symlink_to(outside)

        with patch.object(Path, "read_text") as read:
            with pytest.raises(ValueError, match="beneath the agent directory"):
                installed_kiro_tools("linked")
        read.assert_not_called()

    def test_link_to_agent_directory_itself_is_refused(self, install_paths):
        directory = install_paths["kiro_dir"]
        (directory / "linked.json").symlink_to(directory, target_is_directory=True)

        with pytest.raises(ValueError, match="beneath the agent directory"):
            installed_kiro_tools("linked")

    def test_symlink_within_agent_directory_remains_readable(self, install_paths):
        target = install_paths["kiro_dir"] / "real.json"
        target.write_text(json.dumps({"tools": ["read"]}))
        (install_paths["kiro_dir"] / "linked.json").symlink_to(target)

        assert installed_kiro_tools("linked") == ["read"]

    def test_configured_agent_directory_can_be_a_symlink(
        self, install_paths, tmp_path, monkeypatch
    ):
        (install_paths["kiro_dir"] / "sup.json").write_text(json.dumps({"tools": ["read"]}))
        alias = tmp_path / "agent-directory"
        alias.symlink_to(install_paths["kiro_dir"], target_is_directory=True)
        monkeypatch.setattr(
            "cli_agent_orchestrator.services.install_service.KIRO_AGENTS_DIR", alias
        )

        assert installed_kiro_tools("sup") == ["read"]
