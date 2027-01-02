"""Tests for the `cao config` CLI command group (issue #357)."""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from cli_agent_orchestrator.cli.commands.config import _coerce, config
from cli_agent_orchestrator.services import config_service as cs
from cli_agent_orchestrator.services.config_service import ConfigService
from cli_agent_orchestrator.services.memory_injection_v2 import PROVIDER_BUDGETS
from cli_agent_orchestrator.utils.atomic_file import LockTimeoutError


@pytest.fixture(autouse=True)
def _isolated_settings(tmp_path, monkeypatch):
    """Redirect the unified/legacy files to temp paths and clear known env vars.

    Prevents a real dev/CI machine's ``~/.aws/cli-agent-orchestrator/*.json``
    from leaking into these tests.
    """
    fake_settings = tmp_path / "settings.json"
    fake_legacy = tmp_path / "config.json"
    monkeypatch.setattr(
        "cli_agent_orchestrator.services.settings_service.SETTINGS_FILE", fake_settings
    )
    monkeypatch.setattr("cli_agent_orchestrator.services.settings_service.CAO_HOME_DIR", tmp_path)
    monkeypatch.setattr(cs, "LEGACY_CONFIG_FILE", fake_legacy)
    for env_name in cs.ENV_REGISTRY:
        monkeypatch.delenv(env_name, raising=False)
    return {"settings": fake_settings, "legacy": fake_legacy}


@pytest.fixture
def runner():
    return CliRunner()


def test_entities_enabled_cli_round_trip_and_invalid_value(runner, _isolated_settings):
    result = runner.invoke(config, ["set", "memory.entities.enabled", "true"])
    assert result.exit_code == 0
    assert json.loads(_isolated_settings["settings"].read_text())["memory"]["entities"]["enabled"]
    assert runner.invoke(config, ["get", "memory.entities.enabled"]).exit_code == 0
    assert runner.invoke(config, ["set", "memory.entities.enabled", "not-a-bool"]).exit_code != 0


class TestCoerce:
    """_coerce() converts a raw CLI string into bool/int/float/JSON/str."""

    def test_coerces_true_to_bool(self):
        assert _coerce("true") is True

    def test_coerces_false_to_bool(self):
        assert _coerce("false") is False

    def test_coerces_true_case_insensitive(self):
        assert _coerce("TRUE") is True

    def test_coerces_int(self):
        assert _coerce("30") == 30
        assert isinstance(_coerce("30"), int)

    def test_int_checked_before_float(self):
        """A bare integer string must not become a float (30 != 30.0 in JSON output)."""
        result = _coerce("30")
        assert result == 30
        assert not isinstance(result, float)

    def test_coerces_float(self):
        result = _coerce("0.85")
        assert result == 0.85
        assert isinstance(result, float)

    def test_coerces_json_list(self):
        assert _coerce('["a", "b"]') == ["a", "b"]

    def test_coerces_json_dict(self):
        assert _coerce('{"k": "v"}') == {"k": "v"}

    def test_invalid_json_list_falls_back_to_string(self):
        """A value that merely starts with '[' but isn't valid JSON stays a string."""
        assert _coerce("[not valid") == "[not valid"

    def test_plain_string_passes_through(self):
        assert _coerce("tmux") == "tmux"

    def test_empty_string_passes_through(self):
        assert _coerce("") == ""


class TestConfigGet:
    def test_get_returns_builtin_default(self, runner, _isolated_settings):
        result = runner.invoke(config, ["get", "terminal.backend"])
        assert result.exit_code == 0
        assert json.loads(result.output) == "tmux"

    def test_get_reflects_env_override(self, runner, _isolated_settings, monkeypatch):
        monkeypatch.setenv("CAO_TERMINAL_BACKEND", "herdr")
        result = runner.invoke(config, ["get", "terminal.backend"])
        assert result.exit_code == 0
        assert json.loads(result.output) == "herdr"

    def test_get_unknown_key_returns_null(self, runner, _isolated_settings):
        result = runner.invoke(config, ["get", "not.a.real.key"])
        assert result.exit_code == 0
        assert json.loads(result.output) is None


