"""Tests for settings_service module."""

import json
import os
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from cli_agent_orchestrator.services import settings_service
from cli_agent_orchestrator.services.settings_service import (
    _DEFAULTS,
    _load,
    _save,
    get_agent_dirs,
    get_extra_agent_dirs,
    get_extra_skill_dirs,
    set_agent_dirs,
    set_extra_agent_dirs,
    set_extra_skill_dirs,
)
from cli_agent_orchestrator.utils import atomic_file


@pytest.fixture
def settings_file(tmp_path):
    """Patch SETTINGS_FILE and CAO_HOME_DIR to use a temp directory.

    Also resets get_server_settings()'s module-global cache
    (_server_settings_cache/_server_settings_signature). It used to be keyed
    only on SETTINGS_FILE's st_mtime_ns, so back-to-back tests that each wrote
    their own tmp_path/settings.json could collide on a coarse-clock filesystem
    (two writes to DIFFERENT files landing on the same st_mtime_ns tick) and a
    test would silently read the PRIOR test's cached settings -- flaky (~3-4
    failures per run on WSL2). The cache now keys on the path and its stat
    signature (see TestGetServerSettingsCacheSignature); the reset stays so each
    test's first read is its own.
    """
    fake_settings = tmp_path / "settings.json"
    settings_service._server_settings_cache = None
    settings_service._server_settings_signature = None
    with (
        patch(
            "cli_agent_orchestrator.services.settings_service.SETTINGS_FILE",
            fake_settings,
        ),
        patch(
            "cli_agent_orchestrator.services.settings_service.CAO_HOME_DIR",
            tmp_path,
        ),
    ):
        yield fake_settings
    settings_service._server_settings_cache = None
    settings_service._server_settings_signature = None


class TestLoad:
    """Tests for _load function."""

    def test_load_returns_empty_dict_when_file_does_not_exist(self, settings_file):
        """_load returns {} when the settings file does not exist."""
        assert not settings_file.exists()
        result = _load()
        assert result == {}

    def test_load_returns_empty_dict_when_file_is_corrupt_json(self, settings_file):
        """_load returns {} when file contains invalid JSON."""
        settings_file.write_text("not valid json {{{")
        result = _load()
        assert result == {}

    def test_load_returns_data_when_file_is_valid(self, settings_file):
        """_load returns parsed dict from a valid settings file."""
        data = {"agent_dirs": {"kiro_cli": "/custom/path"}, "extra_agent_dirs": ["/extra"]}
        settings_file.write_text(json.dumps(data))
        result = _load()
        assert result == data


def test_tasks_enabled_reuses_unchanged_settings_but_sees_edits(settings_file, monkeypatch):
    monkeypatch.setattr(settings_service, "time", SimpleNamespace(time_ns=lambda: 10**20))
    settings_file.write_text(json.dumps({"tasks": {"enabled": True}}))
    load = settings_service._load
    calls = []

    def counted_load():
        calls.append(None)
        return load()

    monkeypatch.setattr(settings_service, "_load", counted_load)
    assert settings_service.is_tasks_enabled() is True
    assert settings_service.is_tasks_enabled() is True
    assert len(calls) == 1
    settings_file.write_text(json.dumps({"tasks": {"enabled": False}}))
    assert settings_service.is_tasks_enabled() is False
    assert len(calls) == 2


def test_tasks_enabled_reads_same_size_edit_on_coarse_timestamp(settings_file, monkeypatch):
    clock_ns = 2_000_000_000_000
    monkeypatch.setattr(
        settings_service, "time", SimpleNamespace(time_ns=lambda: clock_ns), raising=False
    )
    original_stat = Path.stat

    def coarse_stat(path, *args, **kwargs):
        stat = original_stat(path, *args, **kwargs)
        if path != settings_file:
            return stat
        return SimpleNamespace(
            st_dev=stat.st_dev,
            st_ino=stat.st_ino,
            st_size=stat.st_size,
            st_mtime_ns=clock_ns,
            st_ctime_ns=clock_ns,
        )

    monkeypatch.setattr(Path, "stat", coarse_stat)
    settings_file.write_text('{"tasks":{"enabled":true }}')
    os.utime(settings_file, ns=(clock_ns, clock_ns))
    assert settings_service.is_tasks_enabled() is True
    settings_file.write_text('{"tasks":{"enabled":false}}')
    os.utime(settings_file, ns=(clock_ns, clock_ns))
    assert settings_service.is_tasks_enabled() is False


class TestWorkflowApprovalPosture:
    """Approval enforcement defaults on and malformed configuration cannot weaken it."""

    @pytest.mark.parametrize(
        ("contents", "source"),
        [
            ("{not valid json", settings_service.GATE_SOURCE_READ_FAILURE),
            (json.dumps([]), "invalid-settings-fallback"),
            (
                json.dumps({"workflow": "not an object"}),
                "invalid-settings-fallback",
            ),
            (
                json.dumps({"workflow": {"require_approval": None}}),
                "invalid-settings-fallback",
            ),
            (
                json.dumps({"workflow": {"require_approval": "false"}}),
                "invalid-settings-fallback",
            ),
            (
                json.dumps({"workflow": {"require_approval": 0}}),
                "invalid-settings-fallback",
            ),
        ],
    )
    def test_malformed_configuration_fails_closed(
        self, settings_file, monkeypatch, contents, source
    ):
        monkeypatch.delenv("CAO_WORKFLOW_REQUIRE_APPROVAL", raising=False)
        settings_file.write_text(contents)

        posture = settings_service.resolve_workflow_approval_posture()

        assert posture.required is True
        assert posture.source == source

    def test_explicit_boolean_false_is_the_only_file_opt_out(self, settings_file, monkeypatch):
        monkeypatch.delenv("CAO_WORKFLOW_REQUIRE_APPROVAL", raising=False)
        settings_file.write_text(json.dumps({"workflow": {"require_approval": False}}))

        posture = settings_service.resolve_workflow_approval_posture()

        assert posture == settings_service.WorkflowApprovalPosture(
            False, settings_service.GATE_SOURCE_FILE
        )


def test_get_memory_settings_drops_unvalidated_vault_data(settings_file):
    settings_file.write_text(
        json.dumps({"memory": {"vault": {"root": "/etc/shadow", "mappings": []}}})
    )

    assert "vault" not in settings_service.get_memory_settings()


def test_get_memory_settings_respects_supersede_env_override(settings_file, monkeypatch):
    settings_file.write_text(json.dumps({"memory": {"supersede": {"auto": False}}}))
    monkeypatch.setenv("CAO_MEMORY_SUPERSEDE_AUTO", "on")
    assert settings_service.get_memory_settings()["supersede"]["auto"] is True
    monkeypatch.setenv("CAO_MEMORY_SUPERSEDE_AUTO", "false")
    assert settings_service.get_memory_settings()["supersede"]["auto"] is False


def test_store_similar_requires_explicit_boolean_opt_in(settings_file):
    assert settings_service.is_memory_store_similar_enabled() is False
    for value, expected in (("true", False), (1, False), (True, True), (False, False)):
        settings_file.write_text(json.dumps({"memory": {"store_similar": {"enabled": value}}}))
        assert settings_service.is_memory_store_similar_enabled() is expected


def test_store_scope_feedback_requires_explicit_boolean_opt_in(settings_file):
    assert settings_service.is_memory_store_scope_feedback_enabled() is False
    for value, expected in (("true", False), (1, False), (True, True), (False, False)):
        settings_file.write_text(
            json.dumps({"memory": {"store_scope_feedback": {"enabled": value}}})
        )
        assert settings_service.is_memory_store_scope_feedback_enabled() is expected

    settings_service.set_memory_setting("store_scope_feedback.enabled", True)
    assert settings_service.is_memory_store_scope_feedback_enabled() is True
    with pytest.raises(ValueError, match="must be a bool"):
        settings_service.set_memory_setting("store_scope_feedback.enabled", "true")


