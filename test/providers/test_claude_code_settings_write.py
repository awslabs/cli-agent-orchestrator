"""When CAO writes ``~/.claude/settings.json`` for a Claude Code launch (#1781).

CAO sets ``skipDangerousModePermissionPrompt: true`` there so that Claude Code does
not show its warning for ``--dangerously-skip-permissions``. These tests run the
provider's own ``initialize()`` with a throwaway ``HOME``; only the terminal and the
startup waits are faked. They pin three things:

* the file is touched only when the command CAO runs contains the flag;
* a key the user already set, ``false`` included, is left alone;
* a file CAO cannot read, parse or use as an object is never written.

Nothing here reads or writes the real ``~/.claude/settings.json``.
"""

import asyncio
import builtins
import json
import logging
import os
import shlex
import stat
from pathlib import Path
from test.providers.claude_bypass_dialog import ASKS_FOR_BYPASS, frames
from test.providers.claude_ready_screen import READY_SCREEN
from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError

from cli_agent_orchestrator.models.agent_profile import AgentProfile
from cli_agent_orchestrator.providers.claude_code import ClaudeCodeProvider, ProviderError

_CC = "cli_agent_orchestrator.providers.claude_code"
_KEY = "skipDangerousModePermissionPrompt"
BYPASS_PERMISSIONS_FLAG = "--dangerously-skip-permissions"
_FIXTURES = Path(__file__).parent / "fixtures"
_IS_ROOT = getattr(os, "geteuid", lambda: -1)() == 0

# A recognisable value that must never show up in a log line.
_SECRET = "SENTINEL-do-not-log-me"


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    """A throwaway HOME with an empty ``.claude`` directory."""
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".claude").mkdir()
    return tmp_path


def _settings(home: Path) -> Path:
    return home / ".claude" / "settings.json"


def _put(home: Path, content: str | bytes, mode: int = 0o640) -> Path:
    path = _settings(home)
    if isinstance(content, str):
        path.write_text(content)
    else:
        path.write_bytes(content)
    path.chmod(mode)
    return path


class _Launch:
    """What ``initialize()`` did: the command it sent, and the result."""

    def __init__(self, command: str, result: bool):
        self.command = command
        self.result = result

    @property
    def args(self) -> list[str]:
        return shlex.split(self.command)


def _run_initialize(
    *,
    profile: AgentProfile | None = None,
    allowed_tools: list[str] | None = None,
    root: bool = False,
    terminal_id: str = "t1781",
) -> _Launch:
    """Run one launch with a pane that immediately confirms socket support.

    :param profile: Agent settings for this launch.
    :param allowed_tools: Launch tool grants.
    :param root: Simulate a root user.
    :param terminal_id: Terminal identifier.
    :returns: The command after the version probe and the initialization result.
    """
    backend = MagicMock()
    backend.get_history.return_value = "CAO_CONTEXT_12345678 2.1.358"
    provider = ClaudeCodeProvider(
        terminal_id, "sess", "win", "agent-x" if profile else None, allowed_tools=allowed_tools
    )
    euid = (lambda: 0) if root else (lambda: 1000)
    with (
        patch("cli_agent_orchestrator.backends.registry._backend", backend),
        patch(f"{_CC}.uuid4", return_value=MagicMock(hex="12345678")),
        patch(f"{_CC}.wait_for_shell", return_value=True),
        patch(f"{_CC}.wait_until_status", return_value=True),
        patch.object(ClaudeCodeProvider, "_handle_startup_prompts"),
        patch.object(ClaudeCodeProvider, "wait_until_input_ready"),
        patch(f"{_CC}.agent_profiles.load_agent_profile", return_value=profile),
        patch(f"{_CC}.os.geteuid", euid, create=True),
    ):
        result = asyncio.run(provider.initialize())
    sent = [c.args[2] for c in backend.send_keys.call_args_list if "CAO_CONTEXT_" not in c.args[2]]
    assert len(sent) == 1, "the launch command must be sent exactly once"
    return _Launch(sent[0], result)


def _profile(**extra) -> AgentProfile:
    return AgentProfile(name="agent-x", description="d", **extra)