class TestConfigSet:
    def test_set_persists_string_value(self, runner, _isolated_settings):
        result = runner.invoke(config, ["set", "terminal.backend", "herdr"])
        assert result.exit_code == 0
        on_disk = json.loads(_isolated_settings["settings"].read_text())
        assert on_disk["terminal"]["backend"] == "herdr"

    def test_set_herdr_auto_start_false_round_trips(self, runner, _isolated_settings):
        result = runner.invoke(config, ["set", "terminal.herdr_auto_start", "false"])
        assert result.exit_code == 0
        assert (
            json.loads(_isolated_settings["settings"].read_text())["terminal"]["herdr_auto_start"]
            is False
        )

        get_result = runner.invoke(config, ["get", "terminal.herdr_auto_start"])
        assert get_result.exit_code == 0
        assert json.loads(get_result.output) is False

    def test_set_persists_coerced_int(self, runner, _isolated_settings):
        result = runner.invoke(config, ["set", "server.mcp_request_timeout", "99"])
        assert result.exit_code == 0
        on_disk = json.loads(_isolated_settings["settings"].read_text())
        assert on_disk["server"]["mcp_request_timeout"] == 99

    def test_set_invalid_memory_value_errors(self, runner, _isolated_settings):
        """set_memory_setting validates flush_threshold to (0.0, 1.0]; an
        out-of-range value must surface as a CLI error, not succeed silently."""
        result = runner.invoke(config, ["set", "memory.flush_threshold", "5.0"])
        assert result.exit_code != 0
        # Clean ClickException, not a leaked ValueError traceback (issue #357).
        assert result.exception is None or isinstance(result.exception, SystemExit)
        assert "flush_threshold must be between 0.0 and 1.0" in result.output

    def test_set_unknown_memory_key_errors(self, runner, _isolated_settings):
        result = runner.invoke(config, ["set", "memory.not_a_real_key", "1"])
        assert result.exit_code != 0
        # Clean ClickException, not a leaked ValueError traceback (issue #357).
        assert result.exception is None or isinstance(result.exception, SystemExit)
        assert "Unknown memory setting" in result.output

    @pytest.mark.parametrize(
        "failure",
        [
            LockTimeoutError(Path("settings.lock"), 0.01),
            OSError("settings.json is read-only"),
        ],
    )
    def test_set_write_failure_is_a_clean_cli_error(
        self, runner, _isolated_settings, monkeypatch, failure
    ):
        monkeypatch.setattr(ConfigService, "set", lambda key, value: (_ for _ in ()).throw(failure))

        result = runner.invoke(config, ["set", "workflow.require_approval", "false"])

        assert result.exit_code != 0
        assert result.exception is None or isinstance(result.exception, SystemExit)
        assert "could not save configuration" in result.output
        assert str(failure) in result.output

    def test_set_memory_lint_enabled_false_persists_locally(self, runner, _isolated_settings):
        result = runner.invoke(config, ["set", "memory.lint_enabled", "false"])
        assert result.exit_code == 0
        assert json.loads(result.output)["lint_enabled"] is False

        on_disk = json.loads(_isolated_settings["settings"].read_text())
        assert on_disk["memory"]["lint_enabled"] is False

        get_result = runner.invoke(config, ["get", "memory.lint_enabled"])
        assert get_result.exit_code == 0
        assert json.loads(get_result.output) is False

    @pytest.mark.parametrize(
        ("name", "value"),
        [("clear_on_empty", False), ("v1_fixes", False), ("write_project_files", True)],
    )
    def test_set_memory_injection_bool_round_trips(self, runner, _isolated_settings, name, value):
        path = f"memory.injection.{name}"
        result = runner.invoke(config, ["set", path, str(value).lower()])
        assert result.exit_code == 0

        on_disk = json.loads(_isolated_settings["settings"].read_text())
        assert on_disk["memory"]["injection"][name] is value

        get_result = runner.invoke(config, ["get", path])
        assert get_result.exit_code == 0
        assert json.loads(get_result.output) is value
        assert getattr(ConfigService.get_config().memory.injection, name) is value

    @pytest.mark.parametrize("name", ["clear_on_empty", "v1_fixes", "write_project_files"])
    def test_set_memory_injection_rejects_non_bool(self, runner, _isolated_settings, name):
        result = runner.invoke(config, ["set", f"memory.injection.{name}", "0"])

        assert result.exit_code != 0
        assert "must be a bool" in result.output

    @pytest.mark.parametrize(
        ("name", "raw", "expected"),
        [
            ("mode", "v2", "v2"),
            ("budget_chars", '{"codex": 151}', {**PROVIDER_BUDGETS, "codex": 151}),
            ("pinned_rules", '["Confirm first"]', ["Confirm first"]),
            ("lessons", "true", True),
        ],
    )
    def test_set_memory_injection_v2_round_trips(
        self, runner, _isolated_settings, name, raw, expected
    ):
        path = f"memory.injection.{name}"
        assert runner.invoke(config, ["set", path, raw]).exit_code == 0
        result = runner.invoke(config, ["get", path])
        assert result.exit_code == 0
        assert json.loads(result.output) == expected
        assert getattr(ConfigService.get_config().memory.injection, name) == expected
        listed = runner.invoke(config, ["list"])
        assert listed.exit_code == 0
        assert f"{path} = " in listed.output

    @pytest.mark.parametrize(
        ("name", "raw"),
        [
            ("mode", "unknown"),
            ("budget_chars", '{"codex": 150}'),
            ("pinned_rules", '["' + "x" * 301 + '"]'),
            ("lessons", "1"),
        ],
    )
    def test_set_memory_injection_v2_rejects_invalid(self, runner, _isolated_settings, name, raw):
        assert runner.invoke(config, ["set", f"memory.injection.{name}", raw]).exit_code != 0

    @pytest.mark.parametrize(
        ("name", "file_value", "env_value"),
        [
            ("mode", "v2", "v1"),
            ("budget_chars", {"codex": 151}, '{"codex": 999}'),
            ("pinned_rules", ["Keep this"], '["Ignore this"]'),
            ("lessons", True, "false"),
        ],
    )
    def test_injection_env_does_not_override_runtime_file_value(
        self, runner, monkeypatch, name, file_value, env_value
    ):
        path = f"memory.injection.{name}"
        ConfigService.set(path, file_value)
        monkeypatch.setenv(f"CAO_MEMORY_INJECTION_{name.upper()}", env_value)
        expected = {**PROVIDER_BUDGETS, **file_value} if name == "budget_chars" else file_value
        result = runner.invoke(config, ["get", path])
        assert result.exit_code == 0
        assert json.loads(result.output) == expected
        assert ConfigService.get_config().memory.injection.model_dump()[name] == expected

    @pytest.mark.parametrize("name", ["mode", "budget_chars", "pinned_rules", "lessons"])
    def test_invalid_injection_env_does_not_crash_config(self, runner, monkeypatch, name):
        path = f"memory.injection.{name}"
        file_value = {
            "mode": "v2",
            "budget_chars": {"codex": 151},
            "pinned_rules": ["Keep this"],
            "lessons": True,
        }[name]
        ConfigService.set(path, file_value)
        monkeypatch.setenv(f"CAO_MEMORY_INJECTION_{name.upper()}", "not-json-or-valid")
        result = runner.invoke(config, ["get", path])
        assert result.exit_code == 0
        assert json.loads(result.output) == ConfigService.get(path)
        assert ConfigService.get_config().memory.injection is not None

    def test_set_memory_ranking_default_sort_round_trips(self, runner, _isolated_settings):
        result = runner.invoke(config, ["set", "memory.ranking.default_sort", "bm25"])
        assert result.exit_code == 0

        on_disk = json.loads(_isolated_settings["settings"].read_text())
        assert on_disk["memory"]["ranking"]["default_sort"] == "bm25"

        get_result = runner.invoke(config, ["get", "memory.ranking.default_sort"])
        assert get_result.exit_code == 0
        assert json.loads(get_result.output) == "bm25"
        assert ConfigService.get_config().memory.ranking.default_sort == "bm25"

    def test_set_invalid_memory_ranking_default_sort_errors(self, runner, _isolated_settings):
        result = runner.invoke(config, ["set", "memory.ranking.default_sort", "score"])

        assert result.exit_code != 0
        assert result.exception is None or isinstance(result.exception, SystemExit)
        assert "ranking.default_sort must be one of" in result.output
        assert not _isolated_settings["settings"].exists()

    def test_set_memory_recall_default_detail_round_trips(self, runner, _isolated_settings):
        settings = _isolated_settings["settings"]
        settings.write_text('{"memory": {"recall": {"v2_fields": true}}}')

        result = runner.invoke(config, ["set", "memory.recall.default_detail", "card"])
        assert result.exit_code == 0, result.output
        assert json.loads(settings.read_text())["memory"]["recall"] == {
            "v2_fields": True,
            "default_detail": "card",
        }
        get_result = runner.invoke(config, ["get", "memory.recall.default_detail"])
        assert json.loads(get_result.output) == "card"

        before = settings.read_bytes()
        refused = runner.invoke(config, ["set", "memory.recall.default_detail", "snippet"])
        assert refused.exit_code == 1
        assert "recall.default_detail must be full or card, got 'snippet'" in refused.output
        assert settings.read_bytes() == before

    def test_set_network_key_succeeds_persists_and_warns(self, runner, _isolated_settings):
        """network.* is schema-only (no runtime effect yet) — set() still
        succeeds and persists, but must warn the operator on stderr."""
        result = runner.invoke(config, ["set", "network.allowed_hosts", '["cao.internal"]'])
        assert result.exit_code == 0
        on_disk = json.loads(_isolated_settings["settings"].read_text())
        assert on_disk["network"]["allowed_hosts"] == ["cao.internal"]
        assert "no runtime effect yet" in result.stderr
        assert "network.allowed_hosts" in result.stderr

    def test_set_auth_key_warns_but_terminal_key_does_not(self, runner, _isolated_settings):
        auth_result = runner.invoke(
            config, ["set", "auth.jwks_uri", "https://idp.example/jwks.json"]
        )
        assert "no runtime effect yet" in auth_result.stderr

        terminal_result = runner.invoke(config, ["set", "terminal.backend", "herdr"])
        assert terminal_result.stderr == ""

    @pytest.mark.parametrize("raw", ["/tmp/team", "5", "[1]"])
    @pytest.mark.parametrize(
        "key", ["agents.extra_dirs", "agents.disabled_dirs", "skills.extra_dirs"]
    )
    def test_set_directory_list_refuses_anything_but_a_list_of_paths(
        self, runner, _isolated_settings, key, raw
    ):
        for seeded in ("agents.extra_dirs", "agents.disabled_dirs"):
            assert runner.invoke(config, ["set", seeded, '["/tmp/kept"]']).exit_code == 0
        before = _isolated_settings["settings"].read_text()

        result = runner.invoke(config, ["set", key, raw])

        assert result.exit_code == 1
        assert f"{key} must be a JSON list of paths" in result.output
        assert _isolated_settings["settings"].read_text() == before

    @pytest.mark.parametrize(
        "key, raw, message",
        [
            ("agents.dirs", "/tmp/team", "must be a JSON object of provider to path"),
            ("agents.dirs", "5", "must be a JSON object of provider to path"),
            ("agents.dirs", '["/tmp/team"]', "must be a JSON object of provider to path"),
            ("agents.dirs", '{"kiro_cli": 5}', "must be a JSON object of provider to path"),
            ("agents.dirs.kiro_cli", "5", "must be a path"),
        ],
    )
    def test_set_agent_dirs_refuses_a_value_that_is_not_a_path(
        self, runner, _isolated_settings, key, raw, message
    ):
        result = runner.invoke(config, ["set", key, raw])

        assert result.exit_code == 1
        assert f"{key} {message}" in result.output
        assert not _isolated_settings["settings"].exists()

    def test_set_agent_dirs_accepts_an_object_of_paths(self, runner, _isolated_settings):
        assert (
            runner.invoke(config, ["set", "agents.dirs", '{"kiro_cli": "/tmp/team"}']).exit_code
            == 0
        )
        assert ConfigService.get("agents.dirs")["kiro_cli"] == "/tmp/team"


