"""``terminal.idle_timeout`` settings: defaults, validation, and ``cao config`` (#89)."""

import json

import pytest
from click.testing import CliRunner

from cli_agent_orchestrator.cli.commands.config import config as config_cli
from cli_agent_orchestrator.services import cleanup_service, settings_service
from cli_agent_orchestrator.services.config_service import ConfigService
from cli_agent_orchestrator.services.settings_service import (
    IdleTimeoutSettings,
    IdleTimeoutSettingsError,
    get_idle_timeout_settings,
    parse_idle_timeout_block,
)


@pytest.fixture
def settings_file(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    monkeypatch.setattr(settings_service, "SETTINGS_FILE", path)
    return path


def _write(path, block):
    path.write_text(json.dumps({"terminal": {"idle_timeout": block}}))


def test_absent_block_is_off_with_an_hour_window(settings_file):
    assert get_idle_timeout_settings() == IdleTimeoutSettings(enabled=False, idle_minutes=60)


def test_other_terminal_keys_leave_it_off(settings_file):
    settings_file.write_text(json.dumps({"terminal": {"keep_finished": {"enabled": True}}}))
    assert get_idle_timeout_settings().enabled is False


def test_full_and_partial_blocks_are_read(settings_file):
    _write(settings_file, {"enabled": True, "idle_minutes": 15})
    assert get_idle_timeout_settings() == IdleTimeoutSettings(True, 15)
    _write(settings_file, {"enabled": True})
    assert get_idle_timeout_settings() == IdleTimeoutSettings(True, 60)


@pytest.mark.parametrize(
    "block, words",
    [
        ({"idle_minutes": 0}, "idle_minutes must be a whole number from 1 to 10080"),
        ({"idle_minutes": 10081}, "idle_minutes"),
        ({"idle_minutes": 1.5}, "idle_minutes"),
        ({"idle_minutes": True}, "idle_minutes"),
        ({"idle_minutes": "30"}, "idle_minutes"),
        ({"enabled": "yes"}, "enabled must be true or false"),
        ({"idle_minuts": 5}, "unknown key(s) idle_minuts"),
    ],
)
def test_bad_values_are_refused_with_a_clear_message(settings_file, block, words):
    _write(settings_file, block)
    with pytest.raises(IdleTimeoutSettingsError) as exc:
        get_idle_timeout_settings()
    assert words in str(exc.value)
    assert "terminal.idle_timeout" in str(exc.value)


@pytest.mark.parametrize("block", [[], "on", 5])
def test_a_non_object_block_is_refused(block):
    with pytest.raises(IdleTimeoutSettingsError):
        parse_idle_timeout_block(block)


@pytest.mark.parametrize("minutes", [1, 10080])
def test_range_ends_are_accepted(minutes):
    assert parse_idle_timeout_block({"idle_minutes": minutes}).idle_minutes == minutes


def test_an_invalid_block_reads_as_off_for_the_sweep_and_warns_once(
    settings_file, caplog, monkeypatch
):
    monkeypatch.setattr(cleanup_service, "_last_invalid_idle_setting", None)
    _write(settings_file, {"enabled": True, "idle_minutes": 0})
    with caplog.at_level("WARNING"):
        assert cleanup_service.sweep_idle_terminals() == {}
        assert cleanup_service.sweep_idle_terminals() == {}
    assert caplog.text.count("closing idle agents is OFF") == 1


def test_startup_posture_is_silent_when_off_and_reports_when_on_or_invalid(settings_file, caplog):
    with caplog.at_level("INFO"):
        cleanup_service.log_idle_timeout_posture()
    assert "closing idle agents" not in caplog.text.lower()
    _write(settings_file, {"enabled": True, "idle_minutes": 20})
    with caplog.at_level("INFO"):
        cleanup_service.log_idle_timeout_posture()
    assert "closing idle agents: ON (after 20 idle minutes)" in caplog.text
    _write(settings_file, {"enabled": 1})
    with caplog.at_level("ERROR"):
        cleanup_service.log_idle_timeout_posture()
    assert "Closing idle agents stays OFF" in caplog.text


class TestCaoConfig:
    def test_set_writes_a_valid_value(self, settings_file):
        result = CliRunner().invoke(config_cli, ["set", "terminal.idle_timeout.enabled", "true"])
        assert result.exit_code == 0, result.output
        saved = json.loads(settings_file.read_text())
        assert saved["terminal"]["idle_timeout"] == {"enabled": True}
        assert get_idle_timeout_settings().enabled is True

    @pytest.mark.parametrize(
        "key, value, word",
        [
            ("terminal.idle_timeout.idle_minutes", "0", "idle_minutes"),
            ("terminal.idle_timeout.enabled", "maybe", "enabled"),
            ("terminal.idle_timeout.minutes", "5", "unknown key"),
        ],
    )
    def test_set_refuses_a_bad_value_and_leaves_the_file_unchanged(
        self, settings_file, key, value, word
    ):
        before = json.dumps({"terminal": {"backend": "tmux", "idle_timeout": {"enabled": True}}})
        settings_file.write_text(before)
        result = CliRunner().invoke(config_cli, ["set", "--", key, value])
        assert result.exit_code != 0
        assert word in result.output
        assert settings_file.read_text() == before

    @pytest.mark.parametrize(
        "bad_block, path",
        [
            ({"idle_timeout": {"idle_minutes": 0}}, "terminal.keep_finished.enabled"),
            ({"keep_finished": {"max_per_session": 0}}, "terminal.idle_timeout.enabled"),
        ],
    )
    def test_a_bad_value_in_one_block_does_not_stop_a_write_to_the_other(
        self, settings_file, bad_block, path
    ):
        settings_file.write_text(json.dumps({"terminal": bad_block}))
        result = CliRunner().invoke(config_cli, ["set", path, "true"])
        assert result.exit_code == 0, result.output
        saved = json.loads(settings_file.read_text())["terminal"]
        assert saved[path.split(".")[1]]["enabled"] is True

    @pytest.mark.parametrize(
        "block", [{"idle_timeout": {"idle_minutes": 0}}, {"keep_finished": {"max_per_session": 0}}]
    )
    def test_writing_the_whole_terminal_section_checks_both_blocks(self, settings_file, block):
        with pytest.raises(ValueError, match="must be a whole number"):
            ConfigService.set("terminal", block)
        assert not settings_file.exists()

    def test_get_and_list_show_the_defaults(self, settings_file):
        assert ConfigService.get("terminal.idle_timeout.enabled") is False
        assert ConfigService.get("terminal.idle_timeout.idle_minutes") == 60
        listed = ConfigService.list_all()
        assert listed["terminal.idle_timeout.enabled"] is False
        assert listed["terminal.idle_timeout.idle_minutes"] == 60

    def test_typed_config_reads_the_block_and_an_invalid_one_as_off(self, settings_file):
        _write(settings_file, {"enabled": True, "idle_minutes": 30})
        block = ConfigService.get_config().terminal.idle_timeout
        assert (block.enabled, block.idle_minutes) == (True, 30)
        _write(settings_file, {"enabled": True, "idle_minutes": 0})
        assert ConfigService.get_config().terminal.idle_timeout.enabled is False