def _warnings(caplog) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.WARNING and r.name == _CC and "settings.json" in r.getMessage()
    ]


# ---------------------------------------------------------------------------
# 1. The file is written only for a launch that carries the flag
# ---------------------------------------------------------------------------


class TestWrittenOnlyForTheBypassFlag:
    @pytest.mark.parametrize("mode", ["default", "plan", "acceptEdits"])
    def test_a_permission_mode_never_touches_an_existing_file(self, home, mode):
        before = '{"theme": "dark"}'
        path = _put(home, before)
        mtime = path.stat().st_mtime_ns

        launch = _run_initialize(profile=_profile(permissionMode=mode))

        assert launch.result is True
        assert launch.args[launch.args.index("claude") + 1 :][:2] == ["--permission-mode", mode]
        assert BYPASS_PERMISSIONS_FLAG not in launch.args
        assert path.read_text() == before
        assert path.stat().st_mtime_ns == mtime

    def test_a_permission_mode_does_not_create_the_file(self, home):
        launch = _run_initialize(profile=_profile(permissionMode="plan"))

        assert launch.result is True
        assert not _settings(home).exists()

    def test_a_permission_mode_does_not_create_the_directory_either(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))  # no .claude at all

        _run_initialize(profile=_profile(permissionMode="default"))

        assert not (tmp_path / ".claude").exists()

    def test_a_root_launch_with_all_tools_never_touches_the_file(self, home):
        before = '{"theme": "dark"}'
        path = _put(home, before)

        launch = _run_initialize(allowed_tools=["*"], root=True)

        assert BYPASS_PERMISSIONS_FLAG not in launch.args
        assert path.read_text() == before

    def test_a_root_launch_with_all_tools_does_not_create_the_file(self, home):
        _run_initialize(allowed_tools=["*"], root=True)

        assert not _settings(home).exists()

    def test_a_root_launch_with_restricted_tools_still_carries_the_flag_and_writes(self, home):
        # Only root with "*" drops the flag (the builder's rule); restricted tools keep it.
        launch = _run_initialize(allowed_tools=["fs_read"], root=True)

        assert BYPASS_PERMISSIONS_FLAG in launch.args
        assert json.loads(_settings(home).read_text()) == {_KEY: True}

    def test_the_bypass_launch_with_no_file_creates_it_with_the_key_and_mode_0600(self, home):
        launch = _run_initialize()

        assert BYPASS_PERMISSIONS_FLAG in launch.args
        assert json.loads(_settings(home).read_text()) == {_KEY: True}
        assert stat.S_IMODE(_settings(home).stat().st_mode) == 0o600
        assert list((home / ".claude").glob("*.tmp.*")) == []

    def test_the_bypass_launch_creates_a_missing_directory(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))  # no .claude yet

        _run_initialize()

        assert json.loads((tmp_path / ".claude" / "settings.json").read_text()) == {_KEY: True}

    def test_the_bypass_launch_adds_the_missing_key_and_keeps_everything_else(self, home):
        other = {"env": {"EXAMPLE": "1"}, "theme": "dark", "permissions": {"allow": ["Read"]}}
        path = _put(home, json.dumps(other), mode=0o640)

        _run_initialize()

        assert json.loads(path.read_text()) == {**other, _KEY: True}
        assert stat.S_IMODE(path.stat().st_mode) == 0o640

    def test_a_profile_without_a_permission_mode_is_a_bypass_launch(self, home):
        launch = _run_initialize(profile=_profile())

        assert BYPASS_PERMISSIONS_FLAG in launch.args
        assert json.loads(_settings(home).read_text()) == {_KEY: True}

    def test_a_key_that_is_already_true_is_not_written_again(self, home):
        path = _put(home, '{"theme":"dark", "skipDangerousModePermissionPrompt": true}')
        before = path.read_bytes()
        mtime = path.stat().st_mtime_ns

        with patch(f"{_CC}.os.replace", wraps=os.replace) as replace:
            _run_initialize()

        replace.assert_not_called()
        assert path.read_bytes() == before
        assert path.stat().st_mtime_ns == mtime


# ---------------------------------------------------------------------------
# 2. An explicit false stays false, and the startup handler answers the dialog
# ---------------------------------------------------------------------------