class TestConfigList:
    def test_list_includes_known_keys(self, runner, _isolated_settings):
        result = runner.invoke(config, ["list"])
        assert result.exit_code == 0
        assert "terminal.backend = " in result.output
        assert "memory.compile_mode = " in result.output

    def test_list_surfaces_network_and_auth_values_despite_being_inert(
        self, runner, _isolated_settings
    ):
        """network.*/auth.* are stored-but-inert — `list` must still surface
        them so an operator can see what's set, even though it has no effect."""
        runner.invoke(config, ["set", "network.cors_origins", '["http://example.test"]'])
        runner.invoke(config, ["set", "auth.audience", "https://api.example"])

        result = runner.invoke(config, ["list"])
        assert result.exit_code == 0
        assert 'network.cors_origins = ["http://example.test"]' in result.output
        assert 'auth.audience = "https://api.example"' in result.output


class TestConfigPath:
    def test_path_prints_settings_file(self, runner, _isolated_settings):
        result = runner.invoke(config, ["path"])
        assert result.exit_code == 0
        assert result.output.strip() == str(_isolated_settings["settings"])


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("claude_prompt_cache_ttl", "1h"),
        ("claude_auto_compact_tokens", "200000"),
        ("codex_auto_compact_tokens", "200000"),
    ],
)
def test_documented_provider_default_reset_edits_only_that_setting(runner, key, value):
    path = f"server.{key}"
    assert runner.invoke(config, ["set", "server.provider_init_timeout", "90"]).exit_code == 0
    result = runner.invoke(config, ["set", path, value])
    assert result.exit_code == 0, result.output
    assert json.loads(runner.invoke(config, ["get", path]).output) is not None

    docs = (Path(__file__).resolve().parents[3] / "docs/configuration.md").read_text()
    server_docs = docs.split("### Server (", 1)[1].split("### Memory (", 1)[0]
    assert "`cao config path`" in server_docs
    assert "remove the key from the `server` object" in server_docs
    assert "cao config set server.<setting> null" not in server_docs

    settings_path = Path(runner.invoke(config, ["path"]).output.strip())
    settings = json.loads(settings_path.read_text())
    del settings["server"][key]
    settings_path.write_text(json.dumps(settings))

    assert runner.invoke(config, ["get", path]).output.strip() == "null"
    assert runner.invoke(config, ["get", "server.provider_init_timeout"]).output.strip() == "90"