def test_usage_receipts_require_a_literal_true(settings_file, monkeypatch):
    assert settings_service.is_memory_usage_receipt_enabled() is False
    assert settings_service.get_memory_settings()["usage_receipt"] == {"enabled": False}
    monkeypatch.setenv("CAO_MEMORY_USAGE_RECEIPT_ENABLED", "true")  # there is no such override
    for value in ("true", 1, "on", None, False):
        settings_file.write_text(json.dumps({"memory": {"usage_receipt": {"enabled": value}}}))
        assert settings_service.is_memory_usage_receipt_enabled() is False
    for section in (True, "true", ["enabled"], None):
        settings_file.write_text(json.dumps({"memory": {"usage_receipt": section}}))
        assert settings_service.is_memory_usage_receipt_enabled() is False
    settings_file.write_text("{broken")
    assert settings_service.is_memory_usage_receipt_enabled() is False
    settings_file.write_text("{}")

    settings_service.set_memory_setting("usage_receipt.enabled", True)
    assert settings_service.is_memory_usage_receipt_enabled() is True
    assert settings_service.is_memory_receipt_enabled() is False
    with pytest.raises(ValueError, match="must be a bool"):
        settings_service.set_memory_setting("usage_receipt.enabled", "true")


def test_memory_injection_project_file_writes_default_off_and_round_trip(settings_file):
    assert settings_service.get_memory_settings()["injection"]["write_project_files"] is False

    settings_service.set_memory_setting("injection.write_project_files", True)

    assert settings_service.get_memory_settings()["injection"]["write_project_files"] is True


class TestSave:
    """Tests for _save function."""

    def test_save_creates_file(self, settings_file):
        """_save writes JSON to the settings file."""
        data = {"key": "value"}
        _save(data)
        assert settings_file.exists()
        assert json.loads(settings_file.read_text()) == data

    def test_save_creates_parent_directory_if_needed(self, tmp_path):
        """_save creates parent directories if they don't exist yet."""
        nested_dir = tmp_path / "a" / "b" / "c"
        fake_settings = nested_dir / "settings.json"
        with (
            patch(
                "cli_agent_orchestrator.services.settings_service.SETTINGS_FILE",
                fake_settings,
            ),
            patch(
                "cli_agent_orchestrator.services.settings_service.CAO_HOME_DIR",
                nested_dir,
            ),
        ):
            _save({"hello": "world"})
            assert fake_settings.exists()
            assert json.loads(fake_settings.read_text()) == {"hello": "world"}

    def test_save_overwrites_existing_file(self, settings_file):
        """_save overwrites a previous settings file."""
        _save({"old": True})
        _save({"new": True})
        assert json.loads(settings_file.read_text()) == {"new": True}

    def test_save_atomically_replaces_and_enforces_private_mode(self, settings_file, monkeypatch):
        settings_file.write_text('{"old": true}')
        settings_file.chmod(0o640)
        monkeypatch.setattr(atomic_file, "LOCK_DIR", settings_file.parent / "locks")
        real_replace = atomic_file.os.replace
        replacements = []

        def _record_replace(source, target):
            replacements.append((Path(source), Path(target)))
            real_replace(source, target)

        monkeypatch.setattr(atomic_file.os, "replace", _record_replace)

        _save({"new": True})

        assert len(replacements) == 1
        assert replacements[0][1] == settings_file
        assert json.loads(settings_file.read_text()) == {"new": True}
        assert settings_file.stat().st_mode & 0o777 == 0o600

    def test_save_replaces_settings_symlink_and_preserves_target(self, settings_file, monkeypatch):
        target = settings_file.with_name("dotfiles-settings.json")
        target.write_text('{"old": true}')
        target.chmod(0o640)
        settings_file.symlink_to(target)
        monkeypatch.setattr(atomic_file, "LOCK_DIR", settings_file.parent / "locks")

        _save({"new": True})

        assert not settings_file.is_symlink()
        assert json.loads(target.read_text()) == {"old": True}
        assert json.loads(settings_file.read_text()) == {"new": True}
        assert target.stat().st_mode & 0o777 == 0o640

    def test_save_replaces_dangling_settings_symlink(self, settings_file, monkeypatch):
        target = settings_file.with_name("dotfiles-settings.json")
        settings_file.symlink_to(target)
        monkeypatch.setattr(atomic_file, "LOCK_DIR", settings_file.parent / "locks")

        _save({"new": True})

        assert not settings_file.is_symlink()
        assert not target.exists()
        assert json.loads(settings_file.read_text()) == {"new": True}

    def test_concurrent_writes_and_reads_surface_writer_errors(self, settings_file, monkeypatch):
        """Exercise concurrent access; replace and mode assertions pin atomicity."""
        monkeypatch.setattr(atomic_file, "LOCK_DIR", settings_file.parent / "locks")
        _save({"iteration": -1, "payload": "x" * 4096})
        finished = threading.Event()
        failures = []

        def _writer():
            try:
                for iteration in range(150):
                    _save({"iteration": iteration, "payload": str(iteration) * 4096})
            except Exception as exc:  # noqa: BLE001 - captured for the test thread
                failures.append(exc)
            finally:
                finished.set()

        def _reader():
            while not finished.is_set():
                try:
                    value = json.loads(settings_file.read_text())
                    assert isinstance(value["iteration"], int)
                    assert isinstance(value["payload"], str)
                except Exception as exc:  # noqa: BLE001 - captured for the test thread
                    failures.append(exc)
                    return

        writer = threading.Thread(target=_writer)
        reader = threading.Thread(target=_reader)
        reader.start()
        writer.start()
        writer.join(timeout=10)
        reader.join(timeout=10)

        assert not writer.is_alive()
        assert not reader.is_alive()
        assert failures == []


class TestGetAgentDirs:
    """Tests for get_agent_dirs function."""

    def test_returns_defaults_when_no_settings_file(self, settings_file):
        """get_agent_dirs returns all default dirs when no settings file exists."""
        result = get_agent_dirs()
        assert result == _DEFAULTS

    def test_returns_saved_overrides_merged_with_defaults(self, settings_file):
        """get_agent_dirs merges saved overrides on top of defaults."""
        custom = {"kiro_cli": "/my/custom/kiro"}
        settings_file.write_text(json.dumps({"agent_dirs": custom}))
        result = get_agent_dirs()
        # The overridden key should have the custom value
        assert result["kiro_cli"] == "/my/custom/kiro"
        # Other defaults should be preserved
        assert result["claude_code"] == _DEFAULTS["claude_code"]
        assert result["codex"] == _DEFAULTS["codex"]

    def test_returns_all_default_keys(self, settings_file):
        """get_agent_dirs always returns all known provider keys."""
        result = get_agent_dirs()
        for key in _DEFAULTS:
            assert key in result


class TestSetAgentDirs:
    """Tests for set_agent_dirs function."""

    def test_updates_known_provider(self, settings_file):
        """set_agent_dirs updates a known provider and returns merged result."""
        result = set_agent_dirs({"codex": "/new/codex/path"})
        assert result["codex"] == "/new/codex/path"
        # Other defaults preserved
        assert result["kiro_cli"] == _DEFAULTS["kiro_cli"]

    def test_ignores_unknown_providers(self, settings_file):
        """set_agent_dirs ignores provider names not in _DEFAULTS."""
        result = set_agent_dirs({"unknown_provider": "/some/path"})
        assert "unknown_provider" not in result
        # All defaults unchanged
        assert result == _DEFAULTS

    def test_persists_to_disk_and_can_be_read_back(self, settings_file):
        """set_agent_dirs writes to disk; get_agent_dirs reads it back."""
        set_agent_dirs({"claude_code": "/persisted/path"})
        fresh = get_agent_dirs()
        assert fresh["claude_code"] == "/persisted/path"

    def test_multiple_updates_accumulate(self, settings_file):
        """Successive set_agent_dirs calls accumulate overrides."""
        set_agent_dirs({"kiro_cli": "/first"})
        set_agent_dirs({"codex": "/second"})
        result = get_agent_dirs()
        assert result["kiro_cli"] == "/first"
        assert result["codex"] == "/second"

    def test_mixed_known_and_unknown_providers(self, settings_file):
        """set_agent_dirs stores known and ignores unknown in a single call."""
        result = set_agent_dirs({"kiro_cli": "/yes", "bogus": "/no"})
        assert result["kiro_cli"] == "/yes"
        assert "bogus" not in result