class TestAnExplicitFalseStaysFalse:
    def test_the_bypass_launch_leaves_false_alone(self, home):
        path = _put(home, '{"skipDangerousModePermissionPrompt": false}')
        before = path.read_bytes()
        mtime = path.stat().st_mtime_ns

        launch = _run_initialize()

        assert BYPASS_PERMISSIONS_FLAG in launch.args
        assert launch.result is True
        assert path.read_bytes() == before
        assert path.stat().st_mtime_ns == mtime

    def test_false_next_to_other_keys_is_left_alone(self, home):
        before = '{"theme": "dark", "skipDangerousModePermissionPrompt": false}'
        path = _put(home, before)

        _run_initialize()

        assert path.read_text() == before

    @pytest.mark.asyncio
    async def test_the_startup_handler_answers_the_recorded_dialog(self):
        """The dialog Claude Code 2.1.352 draws for ``--dangerously-skip-permissions``
        when the key is ``false`` (recorded from the real CLI), answered as before."""
        dialog = (_FIXTURES / "claude_code_1781_bypass_dialog.txt").read_text()
        assert "Yes, I accept" in dialog and "No, exit" in dialog
        backend = MagicMock()
        backend.get_history.side_effect = frames(dialog, READY_SCREEN)

        provider = ClaudeCodeProvider("t1781", "sess", "win")
        with patch("cli_agent_orchestrator.backends.registry._backend", backend):
            await provider._handle_startup_prompts(
                idle_gap=5.0, outer_timeout=30.0, command=ASKS_FOR_BYPASS
            )

        # The cursor starts on "No, exit": Down to "Yes, I accept", then Enter.
        assert [c.args[2] for c in backend.send_special_key.call_args_list] == ["Down", "Enter"]


# ---------------------------------------------------------------------------
# 3. A file that cannot be read, parsed or used is never written
# ---------------------------------------------------------------------------

_NOT_AN_OBJECT = ["[]", '["a", 1]', "null", "true", "7", '"text"']