class TestGetExtraAgentDirs:
    """Tests for get_extra_agent_dirs function."""

    def test_returns_empty_list_when_none_set(self, settings_file):
        """get_extra_agent_dirs returns [] when no extra dirs configured."""
        result = get_extra_agent_dirs()
        assert result == []

    def test_returns_saved_extra_dirs(self, settings_file):
        """get_extra_agent_dirs returns the saved list."""
        settings_file.write_text(json.dumps({"extra_agent_dirs": ["/a", "/b"]}))
        result = get_extra_agent_dirs()
        assert result == ["/a", "/b"]


class TestSetExtraAgentDirs:
    """Tests for set_extra_agent_dirs function."""

    def test_saves_and_returns_dirs(self, settings_file):
        """set_extra_agent_dirs saves dirs and returns them."""
        result = set_extra_agent_dirs(["/dir1", "/dir2"])
        assert result == ["/dir1", "/dir2"]

    def test_strips_empty_strings(self, settings_file):
        """set_extra_agent_dirs removes empty or whitespace-only strings."""
        result = set_extra_agent_dirs(["/valid", "", "  ", "/also-valid"])
        assert result == ["/valid", "/also-valid"]

    def test_persists_to_disk(self, settings_file):
        """set_extra_agent_dirs persists to disk so get_extra_agent_dirs reads it."""
        set_extra_agent_dirs(["/persisted"])
        assert get_extra_agent_dirs() == ["/persisted"]

    def test_replaces_previous_list(self, settings_file):
        """set_extra_agent_dirs replaces the entire previous list."""
        set_extra_agent_dirs(["/first"])
        set_extra_agent_dirs(["/second"])
        assert get_extra_agent_dirs() == ["/second"]

    def test_empty_list_clears_previous(self, settings_file):
        """Setting an empty list clears all extra dirs."""
        set_extra_agent_dirs(["/something"])
        set_extra_agent_dirs([])
        assert get_extra_agent_dirs() == []


class TestGetExtraSkillDirs:
    """Tests for get_extra_skill_dirs function."""

    def test_returns_empty_list_when_none_set(self, settings_file):
        """get_extra_skill_dirs returns [] when no extra dirs configured."""
        result = get_extra_skill_dirs()
        assert result == []

    def test_returns_saved_extra_dirs(self, settings_file):
        """get_extra_skill_dirs returns the saved list."""
        settings_file.write_text(json.dumps({"extra_skill_dirs": ["/a", "/b"]}))
        result = get_extra_skill_dirs()
        assert result == ["/a", "/b"]

    def test_filters_non_string_and_empty_entries(self, settings_file):
        """Malformed persisted entries (null/numbers/blank) are dropped, not returned.

        Otherwise Path(extra) in _skill_search_dirs() would raise TypeError and
        break skill listing/loading.
        """
        settings_file.write_text(
            json.dumps({"extra_skill_dirs": ["/valid", None, 123, "", "  ", "/also-valid"]})
        )
        assert get_extra_skill_dirs() == ["/valid", "/also-valid"]


class TestSetExtraSkillDirs:
    """Tests for set_extra_skill_dirs function."""

    def test_saves_and_returns_dirs(self, settings_file):
        """set_extra_skill_dirs saves dirs and returns them."""
        result = set_extra_skill_dirs(["/dir1", "/dir2"])
        assert result == ["/dir1", "/dir2"]

    def test_strips_empty_strings(self, settings_file):
        """set_extra_skill_dirs removes empty or whitespace-only strings."""
        result = set_extra_skill_dirs(["/valid", "", "  ", "/also-valid"])
        assert result == ["/valid", "/also-valid"]

    def test_ignores_non_string_entries(self, settings_file):
        """Non-string entries are dropped rather than crashing on .strip()."""
        result = set_extra_skill_dirs(["/valid", None, 123, "/also-valid"])
        assert result == ["/valid", "/also-valid"]

    def test_persists_to_disk(self, settings_file):
        """set_extra_skill_dirs persists to disk so get_extra_skill_dirs reads it."""
        set_extra_skill_dirs(["/persisted"])
        assert get_extra_skill_dirs() == ["/persisted"]

    def test_replaces_previous_list(self, settings_file):
        """set_extra_skill_dirs replaces the entire previous list."""
        set_extra_skill_dirs(["/first"])
        set_extra_skill_dirs(["/second"])
        assert get_extra_skill_dirs() == ["/second"]

    def test_empty_list_clears_previous(self, settings_file):
        """Setting an empty list clears all extra dirs."""
        set_extra_skill_dirs(["/something"])
        set_extra_skill_dirs([])
        assert get_extra_skill_dirs() == []


class TestExtraAgentAndSkillDirsAreIndependent:
    """The agent and skill extra-dir lists are stored under separate keys."""

    def test_independent_keys(self, settings_file):
        set_extra_agent_dirs(["/agents"])
        set_extra_skill_dirs(["/skills"])
        assert get_extra_agent_dirs() == ["/agents"]
        assert get_extra_skill_dirs() == ["/skills"]


class TestGetServerSettings:
    """Tests for get_server_settings function."""

    def test_returns_defaults_when_no_settings(self, settings_file):
        """Returns default values when no server section exists."""
        from cli_agent_orchestrator.services.settings_service import get_server_settings

        result = get_server_settings()
        assert result == {
            "mcp_request_timeout": 30,
            "event_bus_max_queue_size": 1024,
            "provider_init_timeout": 60,
            "startup_prompt_handler_timeout": 20,
            "state_buffer_max": 32768,
        }

    def test_reads_custom_values(self, settings_file):
        """Reads custom values from settings.json."""
        from cli_agent_orchestrator.services.settings_service import get_server_settings

        _save({"server": {"mcp_request_timeout": 120, "provider_init_timeout": 90}})
        result = get_server_settings()
        assert result["mcp_request_timeout"] == 120
        assert result["provider_init_timeout"] == 90
        # Unset keys keep defaults
        assert result["event_bus_max_queue_size"] == 1024
        assert result["startup_prompt_handler_timeout"] == 20

    def test_ignores_unknown_keys(self, settings_file):
        """Unknown keys in server section are ignored."""
        from cli_agent_orchestrator.services.settings_service import get_server_settings

        _save({"server": {"unknown_key": 999, "mcp_request_timeout": 60}})
        result = get_server_settings()
        assert "unknown_key" not in result
        assert result["mcp_request_timeout"] == 60

    def test_invalid_type_falls_back_to_default(self, settings_file):
        """Invalid types fall back to defaults with warning."""
        from cli_agent_orchestrator.services.settings_service import get_server_settings

        _save({"server": {"mcp_request_timeout": "not_a_number"}})
        result = get_server_settings()
        assert result["mcp_request_timeout"] == 30

    def test_negative_value_falls_back_to_default(self, settings_file):
        """Negative values fall back to defaults."""
        from cli_agent_orchestrator.services.settings_service import get_server_settings

        _save({"server": {"provider_init_timeout": -5}})
        result = get_server_settings()
        assert result["provider_init_timeout"] == 60

    def test_state_buffer_max_reads_custom_value(self, settings_file):
        from cli_agent_orchestrator.services.settings_service import get_server_settings

        _save({"server": {"state_buffer_max": 65536}})
        result = get_server_settings()
        assert result["state_buffer_max"] == 65536

    def test_state_buffer_max_is_int(self, settings_file):
        """A settings.json float (e.g. 32768.0) must come back as int -- it's
        used as a slice bound (``buffer[-state_buffer_max:]``), which raises
        TypeError on a float."""
        from cli_agent_orchestrator.services.settings_service import get_server_settings

        _save({"server": {"state_buffer_max": 65536.0}})
        result = get_server_settings()
        assert result["state_buffer_max"] == 65536
        assert isinstance(result["state_buffer_max"], int)

    def test_state_buffer_max_zero_falls_back_to_default(self, settings_file):
        """0 must not silently disable truncation: ``buffer[-0:]`` is the
        whole buffer (``-0 == 0``, and ``s[0:]`` is everything), not an empty
        slice -- unbounded per-terminal memory from a config typo."""
        from cli_agent_orchestrator.services.settings_service import get_server_settings

        _save({"server": {"state_buffer_max": 0}})
        result = get_server_settings()
        assert result["state_buffer_max"] == 32768

    def test_state_buffer_max_negative_falls_back_to_default(self, settings_file):
        from cli_agent_orchestrator.services.settings_service import get_server_settings

        _save({"server": {"state_buffer_max": -1}})
        result = get_server_settings()
        assert result["state_buffer_max"] == 32768

    def test_state_buffer_max_fractional_below_one_falls_back_to_default(self, settings_file):
        """0.5 passes the naive ``val <= 0`` check (0.5 > 0) but truncates to
        0 once coerced to int for the slice bound -- ``buffer[-0:]`` is the
        same unbounded-buffer failure mode as the zero case above, just
        reached through the float door instead. The guard must check
        ``int(val) <= 0``, not ``val <= 0``."""
        from cli_agent_orchestrator.services.settings_service import get_server_settings

        _save({"server": {"state_buffer_max": 0.5}})
        result = get_server_settings()
        assert result["state_buffer_max"] == 32768

    def test_state_buffer_max_invalid_type_falls_back_to_default(self, settings_file):
        from cli_agent_orchestrator.services.settings_service import get_server_settings

        _save({"server": {"state_buffer_max": "not_a_number"}})
        result = get_server_settings()
        assert result["state_buffer_max"] == 32768

    def test_state_buffer_max_env_override(self, settings_file, monkeypatch):
        from cli_agent_orchestrator.services.settings_service import get_server_settings

        # Write the (empty) file so this test reads a settings file of its own.
        # get_server_settings() caches on the path and its stat signature, and
        # the settings_file fixture resets that cache before each test.
        _save({})
        monkeypatch.setenv("CAO_STATE_BUFFER_MAX", "65536")
        result = get_server_settings()
        assert result["state_buffer_max"] == 65536

    def test_state_buffer_max_env_override_beats_settings_file(self, settings_file, monkeypatch):
        from cli_agent_orchestrator.services.settings_service import get_server_settings

        _save({"server": {"state_buffer_max": 16384}})
        monkeypatch.setenv("CAO_STATE_BUFFER_MAX", "65536")
        result = get_server_settings()
        assert result["state_buffer_max"] == 65536

    def test_state_buffer_max_env_zero_falls_back_to_default(self, settings_file, monkeypatch):
        from cli_agent_orchestrator.services.settings_service import get_server_settings

        _save({})  # see test_state_buffer_max_env_override for why
        monkeypatch.setenv("CAO_STATE_BUFFER_MAX", "0")
        result = get_server_settings()
        assert result["state_buffer_max"] == 32768