class TestAFileItCannotUseIsNeverWritten:
    def test_the_trailing_comma_from_the_issue_is_kept_byte_for_byte(self, home, caplog):
        before = '{"env": {"EXAMPLE": "1"}, "theme": "dark",}'
        path = _put(home, before)

        with caplog.at_level(logging.WARNING, logger=_CC):
            launch = _run_initialize()

        assert launch.result is True, "the launch goes on"
        assert path.read_text() == before
        assert len(_warnings(caplog)) == 1

    @pytest.mark.parametrize("content", ["", "   \n", "{", "not json", '{"a": }', "\ufeff{}"])
    def test_text_that_is_not_json_is_left_alone(self, home, caplog, content):
        path = _put(home, content)

        with caplog.at_level(logging.WARNING, logger=_CC):
            launch = _run_initialize()

        assert launch.result is True
        assert path.read_text() == content
        assert len(_warnings(caplog)) == 1

    def test_bytes_that_are_not_text_are_left_alone(self, home, caplog):
        blob = b"\xff\xfe\x00{\x80\x81"
        path = _put(home, blob)

        with caplog.at_level(logging.WARNING, logger=_CC):
            launch = _run_initialize()

        assert launch.result is True
        assert path.read_bytes() == blob
        assert len(_warnings(caplog)) == 1

    @pytest.mark.parametrize("content", _NOT_AN_OBJECT)
    def test_json_that_is_not_an_object_is_left_alone(self, home, caplog, content):
        path = _put(home, content)

        with caplog.at_level(logging.WARNING, logger=_CC):
            launch = _run_initialize()

        assert launch.result is True
        assert path.read_text() == content
        assert len(_warnings(caplog)) == 1

    def test_nesting_deeper_than_the_parser_allows_is_left_alone(self, home, caplog):
        content = "[" * 200_000 + "]" * 200_000
        path = _put(home, content)

        with caplog.at_level(logging.WARNING, logger=_CC):
            launch = _run_initialize()

        assert launch.result is True
        assert path.read_text() == content
        assert len(_warnings(caplog)) == 1

    @pytest.mark.skipif(_IS_ROOT, reason="root can read a file whatever its mode")
    def test_a_file_without_read_permission_is_left_alone(self, home, caplog):
        path = _put(home, '{"theme": "dark"}', mode=0o000)

        with caplog.at_level(logging.WARNING, logger=_CC):
            launch = _run_initialize()

        path.chmod(0o600)  # so the test can look
        assert launch.result is True
        assert path.read_text() == '{"theme": "dark"}'
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert len(_warnings(caplog)) == 1

    @pytest.mark.skipif(_IS_ROOT, reason="root can write a file whatever its mode")
    def test_a_read_only_file_is_left_alone(self, home, caplog):
        before = b'{"theme": "dark"}'
        path = _put(home, before, mode=0o444)

        with caplog.at_level(logging.WARNING, logger=_CC):
            launch = _run_initialize()

        assert launch.result is True
        assert path.read_bytes() == before
        assert stat.S_IMODE(path.stat().st_mode) == 0o444
        assert list((home / ".claude").glob("*.tmp.*")) == []
        warnings = _warnings(caplog)
        assert len(warnings) == 1
        assert "read-only" in warnings[0]

    def test_a_file_with_no_write_bit_is_read_only_even_when_access_says_writable(
        self, home, caplog
    ):
        # As root, os.access(W_OK) is True for a 0444 file. The mode bits decide as well.
        before = b'{"theme": "dark"}'
        path = _put(home, before, mode=0o444)

        with (
            patch(f"{_CC}.os.access", return_value=True),
            caplog.at_level(logging.WARNING, logger=_CC),
        ):
            launch = _run_initialize()

        assert launch.result is True
        assert path.read_bytes() == before
        assert stat.S_IMODE(path.stat().st_mode) == 0o444
        warnings = _warnings(caplog)
        assert len(warnings) == 1
        assert "read-only" in warnings[0]

    @pytest.mark.skipif(_IS_ROOT, reason="root can write a file whatever its mode")
    def test_a_read_only_file_that_already_has_the_key_is_silent(self, home, caplog):
        path = _put(home, b'{"skipDangerousModePermissionPrompt": false}', mode=0o444)

        with caplog.at_level(logging.WARNING, logger=_CC):
            _run_initialize()

        assert path.read_bytes() == b'{"skipDangerousModePermissionPrompt": false}'
        assert _warnings(caplog) == []

    def test_a_directory_where_the_file_should_be_is_left_alone(self, home, caplog):
        _settings(home).mkdir()

        with caplog.at_level(logging.WARNING, logger=_CC):
            launch = _run_initialize()

        assert launch.result is True
        assert _settings(home).is_dir()
        assert len(_warnings(caplog)) == 1

    def test_a_file_where_the_directory_should_be_is_left_alone(
        self, tmp_path, monkeypatch, caplog
    ):
        monkeypatch.setenv("HOME", str(tmp_path))
        (tmp_path / ".claude").write_text("not a directory")

        with caplog.at_level(logging.WARNING, logger=_CC):
            launch = _run_initialize()

        assert launch.result is True
        assert (tmp_path / ".claude").read_text() == "not a directory"
        assert len(_warnings(caplog)) == 1

    def test_the_warning_never_carries_the_files_content(self, home, caplog):
        for content in (
            f'{{"env": {{"TOKEN": "{_SECRET}"}},}}',  # a syntax error
            f'["{_SECRET}"]',  # not an object
        ):
            caplog.clear()
            _put(home, content)

            with caplog.at_level(logging.WARNING, logger=_CC):
                _run_initialize()

            assert len(_warnings(caplog)) == 1
            assert _SECRET not in caplog.text


# ---------------------------------------------------------------------------
# 3b. Numbers that Python's json reads but cannot write back as JSON
# ---------------------------------------------------------------------------