class TestGetServerSettingsCacheSignature:
    """Regression for #2265: the cache was keyed on ``st_mtime_ns`` alone.

    A write that lands on the same coarse timestamp tick as the write before it
    keeps ``st_mtime_ns`` unchanged, so the cache served the first write. WSL2's
    ext4 gave 32 distinct mtimes over 2000 back-to-back writes. ``os.utime``
    pins the second write's mtime here, which is what a same-tick write looks like.
    """

    def test_replaced_file_with_the_same_mtime_is_read_again(self, settings_file):
        """Both mtimes are older than two seconds, so only the signature can catch it."""
        from cli_agent_orchestrator.services.settings_service import get_server_settings

        settings_file.write_text(json.dumps({"server": {"provider_init_timeout": 90}}))
        old_ns = settings_file.stat().st_mtime_ns - 10_000_000_000
        os.utime(settings_file, ns=(old_ns, old_ns))
        assert get_server_settings()["provider_init_timeout"] == 90

        # A new inode, the way locked_atomic_write replaces settings.json.
        replacement = settings_file.with_name("settings.json.new")
        replacement.write_text(json.dumps({"server": {"provider_init_timeout": 240}}))
        os.utime(replacement, ns=(old_ns, old_ns))
        os.replace(replacement, settings_file)
        assert settings_file.stat().st_mtime_ns == old_ns

        assert get_server_settings()["provider_init_timeout"] == 240

    def test_recent_rewrite_of_the_same_size_is_read_again(self, settings_file):
        """Same inode, same size, same mtime.

        The read before the rewrite was inside the two-second window, so it stored
        no signature and the next read loads the file again. (The rewrite also
        moves ctime, which catches it on hosts with a fine ctime.)
        """
        from cli_agent_orchestrator.services.settings_service import get_server_settings

        settings_file.write_text(json.dumps({"server": {"provider_init_timeout": 90}}))
        first = settings_file.stat()
        assert get_server_settings()["provider_init_timeout"] == 90

        settings_file.write_text(json.dumps({"server": {"provider_init_timeout": 91}}))
        os.utime(settings_file, ns=(first.st_atime_ns, first.st_mtime_ns))
        after = settings_file.stat()
        assert (after.st_ino, after.st_size) == (first.st_ino, first.st_size)

        assert get_server_settings()["provider_init_timeout"] == 91

    def test_a_read_inside_the_window_is_not_trusted_after_it(self, settings_file):
        """A read in the two seconds after a write must not be cached as final.

        A same-size rewrite in the same tick after that read would leave the
        signature equal, so the first read after the window has to load again.
        """
        from cli_agent_orchestrator.services.settings_service import get_server_settings

        settings_file.write_text(json.dumps({"server": {"provider_init_timeout": 90}}))
        written_ns = settings_file.stat().st_mtime_ns
        clock = SimpleNamespace(time_ns=lambda: written_ns)

        with (
            patch.object(settings_service, "time", clock),
            patch.object(settings_service, "_load", wraps=settings_service._load) as load,
        ):
            assert get_server_settings()["provider_init_timeout"] == 90
            clock.time_ns = lambda: written_ns + 3_000_000_000
            assert get_server_settings()["provider_init_timeout"] == 90
            assert load.call_count == 2
            assert get_server_settings()["provider_init_timeout"] == 90
            assert load.call_count == 2

    def test_a_cached_read_is_not_used_while_the_file_is_recent(self, settings_file):
        """The window applies to the lookup too, not only to what is stored.

        The file's mtime starts 3 s ahead of the clock (a writer whose clock runs
        ahead), so the first read is outside the window and cached. Once the clock
        reaches the mtime the file is recent, and a rewrite in that tick could keep
        the signature, so the cached read must not be used.
        """
        from cli_agent_orchestrator.services.settings_service import get_server_settings

        settings_file.write_text(json.dumps({"server": {"provider_init_timeout": 90}}))
        written_ns = settings_file.stat().st_mtime_ns
        clock = SimpleNamespace(time_ns=lambda: written_ns - 3_000_000_000)

        with (
            patch.object(settings_service, "time", clock),
            patch.object(settings_service, "_load", wraps=settings_service._load) as load,
        ):
            assert get_server_settings()["provider_init_timeout"] == 90
            assert load.call_count == 1
            clock.time_ns = lambda: written_ns
            assert get_server_settings()["provider_init_timeout"] == 90
            assert load.call_count == 2

    def test_an_older_file_is_read_once(self, settings_file):
        from cli_agent_orchestrator.services.settings_service import get_server_settings

        settings_file.write_text(json.dumps({"server": {"provider_init_timeout": 90}}))
        old_ns = settings_file.stat().st_mtime_ns - 10_000_000_000
        os.utime(settings_file, ns=(old_ns, old_ns))

        with patch.object(settings_service, "_load", wraps=settings_service._load) as load:
            assert get_server_settings()["provider_init_timeout"] == 90
            assert get_server_settings()["provider_init_timeout"] == 90
        assert load.call_count == 1

    def test_another_settings_file_is_not_served_from_the_cache(self, settings_file, tmp_path):
        from cli_agent_orchestrator.services.settings_service import get_server_settings

        settings_file.write_text(json.dumps({"server": {"provider_init_timeout": 90}}))
        old_ns = settings_file.stat().st_mtime_ns - 10_000_000_000
        os.utime(settings_file, ns=(old_ns, old_ns))
        assert get_server_settings()["provider_init_timeout"] == 90

        other = tmp_path / "other" / "settings.json"
        other.parent.mkdir()
        other.write_text(json.dumps({"server": {"provider_init_timeout": 120}}))
        os.utime(other, ns=(old_ns, old_ns))
        with patch.object(settings_service, "SETTINGS_FILE", other):
            assert get_server_settings()["provider_init_timeout"] == 120