# Python's json.load accepts these three words, which are not JSON, and a JSON
# file that Claude Code reads fine can still hold a number Python parses to inf.
_NON_JSON_WORDS = [
    '{"a": NaN}',
    '{"a": Infinity}',
    '{"a": -Infinity}',
    '{"env": {"x": 1}, "list": [1, {"deep": NaN}]}',
    '{"env": {"x": 1}, "list": [1, {"deep": Infinity}]}',
    '{"env": {"x": 1}, "list": [1, {"deep": -Infinity}]}',
]
_OVERFLOWING_NUMBERS = [
    '{"a": 1e400}',
    '{"a": -1e400}',
    '{"a": 1E+999}',
    '{"env": {"x": 1}, "list": [1, {"deep": 1e400}]}',
    # A valid integer past Python's 4300-digit limit: json.load raises ValueError
    # for it, but Claude Code reads it, so it is the same case as 1e400.
    '{"a": ' + "9" * 5000 + "}",
    '{"env": {"x": 1}, "list": [1, {"deep": -' + "9" * 5000 + "}]}",
]


class TestANumberJsonCannotWriteIsNeverRewritten:
    @pytest.mark.parametrize("content", _NON_JSON_WORDS)
    def test_the_words_nan_and_infinity_are_not_json_and_the_file_is_left_alone(
        self, home, caplog, content
    ):
        path = _put(home, content)

        with caplog.at_level(logging.WARNING, logger=_CC):
            launch = _run_initialize()

        assert launch.result is True, "the launch goes on"
        assert path.read_text() == content
        (warning,) = _warnings(caplog)
        assert "not valid JSON" in warning
        # Claude Code rejects these words too, so it shows its own settings error.
        assert "shows its own settings error" in warning

    @pytest.mark.parametrize("content", _OVERFLOWING_NUMBERS)
    def test_a_valid_number_that_overflows_is_left_alone_and_is_not_written_as_infinity(
        self, home, caplog, content
    ):
        path = _put(home, content)

        with caplog.at_level(logging.WARNING, logger=_CC):
            launch = _run_initialize()

        assert launch.result is True, "the launch goes on"
        assert path.read_text() == content
        assert [p.name for p in path.parent.iterdir()] == ["settings.json"], "no tmp file left"
        (warning,) = _warnings(caplog)
        assert "number" in warning
        # Claude Code reads this file fine, so it shows no settings error and the
        # bypass dialog is the only consequence, which the startup handler answers.
        assert "shows its own settings error" not in warning
        assert "CAO answers it" in warning

    def test_an_overflowing_number_in_a_file_that_already_has_the_key_is_silent(self, home, caplog):
        content = '{"skipDangerousModePermissionPrompt": false, "a": 1e400}'
        path = _put(home, content)

        with caplog.at_level(logging.WARNING, logger=_CC):
            _run_initialize()

        assert path.read_text() == content
        assert _warnings(caplog) == []

    def test_the_warning_never_carries_the_files_content(self, home, caplog):
        for content in (
            f'{{"env": {{"TOKEN": "{_SECRET}"}}, "a": NaN}}',
            f'{{"env": {{"TOKEN": "{_SECRET}"}}, "a": 1e400}}',
        ):
            caplog.clear()
            _put(home, content)

            with caplog.at_level(logging.WARNING, logger=_CC):
                _run_initialize()

            assert len(_warnings(caplog)) == 1
            assert _SECRET not in caplog.text

    def test_a_huge_integer_in_a_file_that_already_has_the_key_is_silent(self, home, caplog):
        content = '{"skipDangerousModePermissionPrompt": false, "a": ' + "9" * 5000 + "}"
        path = _put(home, content)

        with caplog.at_level(logging.WARNING, logger=_CC):
            _run_initialize()

        assert path.read_text() == content
        assert _warnings(caplog) == []

    def test_an_integer_at_the_digit_limit_still_round_trips(self, home):
        before = '{"a": ' + "9" * 4300 + "}"
        path = _put(home, before)

        launch = _run_initialize()

        assert launch.result is True
        after = json.loads(path.read_text())
        assert after.pop(_KEY) is True
        assert after == {"a": int("9" * 4300)}

    def test_large_but_finite_numbers_still_round_trip(self, home):
        before = (
            '{"big": 1e308, "small": -1e308, "tiny": 5e-324, '
            '"wide": 123456789012345678901234567890, "list": [1.5e300]}'
        )
        path = _put(home, before)

        launch = _run_initialize()

        assert launch.result is True
        after = json.loads(path.read_text())
        assert after.pop(_KEY) is True
        assert after == json.loads(before)
        assert after["wide"] == 123456789012345678901234567890
        assert after["big"] == 1e308
        assert "Infinity" not in path.read_text() and "NaN" not in path.read_text()

    @pytest.mark.parametrize("bad", [float("inf"), float("-inf"), float("nan")])
    def test_a_profile_number_that_is_not_json_stops_the_mcp_config_write(
        self, home, tmp_path, bad
    ):
        """The ``--mcp-config`` file is written from the profile, where YAML ``.inf`` is a float.

        The error comes before CAO writes any file: neither the ``.mcp.json`` nor the
        system-prompt file is left behind.

        Since #1840, ``AgentProfile`` refuses such a number when it loads, so this
        builds a valid profile and puts the number in afterwards with ``model_copy``,
        which skips validation. The write-time guard stays tested on its own, as
        defense in depth for a profile that reaches the provider some other way (#1879).
        """
        profile = _profile(system_prompt="You are a careful agent.").model_copy(
            update={"mcpServers": {"srv": {"command": "x", "timeout": bad}}}
        )

        with patch(f"{_CC}.CAO_HOME_DIR", tmp_path / "cao"):
            with pytest.raises(ProviderError, match="mcpServers"):
                _run_initialize(profile=profile)
            tmp_dir = tmp_path / "cao" / "tmp"
            assert not list(tmp_dir.glob("*.mcp.json"))
            assert not list(tmp_dir.glob("*.prompt"))
            assert not list(tmp_dir.glob("t1781.*"))

    @pytest.mark.parametrize("bad", [float("inf"), float("-inf"), float("nan")])
    def test_the_profile_itself_refuses_a_number_that_is_not_json(self, bad):
        """The first line of defense (#1840): such a profile cannot be loaded at all."""
        with pytest.raises(ValidationError, match="mcpServers"):
            _profile(mcpServers={"srv": {"command": "x", "timeout": bad}})

    def test_a_profile_with_ordinary_numbers_still_writes_the_mcp_config(self, home, tmp_path):
        profile = _profile(mcpServers={"srv": {"command": "x", "timeout": 30, "ratio": 0.5}})

        with patch(f"{_CC}.CAO_HOME_DIR", tmp_path / "cao"):
            _run_initialize(profile=profile)

        (written,) = (tmp_path / "cao" / "tmp").glob("*.mcp.json")
        assert json.loads(written.read_text())["mcpServers"]["srv"]["timeout"] == 30


# ---------------------------------------------------------------------------
# 4. Kept behaviour: lock, atomic replace, modes, symlinks
# ---------------------------------------------------------------------------


class TestKeptBehaviour:
    def test_two_launches_at_once_write_once_and_keep_every_key(self, home):
        seed = {f"key{i}": f"value{i}" for i in range(6)}
        path = _put(home, json.dumps(seed), mode=0o600)

        async def both() -> None:
            backend = MagicMock()
            providers = [ClaudeCodeProvider(f"t{i}", "sess", "win") for i in range(2)]
            with (
                patch("cli_agent_orchestrator.backends.registry._backend", backend),
                patch(f"{_CC}.wait_for_shell", return_value=True),
                patch(f"{_CC}.wait_until_status", return_value=True),
                patch.object(ClaudeCodeProvider, "_handle_startup_prompts"),
                patch.object(ClaudeCodeProvider, "wait_until_input_ready"),
                patch(f"{_CC}.os.geteuid", lambda: 1000, create=True),
            ):
                assert await asyncio.gather(*(p.initialize() for p in providers)) == [True, True]

        with patch(f"{_CC}.os.replace", wraps=os.replace) as replace:
            asyncio.run(both())

        assert replace.call_count == 1, "the second launch finds the key and does not write"
        assert json.loads(path.read_text()) == {**seed, _KEY: True}
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert list((home / ".claude").glob("*.tmp.*")) == []

    def test_the_write_goes_through_a_tmp_file_and_os_replace(self, home):
        with patch(f"{_CC}.os.replace", wraps=os.replace) as replace:
            _run_initialize()

        replace.assert_called_once()
        assert ".json.tmp." in str(replace.call_args.args[0])
        assert replace.call_args.args[1] == _settings(home)

    def test_a_failed_write_leaves_no_tmp_file_and_the_launch_goes_on(self, home, caplog):
        path = _put(home, '{"theme": "dark"}')

        with (
            patch(f"{_CC}.os.replace", side_effect=OSError("disk full")),
            caplog.at_level(logging.WARNING, logger=_CC),
        ):
            launch = _run_initialize()

        assert launch.result is True
        assert path.read_text() == '{"theme": "dark"}'
        assert list((home / ".claude").glob("*.tmp.*")) == []
        assert len(_warnings(caplog)) == 1

    def test_an_error_that_is_not_an_os_error_still_propagates_and_cleans_up(self, home):
        _put(home, '{"theme": "dark"}')

        with (
            patch(f"{_CC}.os.replace", side_effect=RuntimeError("boom")),
            pytest.raises(RuntimeError),
        ):
            _run_initialize()

        assert list((home / ".claude").glob("*.tmp.*")) == []

    def test_a_symlinked_file_stays_a_link_and_its_target_is_updated(self, home, tmp_path):
        managed = tmp_path / "dotfiles"
        managed.mkdir()
        target = managed / "claude-settings.json"
        target.write_text('{"theme": "dark"}')
        target.chmod(0o640)
        _settings(home).symlink_to(target)

        _run_initialize()

        assert _settings(home).is_symlink()
        assert Path(os.readlink(_settings(home))) == target
        assert json.loads(target.read_text()) == {"theme": "dark", _KEY: True}
        assert stat.S_IMODE(target.stat().st_mode) == 0o640
        assert list(managed.glob("*.tmp.*")) == []
        assert list((home / ".claude").glob("*.tmp.*")) == []

    def test_a_symlink_to_a_missing_target_creates_the_target_and_keeps_the_link(
        self, home, tmp_path
    ):
        managed = tmp_path / "dotfiles"
        managed.mkdir()
        target = managed / "claude-settings.json"
        _settings(home).symlink_to(target)

        _run_initialize()

        assert _settings(home).is_symlink()
        assert json.loads(target.read_text()) == {_KEY: True}
        assert stat.S_IMODE(target.stat().st_mode) == 0o600

    def test_a_symlink_to_an_unparseable_target_is_left_alone(self, home, tmp_path, caplog):
        target = tmp_path / "claude-settings.json"
        target.write_text('{"theme": "dark",}')
        _settings(home).symlink_to(target)

        with caplog.at_level(logging.WARNING, logger=_CC):
            _run_initialize()

        assert _settings(home).is_symlink()
        assert target.read_text() == '{"theme": "dark",}'
        assert len(_warnings(caplog)) == 1

    @pytest.mark.skipif(_IS_ROOT, reason="root can write into a read-only directory")
    def test_a_symlink_into_a_read_only_directory_stays_and_the_launch_goes_on(
        self, home, tmp_path, caplog
    ):
        managed = tmp_path / "store"
        managed.mkdir()
        target = managed / "claude-settings.json"
        target.write_text('{"theme": "dark"}')
        _settings(home).symlink_to(target)
        managed.chmod(0o500)
        try:
            with caplog.at_level(logging.WARNING, logger=_CC):
                launch = _run_initialize()
        finally:
            managed.chmod(0o700)

        assert launch.result is True
        assert _settings(home).is_symlink()
        assert target.read_text() == '{"theme": "dark"}'
        assert len(_warnings(caplog)) == 1