# ===========================================================================
# PR 526 human review — IMPORTANT: the four workflow_journal_* settings had ZERO
# write-path test coverage.
#
# set_memory_setting validates these keys (bool-vs-int discrimination, per-key
# minimums), but every retention test monkeypatches get_memory_settings to a plain
# dict, so the REAL write path — validate, persist, read back — was never
# exercised. A regression that dropped the bool guard, or the >= 1 minimum on
# output_cap_bytes, would have gone unnoticed.
#
# These drive set_memory_setting directly against the isolated tmp settings file
# (the `settings_file` fixture patches SETTINGS_FILE + CAO_HOME_DIR and resets the
# get_server_settings cache), so no test here can read or write a real ~/.cao.
# ===========================================================================
_WF_INT_KEYS = [
    "workflow_journal_output_cap_bytes",
    "workflow_journal_retention_days",
    "workflow_journal_retention_count",
]
# Hard-coded rather than derived from the production constants under test: a
# fixture sourced from `_WORKFLOW_JOURNAL_INT_KEYS` would follow a bad rename and
# stay green. Minimums are likewise literal — 1 for the cap (a 0-byte cap would
# truncate every output to just the marker), 0 for the two retention bounds
# (where 0 means "bound disabled").
_WF_INT_MINIMUMS = {
    "workflow_journal_output_cap_bytes": 1,
    "workflow_journal_retention_days": 0,
    "workflow_journal_retention_count": 0,
}
_WF_BOOL_KEY = "workflow_journal_capture_output"


def test_literal_key_tables_still_match_the_production_frozensets():
    """The literals above are the point — but they must still COVER production.

    Keeping them literal stops a rename from dragging the tests along silently.
    The gap that leaves (PR #526 review fix cycle 1): if a key were DELETED from
    the production frozenset, every rejection test would still pass — for the
    wrong reason, via the ``else: raise ValueError("Unknown memory setting")``
    branch, which raises the same exception type the tests assert on. This
    equality check closes that hole without weakening the literals: it is the one
    place allowed to compare against the production value, and it asserts
    coverage, not behaviour.
    """
    assert set(_WF_INT_KEYS) == settings_service._WORKFLOW_JOURNAL_INT_KEYS
    assert set(_WF_INT_MINIMUMS) == set(_WF_INT_KEYS)
    assert {_WF_BOOL_KEY} == settings_service._WORKFLOW_JOURNAL_BOOL_KEYS


class TestWorkflowJournalSettingsWritePath:
    """set_memory_setting validation + persistence for the four #504 keys."""

    def test_the_four_keys_are_accepted_by_the_write_path(self, settings_file):
        """All four are in the allow-list — an unknown key raises, these do not."""
        settings_service.set_memory_setting(_WF_BOOL_KEY, True)
        for key in _WF_INT_KEYS:
            settings_service.set_memory_setting(key, 7)
        stored = settings_service.get_memory_settings()
        assert stored[_WF_BOOL_KEY] is True
        for key in _WF_INT_KEYS:
            assert stored[key] == 7

    def test_round_trip_persists_to_disk_not_just_memory(self, settings_file):
        """The value survives a re-read of the file — a real persisted write."""
        settings_service.set_memory_setting("workflow_journal_retention_days", 45)
        on_disk = json.loads(settings_file.read_text())
        assert on_disk["memory"]["workflow_journal_retention_days"] == 45
        assert settings_service.get_memory_settings()["workflow_journal_retention_days"] == 45

    @pytest.mark.parametrize("key", _WF_INT_KEYS)
    def test_int_key_rejects_a_string(self, settings_file, key):
        with pytest.raises(ValueError, match="must be an int"):
            settings_service.set_memory_setting(key, "30")

    @pytest.mark.parametrize("key", _WF_INT_KEYS)
    @pytest.mark.parametrize("bad", [True, False])
    def test_int_key_rejects_a_bool_masquerading_as_an_int(self, settings_file, key, bad):
        """bool is an int SUBCLASS, so a naive isinstance(value, int) would admit
        True/False and persist 1/0 for a retention bound. The guard must reject it
        by type, not coerce it."""
        with pytest.raises(ValueError, match="must be an int"):
            settings_service.set_memory_setting(key, bad)

    @pytest.mark.parametrize("key", _WF_INT_KEYS)
    def test_int_key_rejects_a_float(self, settings_file, key):
        with pytest.raises(ValueError, match="must be an int"):
            settings_service.set_memory_setting(key, 30.5)

    @pytest.mark.parametrize("key", _WF_INT_KEYS)
    def test_int_key_rejects_a_value_below_its_minimum(self, settings_file, key):
        """One below each key's own floor must be rejected, and the rejection must
        leave NOTHING persisted (a partial write would be worse than the error)."""
        below = _WF_INT_MINIMUMS[key] - 1
        with pytest.raises(ValueError, match="must be >="):
            settings_service.set_memory_setting(key, below)
        assert key not in settings_service.get_memory_settings()

    @pytest.mark.parametrize("key", _WF_INT_KEYS)
    def test_int_key_accepts_exactly_its_minimum(self, settings_file, key):
        """The boundary is inclusive: 1 for the cap, 0 for the two retention
        bounds (0 = bound disabled, which sweep_runs honours as a no-op)."""
        minimum = _WF_INT_MINIMUMS[key]
        settings_service.set_memory_setting(key, minimum)
        assert settings_service.get_memory_settings()[key] == minimum

    def test_output_cap_bytes_rejects_zero_but_retention_accepts_it(self, settings_file):
        """The asymmetry is deliberate and load-bearing, so pin it directly: a
        0-byte output cap is meaningless, while 0 on a retention bound means
        'unlimited'. A single shared minimum would break one of the two."""
        with pytest.raises(ValueError, match="must be >= 1"):
            settings_service.set_memory_setting("workflow_journal_output_cap_bytes", 0)
        settings_service.set_memory_setting("workflow_journal_retention_days", 0)
        settings_service.set_memory_setting("workflow_journal_retention_count", 0)
        stored = settings_service.get_memory_settings()
        assert stored["workflow_journal_retention_days"] == 0
        assert stored["workflow_journal_retention_count"] == 0

    @pytest.mark.parametrize("bad", [1, 0, "true", None, 1.0])
    def test_bool_key_rejects_a_non_bool(self, settings_file, bad):
        """capture_output gates whether payloads are retained at all, so a truthy
        1 or "true" must NOT be coerced into enabling capture."""
        with pytest.raises(ValueError, match="must be a bool"):
            settings_service.set_memory_setting(_WF_BOOL_KEY, bad)
        assert _WF_BOOL_KEY not in settings_service.get_memory_settings()

    @pytest.mark.parametrize("value", [True, False])
    def test_bool_key_round_trips_both_values(self, settings_file, value):
        settings_service.set_memory_setting(_WF_BOOL_KEY, value)
        assert settings_service.get_memory_settings()[_WF_BOOL_KEY] is value

    def test_retention_getters_read_the_persisted_values(self, settings_file):
        """The seam the retention tests monkeypatch away: prove the real write path
        feeds workflow_retention's getters, so a persisted value actually takes
        effect end-to-end."""
        from cli_agent_orchestrator.services import workflow_retention

        settings_service.set_memory_setting("workflow_journal_retention_days", 12)
        settings_service.set_memory_setting("workflow_journal_retention_count", 34)
        settings_service.set_memory_setting("workflow_journal_output_cap_bytes", 2048)
        settings_service.set_memory_setting(_WF_BOOL_KEY, True)

        assert workflow_retention.retention_days() == 12
        assert workflow_retention.retention_count() == 34
        assert workflow_retention.output_cap_bytes() == 2048
        assert workflow_retention.capture_enabled() is True

    def test_a_rejected_write_leaves_a_previously_stored_value_intact(self, settings_file):
        """A failed validation must not clobber what was already persisted."""
        settings_service.set_memory_setting("workflow_journal_retention_days", 30)
        with pytest.raises(ValueError):
            settings_service.set_memory_setting("workflow_journal_retention_days", -5)
        assert settings_service.get_memory_settings()["workflow_journal_retention_days"] == 30

    def test_an_unknown_workflow_journal_like_key_is_still_rejected(self, settings_file):
        """The allow-list is exact, not a prefix match — a typo'd key must raise
        rather than being silently persisted as an unread setting."""
        with pytest.raises(ValueError, match="Unknown memory setting"):
            settings_service.set_memory_setting("workflow_journal_retention_dayz", 30)