# ---------------------------------------------------------------------------
# 4b. The file is UTF-8, whatever the default encoding is
# ---------------------------------------------------------------------------


@pytest.fixture
def latin1_default_encoding():
    """Make ``open()`` in the provider default to latin-1, as a non-UTF-8 locale would.

    Patches the default the module's ``open`` falls back to; the process locale is untouched.
    """

    def fake_open(file, mode="r", *args, **kwargs):
        if "b" not in mode and not args[1:2] and kwargs.get("encoding") is None:
            kwargs["encoding"] = "latin-1"
        return builtins.open(file, mode, *args, **kwargs)

    with patch(f"{_CC}.open", fake_open, create=True):
        yield


class TestTheFileIsUtf8:
    def test_a_non_ascii_value_survives_a_non_utf8_default_encoding(
        self, home, latin1_default_encoding
    ):
        value = "Zoë – 日本語 ✓"
        before = ('{"greeting": "%s", "theme": "dark"}' % value).encode("utf-8")
        path = _put(home, before)

        launch = _run_initialize()

        assert launch.result is True
        after = path.read_bytes()
        assert json.loads(after.decode("utf-8")) == {"greeting": value, "theme": "dark", _KEY: True}
        assert value.encode("utf-8") in after, "kept as UTF-8, not turned into escapes"

    def test_a_non_utf8_file_is_left_alone_not_decoded_with_the_default(
        self, home, caplog, latin1_default_encoding
    ):
        blob = b'{"name": "caf\xe9"}'  # latin-1 bytes: not valid UTF-8
        path = _put(home, blob)

        with caplog.at_level(logging.WARNING, logger=_CC):
            launch = _run_initialize()

        assert launch.result is True
        assert path.read_bytes() == blob
        assert len(_warnings(caplog)) == 1

    def test_a_value_utf8_cannot_encode_is_still_written_as_an_escape(self, home):
        # JSON allows a lone surrogate escape; it cannot be written as UTF-8 text.
        path = _put(home, b'{"odd": "\\ud800", "theme": "dark"}')

        launch = _run_initialize()

        assert launch.result is True
        assert json.loads(path.read_text()) == {"odd": "\ud800", "theme": "dark", _KEY: True}