def _valid_vault_object(root):
    return {
        "enabled": True,
        "vaults": [
            {
                "id": "primary",
                "root": str(root),
                "managed_folder": "CAO",
                "mappings": [
                    {
                        "folder": "CAO",
                        "scope": "agent",
                        "scope_id": "writer",
                        "writable": True,
                    }
                ],
            }
        ],
    }


def test_vault_subkey_settings_point_to_manual_configuration(settings_file):
    with pytest.raises(ValueError) as exc:
        settings_service.set_memory_setting("vault.enabled", True)
    message = str(exc.value)
    assert "memory.vault" in message
    assert "cao config set memory.vault '<json object>'" in message
    assert str(settings_file) in message
    assert "cao memory vault status" in message
    assert not settings_file.exists()


def test_vault_malformed_json_string_reports_parse_error(settings_file):
    with pytest.raises(ValueError, match="vault value is not valid JSON"):
        settings_service.set_memory_setting("vault", '{"enabled": true,}')
    assert not settings_file.exists()


def test_vault_valid_json_string_is_parsed_and_stored(settings_file, tmp_path):
    # Leading whitespace keeps the CLI _coerce from parsing the value, so the
    # setter receives the raw string and must parse it itself.
    vault_root = tmp_path / "vault"
    (vault_root / "CAO").mkdir(parents=True)

    result = settings_service.set_memory_setting(
        "vault", " " + json.dumps(_valid_vault_object(vault_root))
    )

    stored = json.loads(settings_file.read_text())["memory"]["vault"]
    assert result["vault"] == stored
    assert stored["enabled"] is True
    assert stored["vaults"][0]["root"] == str(vault_root)


def _vault_object_with_project_mappings(root):
    obj = _valid_vault_object(root)
    obj["vaults"][0]["mappings"] += [
        {"folder": "Projects/a", "scope": "project", "scope_id": "alias-a"},
        {"folder": "Projects/b", "scope": "project", "scope_id": "alias-b"},
    ]
    return obj


def test_vault_set_rejects_mappings_that_alias_to_one_project(settings_file, tmp_path, monkeypatch):
    # The load path refuses mappings that canonicalize onto one
    # (scope, scope_id); the setter must refuse them too instead of echoing
    # success for a config no load will accept.
    from cli_agent_orchestrator.services.vault import binding

    vault_root = tmp_path / "vault"
    (vault_root / "CAO").mkdir(parents=True)
    monkeypatch.setattr(binding, "get_project_id_by_alias", lambda *_a, **_k: "same-project")

    with pytest.raises(ValueError, match="same \(scope, scope_id\)"):
        settings_service.set_memory_setting(
            "vault", _vault_object_with_project_mappings(vault_root)
        )
    assert not settings_file.exists()


def test_vault_set_proceeds_when_alias_table_unavailable(settings_file, tmp_path, monkeypatch):
    # Fresh home, no database yet: authoring must not be blocked; the load
    # path still fails closed if the alias table stays unavailable.
    from cli_agent_orchestrator.clients.database import (
        ProjectAliasLookupUnavailableError,
    )
    from cli_agent_orchestrator.services.vault import binding

    def _unavailable(*_a, **_k):
        raise ProjectAliasLookupUnavailableError("no database")

    vault_root = tmp_path / "vault"
    (vault_root / "CAO").mkdir(parents=True)
    monkeypatch.setattr(binding, "get_project_id_by_alias", _unavailable)

    result = settings_service.set_memory_setting(
        "vault", _vault_object_with_project_mappings(vault_root)
    )
    assert result["vault"]["enabled"] is True


def test_vault_set_log_redacts_object(settings_file, tmp_path, caplog):
    vault_root = tmp_path / "vault"
    (vault_root / "CAO").mkdir(parents=True)

    with caplog.at_level("INFO", logger="cli_agent_orchestrator.services.settings_service"):
        settings_service.set_memory_setting("vault", _valid_vault_object(vault_root))

    assert "vault=<redacted>" in caplog.text
    assert str(vault_root) not in caplog.text


def test_vault_whole_object_round_trips_canonicalized(settings_file, tmp_path):
    vault_root = tmp_path / "vault"
    (vault_root / "CAO").mkdir(parents=True)

    result = settings_service.set_memory_setting("vault", _valid_vault_object(vault_root))

    stored = json.loads(settings_file.read_text())["memory"]["vault"]
    assert result["vault"] == stored
    assert stored["enabled"] is True
    assert stored["max_recall_body_chars"] == 4096
    assert stored["vaults"][0]["root"] == str(vault_root)
    assert stored["vaults"][0]["mappings"][0]["index"] is True
    assert stored["vaults"][0]["mappings"][0]["secret_gate"] == "reject"
    assert settings_service.get_vault_config(canonicalize=False).enabled is True


def test_vault_whole_object_replaces_wholesale_and_preserves_unrelated(settings_file, tmp_path):
    vault_root = tmp_path / "vault"
    (vault_root / "CAO").mkdir(parents=True)
    settings_file.write_text(
        json.dumps(
            {
                "logging": {"level": "DEBUG"},
                "memory": {
                    "enabled": False,
                    "vault": {"enabled": False, "max_recall_body_chars": 1234, "vaults": []},
                },
            }
        )
    )

    settings_service.set_memory_setting("vault", _valid_vault_object(vault_root))

    stored = json.loads(settings_file.read_text())
    assert stored["logging"] == {"level": "DEBUG"}
    assert stored["memory"]["enabled"] is False
    # Wholesale replace: the old max_recall_body_chars does not survive.
    assert stored["memory"]["vault"]["max_recall_body_chars"] == 4096
    assert stored["memory"]["vault"]["enabled"] is True


@pytest.mark.parametrize(
    "bad",
    [
        "not-an-object",
        ["enabled"],
        None,
        True,
        {"enabled": True},
        {"enabled": False, "unknown_field": 1},
        {
            "enabled": True,
            "vaults": [
                {
                    "id": "primary",
                    "root": "/definitely/not/a/real/vault/path",
                    "managed_folder": "CAO",
                    "mappings": [
                        {
                            "folder": "CAO",
                            "scope": "agent",
                            "scope_id": "writer",
                            "writable": True,
                        }
                    ],
                }
            ],
        },
    ],
)
def test_vault_invalid_object_leaves_settings_unchanged(settings_file, bad):
    original = {"memory": {"enabled": False}}
    settings_file.write_text(json.dumps(original))

    with pytest.raises(ValueError):
        settings_service.set_memory_setting("vault", bad)

    assert json.loads(settings_file.read_text()) == original


def test_vault_whole_object_works_without_memory_section(settings_file, tmp_path):
    vault_root = tmp_path / "vault"
    (vault_root / "CAO").mkdir(parents=True)
    settings_file.write_text(json.dumps({"logging": {"level": "INFO"}}))

    settings_service.set_memory_setting("vault", _valid_vault_object(vault_root))

    stored = json.loads(settings_file.read_text())
    assert stored["logging"] == {"level": "INFO"}
    assert stored["memory"]["vault"]["enabled"] is True


def test_vault_whole_object_fails_closed_on_corrupt_settings(settings_file, tmp_path):
    vault_root = tmp_path / "vault"
    (vault_root / "CAO").mkdir(parents=True)
    settings_file.write_text("not valid json {{{")

    with pytest.raises(settings_service.SettingsUnreadableError):
        settings_service.set_memory_setting("vault", _valid_vault_object(vault_root))

    assert settings_file.read_text() == "not valid json {{{"


def test_vault_prefix_alone_does_not_trigger_vault_guidance(settings_file):
    with pytest.raises(ValueError, match="Unknown memory setting: vaulted"):
        settings_service.set_memory_setting("vaulted", True)