# ---------------------------------------------------------------------------
# 5. The decision is read off the command that will run
# ---------------------------------------------------------------------------

_PROFILES = {
    "no-profile": None,
    "no-mode": _profile(),
    "default": _profile(permissionMode="default"),
    "plan": _profile(permissionMode="plan"),
    "bypassPermissions": _profile(permissionMode="bypassPermissions"),
    "model-only": _profile(model="haiku"),
}


class TestTheDecisionAgreesWithTheCommand:
    @pytest.mark.parametrize("tools", [None, ["*"], ["fs_read"], []], ids=repr)
    @pytest.mark.parametrize("root", [False, True], ids=["user", "root"])
    @pytest.mark.parametrize("name", sorted(_PROFILES))
    def test_the_decision_matches_the_flag_in_the_built_command(self, name, root, tools):
        profile = _PROFILES[name]
        provider = ClaudeCodeProvider("t1781", "sess", "win", "agent-x", allowed_tools=tools)
        euid = (lambda: 0) if root else (lambda: 1000)
        with patch(f"{_CC}.os.geteuid", euid, create=True):
            command = provider._build_claude_command(profile)

        carries_flag = BYPASS_PERMISSIONS_FLAG in shlex.split(command)
        assert ClaudeCodeProvider._command_bypasses_permissions(command) is carries_flag
        # And the rules the issue states, so the helper cannot agree with a wrong command.
        has_mode = profile is not None and bool(profile.permissionMode)
        expected = not has_mode and not (root and tools is not None and "*" in tools)
        assert carries_flag is expected

    def test_text_that_only_mentions_the_flag_does_not_count(self):
        name = f"helper {BYPASS_PERMISSIONS_FLAG} extra"
        provider = ClaudeCodeProvider("t1781", "sess", "win", name, allowed_tools=["*"])
        with patch(f"{_CC}.os.geteuid", lambda: 0, create=True):
            command = provider._build_claude_command(None)  # a root launch: no flag of its own

        assert name in shlex.split(command)  # the mention is there, as one argument
        assert ClaudeCodeProvider._command_bypasses_permissions(command) is False

    @pytest.mark.parametrize("command", ["", "claude", "echo '", "claude --dangerously-skip-perm"])
    def test_a_command_without_the_flag_or_that_cannot_be_split_is_not_a_bypass(self, command):
        assert ClaudeCodeProvider._command_bypasses_permissions(command) is False

    def test_the_bypass_flag_as_its_own_argument_is_a_bypass(self):
        command = f"unset X; claude {BYPASS_PERMISSIONS_FLAG} --model haiku"
        assert ClaudeCodeProvider._command_bypasses_permissions(command) is True