class TestSavePrivateAndSymlinkSafe:
    """settings.json is CAO-owned and may hold credentials: 0600, never via a symlink."""

    def _patched(self, tmp_path):
        home = tmp_path / "cao-home"
        settings = home / "settings.json"
        return (
            settings,
            patch("cli_agent_orchestrator.services.settings_service.SETTINGS_FILE", settings),
            patch("cli_agent_orchestrator.services.settings_service.CAO_HOME_DIR", home),
        )

    def test_save_creates_file_private(self, tmp_path):
        settings, p1, p2 = self._patched(tmp_path)
        with p1, p2:
            _save({"k": "v"})
        assert oct(settings.stat().st_mode & 0o777) == oct(0o600)

    def test_save_tightens_an_existing_world_readable_file(self, tmp_path):
        settings, p1, p2 = self._patched(tmp_path)
        settings.parent.mkdir(parents=True)
        settings.write_text("{}")
        settings.chmod(0o644)
        with p1, p2:
            _save({"k": "v"})
        assert oct(settings.stat().st_mode & 0o777) == oct(0o600)
        assert json.loads(settings.read_text()) == {"k": "v"}

    def test_save_does_not_follow_a_symlink(self, tmp_path):
        settings, p1, p2 = self._patched(tmp_path)
        settings.parent.mkdir(parents=True)
        victim = tmp_path / "victim.txt"
        victim.write_text("do not touch")
        settings.symlink_to(victim)
        with p1, p2:
            _save({"k": "v"})
        assert victim.read_text() == "do not touch"
        assert not settings.is_symlink()
        assert json.loads(settings.read_text()) == {"k": "v"}


# Every public writer, called with an argument that would persist something.
_WRITERS = [
    pytest.param(lambda: settings_service.set_agent_dirs({"kiro_cli": "/x"}), id="agent_dirs"),
    pytest.param(lambda: settings_service.set_disabled_agent_dirs([]), id="disabled_agent_dirs"),
    pytest.param(lambda: settings_service.set_extra_agent_dirs(["/x"]), id="extra_agent_dirs"),
    pytest.param(lambda: settings_service.set_extra_skill_dirs(["/x"]), id="extra_skill_dirs"),
    pytest.param(lambda: settings_service.set_memory_setting("enabled", True), id="memory"),
    pytest.param(
        lambda: settings_service.set_skill_projection_mode("copy"), id="skill_projection_mode"
    ),
    pytest.param(lambda: settings_service.set_session_label("cao-demo", "Run"), id="label"),
]


class TestWritersFailClosed:
    """GH #737: a write over a settings.json that exists but cannot be read or
    parsed used to persist ``_load()``'s ``{}`` fallback as the new truth,
    deleting every other setting while reporting success. Every writer now
    refuses and leaves the file byte-identical.
    """

    @pytest.mark.parametrize("write", _WRITERS)
    def test_unparseable_file_is_refused_and_preserved(self, settings_file, write):
        settings_file.write_text('{"agent_dirs": {"kiro_cli": "/keep"},}')  # trailing comma
        before = settings_file.read_bytes()
        with pytest.raises(settings_service.SettingsUnreadableError):
            write()
        assert settings_file.read_bytes() == before

    @pytest.mark.parametrize("write", _WRITERS)
    def test_undecodable_file_is_refused_and_preserved(self, settings_file, write):
        settings_file.write_bytes(b"\xff\xfe{}")
        before = settings_file.read_bytes()
        with pytest.raises(settings_service.SettingsUnreadableError):
            write()
        assert settings_file.read_bytes() == before

    @pytest.mark.parametrize("write", _WRITERS)
    def test_an_oserror_shaped_target_is_refused_cleanly(self, settings_file, write):
        """OSError-shaped unreadability (e.g. the path being a directory, or
        a permission fault) must translate to SettingsUnreadableError like
        UnicodeDecodeError does, not escape as a bare OSError traceback.
        ``locked_atomic_rewrite`` pre-reads the target before ``_mutate``'s
        own strict load ever runs."""
        settings_file.mkdir()
        with pytest.raises(settings_service.SettingsUnreadableError):
            write()
        assert settings_file.is_dir()

    @pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file permissions")
    @pytest.mark.parametrize("write", _WRITERS)
    def test_a_permission_denied_file_is_refused_and_preserved(self, settings_file, write):
        """EACCES on settings.json itself: ``locked_atomic_rewrite`` pre-reads
        the target before ``compute`` runs, so the PermissionError surfaces
        there and must be mapped like EISDIR and undecodable bytes, not escape
        as a raw traceback (gutosantos82 / plauzy, #724 review)."""
        settings_file.write_text('{"keep": 1}')
        settings_file.chmod(0o000)
        try:
            with pytest.raises(settings_service.SettingsUnreadableError):
                write()
        finally:
            settings_file.chmod(0o600)
        assert settings_file.read_text() == '{"keep": 1}'

    @pytest.mark.parametrize("write", _WRITERS)
    def test_an_absent_file_is_still_created(self, settings_file, write):
        """ "Absent" stays distinct from "unreadable": defaults are the right
        answer for a file nobody has written yet, so first-run writes work."""
        assert not settings_file.exists()
        write()
        assert isinstance(json.loads(settings_file.read_text()), dict)

    @pytest.mark.parametrize("write", _WRITERS)
    def test_a_readable_file_keeps_its_other_sections(self, settings_file, write):
        """The guard must not cost the happy path, and the write must still be
        a read-modify-write rather than a replace."""
        settings_file.write_text(json.dumps({"terminal": {"backend": "tmux"}}))
        write()
        assert json.loads(settings_file.read_text())["terminal"] == {"backend": "tmux"}

    def test_a_json_scalar_is_refused_too(self, settings_file):
        """Valid JSON that is not an object parsed fine and was then ignored,
        so the write replaced it. Unknown content is unknown content."""
        settings_file.write_text("[1, 2, 3]")
        with pytest.raises(settings_service.SettingsUnreadableError):
            settings_service.set_memory_setting("enabled", True)
        assert settings_file.read_text() == "[1, 2, 3]"

    def test_the_reporters_file_loses_nothing(self, settings_file):
        """The exact file from the issue: 216 bytes in, 42 bytes out."""
        settings_file.write_text(
            "{\n"
            '  "terminal": {"backend": "tmux", "herdr_session": "cao"},\n'
            '  "logging": {"level": "DEBUG"},\n'
            '  "agents": {"extra_dirs": ["/important-agent-store"]},\n'
            '  "memory": {"enabled": true, "flush_threshold": 0.5,}\n'
            "}\n"
        )
        before = settings_file.read_bytes()
        with pytest.raises(settings_service.SettingsUnreadableError):
            settings_service.set_memory_setting("enabled", True)
        assert settings_file.read_bytes() == before

    def test_an_invalid_value_is_rejected_without_touching_the_file(self, settings_file):
        """Validation runs before the lock is taken, so a rejected value never
        creates settings.json nor waits on another writer."""
        settings_file.write_text(json.dumps({"memory": {"enabled": True}}))
        before = settings_file.stat().st_ino
        with pytest.raises(ValueError):
            settings_service.set_memory_setting("flush_threshold", 5.0)
        assert settings_file.stat().st_ino == before
        assert json.loads(settings_file.read_text()) == {"memory": {"enabled": True}}

    def test_a_write_keeps_the_file_private(self, settings_file):
        """The locked rewrite publishes at 0600 like ``_save`` does (#913):
        a new settings.json must not land at the umask default."""
        settings_service.set_memory_setting("enabled", True)
        assert oct(settings_file.stat().st_mode & 0o777) == oct(0o600)

    def test_concurrent_writers_do_not_lose_each_others_sections(self, settings_file):
        """Load and save used to be two separate lock acquisitions, so two
        writers that both read before either saved each published their own
        view and the later one won whole."""
        settings_file.write_text(json.dumps({}))
        errors = []

        def writer(fn):
            try:
                fn()
            except BaseException as e:  # pragma: no cover - surfaced by the assert
                errors.append(e)

        threads = [
            threading.Thread(
                target=writer, args=(lambda: settings_service.set_extra_agent_dirs(["/a"]),)
            ),
            threading.Thread(
                target=writer, args=(lambda: settings_service.set_extra_skill_dirs(["/b"]),)
            ),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert errors == []
        data = json.loads(settings_file.read_text())
        assert data["extra_agent_dirs"] == ["/a"]
        assert data["extra_skill_dirs"] == ["/b"]


class TestSessionLabels:
    """Per-session display aliases: trimmed, capped, cleared by a blank label."""

    def test_empty_when_unset(self, settings_file):
        assert settings_service.get_session_labels() == {}

    def test_set_trims_and_persists(self, settings_file):
        labels = settings_service.set_session_label("cao-demo", "  Nightly triage  ")
        assert labels == {"cao-demo": "Nightly triage"}
        assert settings_service.get_session_labels() == {"cao-demo": "Nightly triage"}
        assert json.loads(settings_file.read_text())["session_labels"] == {
            "cao-demo": "Nightly triage"
        }

    def test_blank_label_clears(self, settings_file):
        settings_service.set_session_label("cao-demo", "x")
        assert settings_service.set_session_label("cao-demo", "   ") == {}
        assert settings_service.get_session_labels() == {}

    def test_clearing_an_unknown_session_is_a_no_op(self, settings_file):
        assert settings_service.set_session_label("cao-nope", "") == {}
        # ...including on disk: teardown clears unconditionally, and that must
        # not create or rewrite settings.json on every session delete.
        assert not settings_file.exists()

    def test_clearing_over_an_unparseable_settings_file_is_refused_and_preserved(
        self, settings_file
    ):
        """A clear is a write like any other: over a file that exists but does
        not parse it must neither rewrite the file (#737) nor pretend to have
        succeeded. The service raises; ``delete_session`` is the one caller
        that downgrades this to a warning (haofeif, #724 review, P3)."""
        settings_file.write_text('{"terminal": {"backend": "tmux"},}')  # trailing comma
        before = settings_file.read_bytes()
        with pytest.raises(settings_service.SettingsUnreadableError):
            settings_service.set_session_label("cao-gone", "")
        assert settings_file.read_bytes() == before

    def test_resetting_the_same_label_does_not_rewrite(self, settings_file):
        """The no-op guard must actually skip the write, not merely produce the
        same bytes. Every publish goes through a temp file and ``os.replace``,
        so a write that did happen shows up as a new inode."""
        settings_service.set_session_label("cao-demo", "Run")
        before = settings_file.stat().st_ino
        assert settings_service.set_session_label("cao-demo", "Run") == {"cao-demo": "Run"}
        assert settings_file.stat().st_ino == before, "a no-op label reset rewrote the file"
        assert json.loads(settings_file.read_text())["session_labels"] == {"cao-demo": "Run"}

    def test_control_characters_are_rejected_before_the_lock(self, settings_file):
        """Escapes and line breaks would be echoed verbatim into every listing
        (plauzy, #724 review). Refused as a ValueError like every other bad
        input, and nothing is written."""
        with pytest.raises(ValueError, match="printable"):
            settings_service.set_session_label("cao-demo", "ok\x1b[2J\nrm -rf /")
        with pytest.raises(ValueError, match="printable"):
            settings_service.set_session_label("cao-demo", "two\nlines")
        assert not settings_file.exists()
        # Ordinary punctuation and non-ASCII letters are fine.
        assert settings_service.set_session_label("cao-demo", "Nightly triage: étape 2 (ok)") == {
            "cao-demo": "Nightly triage: étape 2 (ok)"
        }

    def test_label_is_capped(self, settings_file):
        long = "x" * (settings_service.SESSION_LABEL_MAX_LENGTH + 20)
        labels = settings_service.set_session_label("cao-demo", long)
        assert len(labels["cao-demo"]) == settings_service.SESSION_LABEL_MAX_LENGTH

    def test_other_settings_survive(self, settings_file):
        settings_file.write_text(json.dumps({"agent_dirs": {"kiro_cli": "/x"}}))
        settings_service.set_session_label("cao-demo", "Run")
        data = json.loads(settings_file.read_text())
        assert data["agent_dirs"] == {"kiro_cli": "/x"}
        assert data["session_labels"] == {"cao-demo": "Run"}

    def test_corrupt_labels_value_is_treated_as_empty(self, settings_file):
        settings_file.write_text(json.dumps({"session_labels": ["not", "a", "dict"]}))
        assert settings_service.get_session_labels() == {}
        assert settings_service.set_session_label("cao-demo", "Run") == {"cao-demo": "Run"}


class TestWritesAreSerializedAndAtomic:
    def test_publish_replaces_the_file_rather_than_truncating_it(self, settings_file):
        """A reader that opens the file mid-write must see the old content or
        the new, never a partial one: the publish is a temp file plus
        ``os.replace``, which shows up as a fresh inode."""
        settings_service.set_session_label("cao-demo", "One")
        before = settings_file.stat().st_ino
        settings_service.set_session_label("cao-demo", "Two")
        assert settings_file.stat().st_ino != before

    def test_concurrent_writers_do_not_lose_each_others_update(self, settings_file):
        """Two writers that both load before either saves would each publish
        their own view and the later one would win whole. The read-modify-write
        holds an inter-process lock for its whole span, so the second writer
        cannot even load until the first has published: pinned by parking the
        first writer inside its load and checking the second is still waiting.
        """
        settings_file.write_text(json.dumps({"agent_dirs": {"kiro_cli": "/keep"}}))
        first_is_inside = threading.Event()
        release_first = threading.Event()
        real_load = settings_service._load_or_raise
        entered = []

        def parked_load():
            data = real_load()
            if not entered:
                entered.append(True)
                first_is_inside.set()
                assert release_first.wait(5), "test harness never released the first writer"
            return data

        first = threading.Thread(target=settings_service.set_session_label, args=("cao-a", "A"))
        second = threading.Thread(target=settings_service.set_session_label, args=("cao-b", "B"))
        with patch.object(settings_service, "_load_or_raise", parked_load):
            first.start()
            assert first_is_inside.wait(5)
            second.start()
            second.join(0.5)
            assert second.is_alive(), "the second writer got in while the first held the lock"
            release_first.set()
            first.join(5)
            second.join(5)
        assert not first.is_alive() and not second.is_alive()

        data = json.loads(settings_file.read_text())
        assert data["session_labels"] == {"cao-a": "A", "cao-b": "B"}
        assert data["agent_dirs"] == {"kiro_cli": "/keep"}


@pytest.mark.parametrize(
    "saved,env,expected",
    [
        (None, None, True),
        (False, None, False),
        (True, "false", False),
        (False, "true", True),
        (False, "", False),
    ],
)
def test_explain_enabled_precedence(settings_file, monkeypatch, saved, env, expected):
    if saved is not None:
        settings_file.write_text(json.dumps({"memory": {"explain_enabled": saved}}))
    if env is None:
        monkeypatch.delenv("CAO_MEMORY_EXPLAIN_ENABLED", raising=False)
    else:
        monkeypatch.setenv("CAO_MEMORY_EXPLAIN_ENABLED", env)
    assert settings_service.is_memory_explain_enabled() is expected


def test_explain_enabled_read_error_keeps_default(monkeypatch):
    def broken():
        raise OSError("unavailable")

    monkeypatch.setattr(settings_service, "get_memory_settings", broken)
    assert settings_service.is_memory_explain_enabled() is True


def test_explain_setting_rejects_non_bool():
    with pytest.raises(ValueError, match="must be a bool"):
        settings_service.set_memory_setting("explain_enabled", "false")


class TestKiroV3AllowUnverifiedVersions:
    """The operator-only ``kiro.v3_allow_unverified_versions`` opt-in (#1167, provisional)."""

    @pytest.mark.parametrize(
        ("content", "expected"),
        [
            (None, False),
            ({}, False),
            ({"kiro": {}}, False),
            ({"kiro": {"v3_allow_unverified_versions": False}}, False),
            ({"kiro": {"v3_allow_unverified_versions": "true"}}, False),
            ({"kiro": {"v3_allow_unverified_versions": 1}}, False),
            ({"kiro": ["v3_allow_unverified_versions"]}, False),
            ({"v3_allow_unverified_versions": True}, False),
            ({"kiro": {"v3_allow_unverified_versions": True}}, True),
        ],
    )
    def test_only_json_true_in_the_kiro_block_opts_in(self, settings_file, content, expected):
        if content is not None:
            settings_file.write_text(json.dumps(content))
        assert settings_service.kiro_v3_allow_unverified_versions() is expected

    def test_an_unreadable_settings_file_reads_as_off(self, settings_file):
        settings_file.write_text("{not json")
        assert settings_service.kiro_v3_allow_unverified_versions() is False

    def test_no_environment_variable_opts_in(self, settings_file, monkeypatch):
        monkeypatch.setenv("CAO_KIRO_V3_ALLOW_UNVERIFIED_VERSIONS", "true")
        assert settings_service.kiro_v3_allow_unverified_versions() is False
