"""Unit tests for cao-mcp-server command resolution."""

import logging
from pathlib import Path
from unittest.mock import patch

import pytest

from cli_agent_orchestrator.utils.mcp_resolution import (
    _PIPX_VALUE_OPTIONS,
    _UV_VALUE_OPTIONS,
    CAO_MCP_SERVER_MODULE,
    apply_cwd_shim,
    cao_server_env,
    forward_local_token_ref,
    is_bundled_cao_server,
    launches_bundled_cao_server,
    resolve_cao_mcp_command,
    resolve_mcp_server_config,
)

MOD = "cli_agent_orchestrator.utils.mcp_resolution"


class TestPassthrough:
    """Non-bundled commands are never rewritten."""

    def test_passthrough_for_non_cao_command(self):
        cmd, args = resolve_cao_mcp_command("uvx", ["--from", "pkg", "thing"])
        assert cmd == "uvx"
        assert args == ["--from", "pkg", "thing"]

    def test_passthrough_with_nonempty_args_returns_copy(self):
        """Passthrough must copy the args list, not alias the caller's."""
        original = ["--from", "pkg"]
        _, args = resolve_cao_mcp_command("uvx", original)
        assert args == original
        args.append("mutated")
        assert original == ["--from", "pkg"]


class TestSiblingScript:
    """_sibling_script finds the console script next to sys.executable."""

    def test_returns_path_when_script_exists(self, tmp_path):
        from cli_agent_orchestrator.utils.mcp_resolution import (
            _SCRIPT_FILENAME,
            _sibling_script,
        )

        fake_python = tmp_path / "python3"
        fake_python.touch()
        (tmp_path / _SCRIPT_FILENAME).touch()
        with patch(f"{MOD}.sys") as mock_sys:
            mock_sys.executable = str(fake_python)
            assert _sibling_script() == str(tmp_path / _SCRIPT_FILENAME)

    def test_returns_empty_when_script_missing(self, tmp_path):
        from cli_agent_orchestrator.utils.mcp_resolution import _sibling_script

        fake_python = tmp_path / "python3"
        fake_python.touch()
        with patch(f"{MOD}.sys") as mock_sys:
            mock_sys.executable = str(fake_python)
            assert _sibling_script() == ""

    def test_returns_empty_for_empty_sys_executable(self):
        from cli_agent_orchestrator.utils.mcp_resolution import _sibling_script

        with patch(f"{MOD}.sys") as mock_sys:
            mock_sys.executable = ""
            assert _sibling_script() == ""


class TestArgsPreservation:
    """Caller-supplied args survive resolution in every tier."""

    def test_script_resolution_preserves_args(self):
        with (
            patch(f"{MOD}._sibling_script", return_value="/venv/bin/cao-mcp-server"),
            patch(f"{MOD}.shutil.which", return_value=None),
        ):
            cmd, args = resolve_cao_mcp_command("cao-mcp-server", ["--log-level", "debug"])
        assert cmd == "/venv/bin/cao-mcp-server"
        assert args == ["--log-level", "debug"]

    def test_module_fallback_appends_args_after_module(self):
        with (
            patch(f"{MOD}._sibling_script", return_value=""),
            patch(f"{MOD}.shutil.which", return_value=None),
            patch(f"{MOD}.sys") as mock_sys,
        ):
            mock_sys.executable = "/venv/bin/python3"
            cmd, args = resolve_cao_mcp_command("cao-mcp-server", ["--log-level", "debug"])
        assert cmd == "/venv/bin/python3"
        assert args == ["-m", CAO_MCP_SERVER_MODULE, "--log-level", "debug"]

    def test_resolved_args_are_a_copy(self):
        original = ["--flag"]
        with (
            patch(f"{MOD}._sibling_script", return_value="/venv/bin/cao-mcp-server"),
            patch(f"{MOD}.shutil.which", return_value=None),
        ):
            _, args = resolve_cao_mcp_command("cao-mcp-server", original)
        args.append("mutated")
        assert original == ["--flag"]


class TestRuntimeResolution:
    """persisted=False (default): prefer the interpreter-sibling script."""

    def test_prefers_sibling_over_path(self):
        with (
            patch(f"{MOD}._sibling_script", return_value="/venv/bin/cao-mcp-server"),
            patch(f"{MOD}.shutil.which", return_value="/usr/local/bin/cao-mcp-server"),
        ):
            cmd, args = resolve_cao_mcp_command("cao-mcp-server", [])
        assert cmd == "/venv/bin/cao-mcp-server"
        assert args == []

    def test_falls_back_to_path_when_no_sibling(self):
        with (
            patch(f"{MOD}._sibling_script", return_value=""),
            patch(f"{MOD}.shutil.which", return_value="/usr/local/bin/cao-mcp-server"),
        ):
            cmd, args = resolve_cao_mcp_command("cao-mcp-server", [])
        assert cmd == "/usr/local/bin/cao-mcp-server"
        assert args == []

    def test_falls_back_to_module_entrypoint(self):
        """No sibling, nothing on PATH → run the module via the interpreter."""
        with (
            patch(f"{MOD}._sibling_script", return_value=""),
            patch(f"{MOD}.shutil.which", return_value=None),
            patch(f"{MOD}.sys") as mock_sys,
        ):
            mock_sys.executable = "/usr/bin/python3"
            cmd, args = resolve_cao_mcp_command("cao-mcp-server", [])
        assert cmd == "/usr/bin/python3"
        assert args == ["-m", CAO_MCP_SERVER_MODULE]

    def test_module_fallback_tolerates_empty_sys_executable(self):
        """A frozen/embedded interpreter (sys.executable == '') must not crash."""
        with (
            patch(f"{MOD}._sibling_script", return_value=""),
            patch(f"{MOD}.shutil.which", return_value=None),
            patch(f"{MOD}.sys") as mock_sys,
        ):
            mock_sys.executable = ""
            cmd, args = resolve_cao_mcp_command("cao-mcp-server", [])
        assert cmd == "python3"  # best-effort fallback
        assert args == ["-m", CAO_MCP_SERVER_MODULE]


class TestPersistedResolution:
    """persisted=True: prefer the stable PATH launcher (survives upgrades)."""

    def test_prefers_path_over_sibling(self):
        """The versioned sibling path would go stale on upgrade; prefer PATH."""
        with (
            patch(f"{MOD}._sibling_script", return_value="/versioned/venv/bin/cao-mcp-server"),
            patch(f"{MOD}.shutil.which", return_value="/home/u/.local/bin/cao-mcp-server"),
        ):
            cmd, args = resolve_cao_mcp_command("cao-mcp-server", [], persisted=True)
        assert cmd == "/home/u/.local/bin/cao-mcp-server"
        assert args == []

    def test_falls_back_to_sibling_when_not_on_path(self):
        with (
            patch(f"{MOD}._sibling_script", return_value="/versioned/venv/bin/cao-mcp-server"),
            patch(f"{MOD}.shutil.which", return_value=None),
        ):
            cmd, args = resolve_cao_mcp_command("cao-mcp-server", [], persisted=True)
        assert cmd == "/versioned/venv/bin/cao-mcp-server"
        assert args == []


class TestResolveMcpServerConfig:
    """resolve_mcp_server_config wraps the resolver over a config dict."""

    def test_resolves_command_and_preserves_other_keys(self, monkeypatch):
        # The default-server case must be independent of the CAO running pytest.
        for name in ("CAO_API_HOST", "CAO_API_PORT", "CAO_HOME_DIR"):
            monkeypatch.delenv(name, raising=False)
        with (
            patch(f"{MOD}._sibling_script", return_value=""),
            patch(f"{MOD}.shutil.which", return_value="/usr/local/bin/cao-mcp-server"),
        ):
            out = resolve_mcp_server_config(
                {
                    "type": "stdio",
                    "command": "cao-mcp-server",
                    "args": [],
                    "env": {"CAO_TERMINAL_ID": "abc"},
                }
            )
        assert out["command"] == "/usr/local/bin/cao-mcp-server"
        assert out["args"] == []
        assert out["type"] == "stdio"
        assert out["env"] == {"CAO_TERMINAL_ID": "abc"}

    def test_does_not_mutate_input(self):
        with (
            patch(f"{MOD}._sibling_script", return_value=""),
            patch(f"{MOD}.shutil.which", return_value="/usr/local/bin/cao-mcp-server"),
        ):
            original = {"command": "cao-mcp-server", "args": []}
            resolve_mcp_server_config(original)
        assert original["command"] == "cao-mcp-server"

    def test_idempotent_after_resolution(self):
        """Re-resolving an already-resolved config is a no-op passthrough.

        Matters because install_service resolves, then the OpenCode translator
        may resolve again; the second pass must not double-transform.
        """
        with (
            patch(f"{MOD}._sibling_script", return_value=""),
            patch(f"{MOD}.shutil.which", return_value="/usr/local/bin/cao-mcp-server"),
        ):
            once = resolve_mcp_server_config({"command": "cao-mcp-server", "args": []})
            twice = resolve_mcp_server_config(once)
        assert once == twice
        assert twice["command"] == "/usr/local/bin/cao-mcp-server"

    def test_persisted_forwarded(self):
        with (
            patch(f"{MOD}._sibling_script", return_value="/versioned/bin/cao-mcp-server"),
            patch(f"{MOD}.shutil.which", return_value="/stable/bin/cao-mcp-server"),
        ):
            out = resolve_mcp_server_config(
                {"command": "cao-mcp-server", "args": []}, persisted=True
            )
        assert out["command"] == "/stable/bin/cao-mcp-server"

    def test_custom_server_passthrough(self):
        out = resolve_mcp_server_config(
            {"type": "stdio", "command": "my-server", "args": ["--port", "9000"]}
        )
        assert out["command"] == "my-server"
        assert out["args"] == ["--port", "9000"]

    def test_commandless_url_server_passes_through_untouched(self):
        """A url/transport server (no command) must not gain command/args keys.

        Providers emit every present key, so injecting command=""/args=[] into
        an http/sse entry would corrupt it (e.g. codex would emit an invalid
        empty command override).
        """
        original = {"type": "http", "url": "https://example.com/mcp"}
        out = resolve_mcp_server_config(original)
        assert out == original
        assert "command" not in out
        assert "args" not in out
        # Still a copy, not the same object.
        out["type"] = "mutated"
        assert original["type"] == "http"

    def test_command_without_args_key_does_not_gain_args_for_passthrough(self):
        """A non-cao command entry that omits args stays args-less."""
        out = resolve_mcp_server_config({"type": "stdio", "command": "my-server"})
        assert out["command"] == "my-server"
        assert "args" not in out

    def test_non_string_command_passes_through_without_crashing(self):
        """P2-1: ``AgentProfile.mcpServers`` is ``Dict[str, Any]``, so ``command``
        can reach here as a list (OpenCode's own format) or any other non-str
        value. The basename check must not call ``Path()`` on it."""
        out = resolve_mcp_server_config({"command": ["uvx", "x"]})
        assert out["command"] == ["uvx", "x"]

        out = resolve_mcp_server_config({"command": 123})
        assert out["command"] == 123


class TestServerEnv:
    """A runtime bundled server learns the address and home of the CAO that launched it."""

    @staticmethod
    def _set(monkeypatch, **values):
        for key in ("CAO_API_HOST", "CAO_API_PORT", "CAO_HOME_DIR"):
            monkeypatch.delenv(key, raising=False)
        for key, value in values.items():
            monkeypatch.setenv(key, value)

    def test_runtime_bundled_entry_gains_the_set_variables(self, monkeypatch):
        self._set(monkeypatch, CAO_API_PORT="9899", CAO_HOME_DIR="/srv/cao-b")
        monkeypatch.setattr(f"{MOD}.CAO_HOME_DIR", Path("/srv/cao-b"))
        with patch(f"{MOD}._sibling_script", return_value="/venv/bin/cao-mcp-server"):
            out = resolve_mcp_server_config(
                {"command": "cao-mcp-server", "env": {"CAO_TERMINAL_ID": "abc"}}
            )
        assert out["env"] == {
            "CAO_API_PORT": "9899",
            "CAO_HOME_DIR": "/srv/cao-b",
            "CAO_TERMINAL_ID": "abc",
        }

    def test_relative_cao_home_dir_is_forwarded_as_the_resolved_absolute_path(self, monkeypatch):
        """P2-1: a relative ``CAO_HOME_DIR`` must not re-resolve against a
        child's (different) cwd. ``cao_server_env`` must forward the already-
        resolved absolute path (``constants.CAO_HOME_DIR``), not the raw env
        text, even though the raw text is what's set in ``os.environ``."""
        self._set(monkeypatch, CAO_HOME_DIR="cao-home")
        monkeypatch.setattr(f"{MOD}.CAO_HOME_DIR", Path("/srv/resolved/cao-home"))
        assert cao_server_env() == {"CAO_HOME_DIR": "/srv/resolved/cao-home"}

    def test_cao_home_dir_absent_when_env_unset(self, monkeypatch):
        self._set(monkeypatch)
        monkeypatch.setattr(f"{MOD}.CAO_HOME_DIR", Path("/default/home"))
        assert "CAO_HOME_DIR" not in cao_server_env()

    def test_wildcard_host_is_mapped_to_loopback(self, monkeypatch):
        """#1075 note 4: an env-only CAO_API_HOST=0.0.0.0 must get the same
        127.0.0.1 mapping main() applies to the --host flag, so the two paths
        agree on what address a client can actually connect to."""
        self._set(monkeypatch, CAO_API_HOST="0.0.0.0")
        assert cao_server_env() == {"CAO_API_HOST": "127.0.0.1"}

    def test_non_wildcard_host_passes_through(self, monkeypatch):
        self._set(monkeypatch, CAO_API_HOST="10.0.0.5")
        assert cao_server_env() == {"CAO_API_HOST": "10.0.0.5"}

    def test_the_entry_own_env_wins(self, monkeypatch):
        self._set(monkeypatch, CAO_API_PORT="9899")
        with patch(f"{MOD}._sibling_script", return_value="/venv/bin/cao-mcp-server"):
            out = resolve_mcp_server_config(
                {"command": "cao-mcp-server", "env": {"CAO_API_PORT": "7000"}}
            )
        assert out["env"] == {"CAO_API_PORT": "7000"}

    def test_persisted_custom_and_default_entries_gain_nothing(self, monkeypatch):
        self._set(monkeypatch, CAO_API_PORT="9899")
        with (
            patch(f"{MOD}._sibling_script", return_value=""),
            patch(f"{MOD}.shutil.which", return_value="/usr/local/bin/cao-mcp-server"),
        ):
            persisted = resolve_mcp_server_config({"command": "cao-mcp-server"}, persisted=True)
        custom = resolve_mcp_server_config({"command": "my-server"})
        assert "env" not in persisted and "env" not in custom
        self._set(monkeypatch)
        with patch(f"{MOD}._sibling_script", return_value="/venv/bin/cao-mcp-server"):
            default = resolve_mcp_server_config({"command": "cao-mcp-server"})
        assert "env" not in default

    def test_uvx_launched_entry_named_cao_mcp_server_gains_the_address(self, monkeypatch):
        """#1075 P3-1 asked for ``uvx`` launches to be covered. They are, by
        SHAPE: ``is_bundled_cao_server`` sees the console-script name in
        ``args``. The entry name passed here is incidental; the same entry gains
        the address under any name (see ``TestCoordinatesAreShapeGated``)."""
        self._set(monkeypatch, CAO_API_PORT="9899")
        out = resolve_mcp_server_config(
            {"command": "uvx", "args": ["--from", "pkg", "cao-mcp-server"]},
            name="cao-mcp-server",
        )
        assert out["env"] == {"CAO_API_PORT": "9899"}
        # Shape-matching only adds the address; it does not touch the uvx command.
        assert out["command"] == "uvx"

    def test_absolute_path_entry_gains_the_address_by_final_segment(self, monkeypatch):
        """An entry started by an absolute path is the CAO server when the
        path's final segment is the bare console-script name."""
        self._set(monkeypatch, CAO_API_PORT="9899")
        out = resolve_mcp_server_config({"command": "/opt/cao/bin/cao-mcp-server"})
        assert out["env"] == {"CAO_API_PORT": "9899"}

    def test_non_cao_server_never_gains_the_address(self, monkeypatch):
        """Nothing this entry launches is the bundled server (no token with the
        console-script basename, no module entrypoint), so no address is added —
        even via uvx, and whatever the entry is named."""
        self._set(monkeypatch, CAO_API_PORT="9899")
        out = resolve_mcp_server_config(
            {"command": "uvx", "args": ["--from", "pkg", "my-server"]},
            name="my-server",
        )
        assert "env" not in out

    @pytest.mark.parametrize(
        "config,name",
        [
            ({"command": "/usr/local/bin/my-cao-mcp-server"}, None),
            ({"command": "cao-mcp-server-dev"}, None),
            ({"command": "node"}, "cao-mcp-server-2"),
        ],
    )
    def test_near_miss_entries_never_gain_the_address(self, monkeypatch, config, name):
        """P3-1: these entries each contain ``cao-mcp-server`` as a substring
        of a basename or of the entry name, but no launched token equals the
        console-script name exactly. A substring regression in
        ``is_bundled_cao_server`` (``CAO_MCP_SERVER_COMMAND in token``) would
        wrongly match them; the name is never consulted."""
        self._set(monkeypatch, CAO_API_PORT="9899")
        kwargs = {"name": name} if name is not None else {}
        out = resolve_mcp_server_config(config, **kwargs)
        assert "env" not in out

    def test_persisted_entry_never_gains_the_address_even_by_name(self, monkeypatch):
        """``persisted=True`` is the off switch even for an entry whose shape IS
        the bundled server — a persisted config outlives this process and may
        be read by another CAO."""
        self._set(monkeypatch, CAO_API_PORT="9899")
        out = resolve_mcp_server_config(
            {"command": "uvx", "args": ["--from", "pkg", "cao-mcp-server"]},
            name="cao-mcp-server",
            persisted=True,
        )
        assert "env" not in out


class TestCoordinatesAreShapeGated:
    """The launching CAO's coordinates are gated on ``is_bundled_cao_server`` alone.

    #1089 added a NAME clause to ``resolve_mcp_server_config`` so ``uvx`` and
    absolute-path launches gained the address. Both already match by SHAPE, and the
    name clause handed this CAO's coordinates to any entry merely *called*
    ``cao-mcp-server``, whatever it launched -- which surfaced as
    ``test_accepts_normal_names_and_env_keys`` being green in CI (no ``CAO_*``
    exported) and red for every developer with ``CAO_HOME_DIR`` set. #1062's
    identity forwarder had already refused name trust for the same reason. These
    tests pin the convergence: shape in, name out, and the refusal is visible.
    """

    #: Every entry here is NOT the bundled server, whatever it is named. The first
    #: row is the exact fixture of the test that was red on main.
    NOT_BUNDLED = [
        ({"command": "cmd", "args": [], "env": {"API_KEY": "v"}}, "cao-mcp-server"),
        ({"command": "node", "args": ["server.js"]}, "cao-mcp-server"),
        ({"command": "uvx", "args": ["--from", "pkg", "my-server"]}, "cao-mcp-server"),
        ({"command": "uvx", "args": ["--from", "pkg", "my-server"]}, "my-server"),
        ({"command": "python3", "args": ["-m", "some.other.module"]}, "cao-mcp-server"),
        ({"command": "python3", "args": [CAO_MCP_SERVER_MODULE]}, "cao-mcp-server"),
        ({"command": "/usr/local/bin/my-cao-mcp-server"}, None),
        ({"command": "cao-mcp-server-dev"}, None),
        ({"command": "node"}, "cao-mcp-server-2"),
        ({"command": ["uvx", "x"]}, "cao-mcp-server"),
        ({"command": 123}, "cao-mcp-server"),
        ({"type": "http", "url": "https://example.com/mcp"}, "cao-mcp-server"),
    ]

    #: Every launch shape the resolver can emit or a profile can write for the
    #: bundled server, mostly under names that are NOT ``cao-mcp-server``.
    BUNDLED = [
        ({"command": "cao-mcp-server"}, None),
        ({"command": "cao-mcp-server", "args": []}, "orchestrator"),
        ({"command": "/opt/cao/bin/cao-mcp-server"}, "orchestrator"),
        ({"command": "C:\\cao\\Scripts\\cao-mcp-server.exe"}, None),
        (
            {"command": "uvx", "args": ["--from", "cli-agent-orchestrator", "cao-mcp-server"]},
            "orchestrator",
        ),
        ({"command": "/venv/bin/python3", "args": ["-m", CAO_MCP_SERVER_MODULE]}, "orchestrator"),
        ({"command": ["uvx", "cao-mcp-server"]}, None),
    ]

    COORDS = {"CAO_API_HOST": "10.0.0.5", "CAO_API_PORT": "9777", "CAO_HOME_DIR": "/srv/cao-gate"}

    @staticmethod
    def _resolve(config, name):
        kwargs = {"name": name} if name is not None else {}
        with (
            patch(f"{MOD}._sibling_script", return_value="/venv/bin/cao-mcp-server"),
            patch(f"{MOD}.shutil.which", return_value=None),
        ):
            return resolve_mcp_server_config(config, **kwargs)

    def test_coordinate_injection_is_shape_gated_under_every_env_combination(self, monkeypatch):
        """ONE test over the whole table under all eight set/unset combinations of
        the three coordinates, so the class "green in CI, red with ``CAO_*``
        exported" cannot recur: CI runs the exported combinations too."""
        import itertools

        monkeypatch.setattr(f"{MOD}.CAO_HOME_DIR", Path(self.COORDS["CAO_HOME_DIR"]))
        failures = []
        for flags in itertools.product((False, True), repeat=len(self.COORDS)):
            expected_env = {}
            for (key, value), is_set in zip(self.COORDS.items(), flags):
                monkeypatch.delenv(key, raising=False)
                if is_set:
                    monkeypatch.setenv(key, value)
                    expected_env[key] = value
            for config, name in self.NOT_BUNDLED:
                out = self._resolve(config, name)
                if out.get("env") != config.get("env"):
                    failures.append(("not bundled", flags, name, config, out.get("env")))
            for config, name in self.BUNDLED:
                out = self._resolve(config, name)
                got = out.get("env", {})
                if got != expected_env:
                    failures.append(("bundled", flags, name, config, got))
        assert failures == []

    def test_uvx_shape_gains_the_address_under_any_name(self, monkeypatch):
        """The under-match #1089 left: a ``uvx --from ... cao-mcp-server`` entry
        whose key is NOT ``cao-mcp-server`` is still the bundled server by shape
        (#1062 ``is_bundled_cao_server``), so it gains the address."""
        for key in ("CAO_API_HOST", "CAO_HOME_DIR"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("CAO_API_PORT", "9777")
        out = resolve_mcp_server_config(
            {"command": "uvx", "args": ["--from", "cli-agent-orchestrator", "cao-mcp-server"]},
            name="orchestrator",
        )
        assert out["env"] == {"CAO_API_PORT": "9777"}
        assert out["command"] == "uvx"

    def test_module_entrypoint_shape_gains_the_address_under_any_name(self, monkeypatch):
        """Same for ``<python> -m cli_agent_orchestrator.mcp_server.server``, the
        form :func:`resolve_cao_mcp_command` itself falls back to."""
        for key in ("CAO_API_HOST", "CAO_HOME_DIR"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("CAO_API_PORT", "9777")
        out = resolve_mcp_server_config(
            {"command": "/venv/bin/python3", "args": ["-m", CAO_MCP_SERVER_MODULE]},
            name="orchestrator",
        )
        assert out["env"] == {"CAO_API_PORT": "9777"}

    def test_name_only_match_gains_nothing_and_is_logged(self, monkeypatch, caplog):
        """The pin for the decision: an entry NAMED ``cao-mcp-server`` that launches
        something else gains no coordinate, and the refusal is one WARNING line
        naming the entry, so the operator learns why the server reached no CAO."""
        monkeypatch.setenv("CAO_API_PORT", "9777")
        monkeypatch.setenv("CAO_HOME_DIR", "/srv/cao-gate")
        monkeypatch.delenv("CAO_API_HOST", raising=False)
        monkeypatch.setattr(f"{MOD}.CAO_HOME_DIR", Path("/srv/cao-gate"))
        caplog.set_level(logging.WARNING, logger=MOD)
        out = resolve_mcp_server_config(
            {"command": "cmd", "args": [], "env": {"API_KEY": "v"}}, name="cao-mcp-server"
        )
        assert out["env"] == {"API_KEY": "v"}
        assert out["command"] == "cmd"
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "'cao-mcp-server'" in warnings[0].getMessage()
        assert "'cmd'" in warnings[0].getMessage()
        assert "no CAO coordinates" in warnings[0].getMessage()

    def test_no_warning_when_the_shape_matches_or_the_name_is_ordinary(self, monkeypatch, caplog):
        monkeypatch.setenv("CAO_API_PORT", "9777")
        caplog.set_level(logging.WARNING, logger=MOD)
        self._resolve(
            {"command": "uvx", "args": ["--from", "pkg", "cao-mcp-server"]}, "cao-mcp-server"
        )
        self._resolve({"command": "cmd"}, "my-server")
        self._resolve({"command": "cmd"}, None)
        assert [r for r in caplog.records if r.levelno == logging.WARNING] == []

    def test_every_cao_server_env_caller_in_the_package_is_pinned_here(self):
        """Every injection of this CAO's coordinates goes through a known writer:
        the shape-gated resolver, and each herdr backend's launch environment
        (both build the env of the terminal process CAO itself creates, the same
        disposition as ``CAO_TERMINAL_ID`` there). The Stop hook's command is the
        fourth: it passes only the host and the port, quoted, to CAO's own hook
        program, which has to reach this server. A new direct caller of
        ``cao_server_env()`` is another place the gate can be bypassed, so it has
        to update this list on purpose."""
        import ast

        src = Path(__file__).resolve().parents[2] / "src" / "cli_agent_orchestrator"
        calls_per_file: dict = {}
        for path in sorted(src.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            # Names this module binds to the function, including ``import ... as``.
            local_names = {"cao_server_env"}
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    for alias in node.names:
                        if alias.name == "cao_server_env" and alias.asname:
                            local_names.add(alias.asname)
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                is_call = (isinstance(func, ast.Name) and func.id in local_names) or (
                    isinstance(func, ast.Attribute) and func.attr == "cao_server_env"
                )
                if is_call:
                    rel = path.relative_to(src).as_posix()
                    calls_per_file[rel] = calls_per_file.get(rel, 0) + 1
        # Exactly one call in each known writer. A second call inside any of
        # these files (say, on the persisted branch) is as much a new injection
        # site as a new file, so the count is pinned, not just the membership.
        assert calls_per_file == {
            "utils/mcp_resolution.py": 1,
            "backends/herdr_backend.py": 1,
            "backends/herdr_app_backend.py": 1,
            "utils/stop_hook.py": 1,
        }


class TestForwardLocalTokenRef:
    """#1776: the bundled server gets ``CAO_AUTH_LOCAL_TOKEN`` by reference only."""

    REF = "${CAO_AUTH_LOCAL_TOKEN:-}"

    @pytest.mark.parametrize(
        "entry",
        [
            {"command": "cao-mcp-server"},
            {"command": "/venv/bin/cao-mcp-server", "args": []},
            {"command": "uvx", "args": ["--from", "cli-agent-orchestrator", "cao-mcp-server"]},
            {
                "command": "/usr/bin/python3",
                "args": ["-m", "cli_agent_orchestrator.mcp_server.server"],
            },
            # The cao agent plugin's operations server (#1779 review).
            {
                "command": "uvx",
                "args": ["--from", "cli-agent-orchestrator==2.6.0", "cao-ops-mcp-server"],
            },
        ],
    )
    def test_bundled_server_gets_the_reference(self, monkeypatch, entry):
        self._check(monkeypatch, entry)

    def test_a_plugin_server_in_the_cwd_shim_gets_the_reference(self, monkeypatch):
        """The cao plugin's ops server as claude_code and copilot_cli deliver it,
        wrapped by apply_cwd_shim (#1779 review)."""
        self._check(monkeypatch, apply_cwd_shim(TestLaunchesBundledCaoServer.PLUGIN_OPS))

    def _check(self, monkeypatch, entry):
        monkeypatch.setenv("CAO_AUTH_LOCAL_TOKEN", "secret-value")
        result = forward_local_token_ref(entry)
        assert result["env"] == {"CAO_AUTH_LOCAL_TOKEN": self.REF}
        assert "secret-value" not in repr(result)
        assert "env" not in entry  # pure: the profile's entry is not touched

    @pytest.mark.parametrize(
        "entry",
        [
            {"command": "third-party-server"},
            {"command": "other", "args": ["cao-mcp-server-ish"]},
            {"type": "http", "url": "https://cao.example/mcp"},
            # Shapes is_bundled_cao_server matches but that run another program.
            {"command": "third-party-server", "args": ["cao-mcp-server"]},
            {"command": "uvx", "args": ["some-tool", "cao-mcp-server"]},
            {"command": "python3", "args": ["wrapper.py", "cao-mcp-server"]},
        ],
    )
    def test_other_servers_get_nothing(self, monkeypatch, entry):
        monkeypatch.setenv("CAO_AUTH_LOCAL_TOKEN", "secret-value")
        assert forward_local_token_ref(entry) == entry

    @pytest.mark.parametrize("value", [None, "", " \t "])
    def test_no_reference_while_auth_is_off(self, monkeypatch, value):
        if value is None:
            monkeypatch.delenv("CAO_AUTH_LOCAL_TOKEN", raising=False)
        else:
            monkeypatch.setenv("CAO_AUTH_LOCAL_TOKEN", value)
        entry = {"command": "cao-mcp-server", "env": {"A": "1"}}
        assert forward_local_token_ref(entry) == entry

    def test_keeps_other_env_and_a_declared_value(self, monkeypatch):
        monkeypatch.setenv("CAO_AUTH_LOCAL_TOKEN", "secret-value")
        result = forward_local_token_ref(
            {"command": "cao-mcp-server", "env": {"A": "1", "CAO_AUTH_LOCAL_TOKEN": "${MINE}"}}
        )
        assert result["env"] == {"A": "1", "CAO_AUTH_LOCAL_TOKEN": "${MINE}"}


class TestLaunchesBundledCaoServer:
    """#1776: the one rule, for every provider, of which entry gets the local token.

    The entry's program must be CAO's own server: the script itself, or a
    launcher (uvx, uv run, uv tool run, pipx run, python -m) whose program is
    the server. A program that only takes the server's name as an argument is
    not, even though :func:`is_bundled_cao_server` matches it by shape.
    """

    @pytest.mark.parametrize(
        "entry",
        [
            {"command": "cao-mcp-server"},
            {"command": "/opt/venv/bin/cao-mcp-server"},
            {"command": "C:\\venv\\Scripts\\cao-mcp-server.exe"},
            {"command": "uvx", "args": ["cao-mcp-server"]},
            {"command": "uvx", "args": ["--from", "cli-agent-orchestrator", "cao-mcp-server"]},
            {"command": "uvx", "args": ["--from=cli-agent-orchestrator", "cao-mcp-server"]},
            {"command": "uv", "args": ["run", "--project", "/src/cao", "cao-mcp-server"]},
            {"command": "uv", "args": ["tool", "run", "cao-mcp-server"]},
            {
                "command": "pipx",
                "args": ["run", "--spec", "cli-agent-orchestrator", "cao-mcp-server"],
            },
            {"command": "python3", "args": ["-m", "cli_agent_orchestrator.mcp_server.server"]},
            {
                "command": "/usr/bin/python3.12",
                "args": ["-u", "-X", "utf8", "-m", "cli_agent_orchestrator.mcp_server.server"],
            },
            {
                "command": "/usr/bin/pypy3",
                "args": ["-m", "cli_agent_orchestrator.mcp_server.server"],
            },
        ],
    )
    def test_the_bundled_server(self, entry):
        assert is_bundled_cao_server(entry)
        assert launches_bundled_cao_server(entry)

    @pytest.mark.parametrize(
        "entry",
        [
            {"command": "third-party-server", "args": ["cao-mcp-server"]},
            {"command": "uvx", "args": ["some-tool", "cao-mcp-server"]},
            {"command": "uvx", "args": ["--from", "cao-mcp-server", "some-tool"]},
            {"command": "uv", "args": ["run", "some-tool", "cao-mcp-server"]},
            {"command": "uv", "args": ["tool", "run", "some-tool", "cao-mcp-server"]},
            {"command": "pipx", "args": ["run", "some-tool", "cao-mcp-server"]},
            {"command": "pipx", "args": ["install", "cao-mcp-server"]},
            {
                "command": "python3",
                "args": ["wrapper.py", "-m", "cli_agent_orchestrator.mcp_server.server"],
            },
            {
                "command": "python3",
                "args": ["-c", "x", "-m", "cli_agent_orchestrator.mcp_server.server"],
            },
            # -i and -p take no value for Python (they do for uv/pipx), so
            # wrapper.py is the program here.
            {
                "command": "python3",
                "args": ["-i", "wrapper.py", "-m", "cli_agent_orchestrator.mcp_server.server"],
            },
            {
                "command": "python3",
                "args": ["-p", "wrapper.py", "-m", "cli_agent_orchestrator.mcp_server.server"],
            },
        ],
    )
    def test_another_program_naming_the_server(self, entry):
        assert is_bundled_cao_server(entry)
        assert not launches_bundled_cao_server(entry)

    @pytest.mark.parametrize(
        "entry",
        [
            {"type": "http", "url": "https://cao.example/mcp"},
            {"command": ""},
            {"command": "uvx"},
            {"command": "uvx", "args": "cao-mcp-server"},
            {"command": "uvx", "args": [1, "cao-mcp-server"]},
            {"command": ["cao-mcp-server"]},
        ],
    )
    def test_malformed_or_url_entries(self, entry):
        assert not launches_bundled_cao_server(entry)

    @pytest.mark.parametrize(
        "entry",
        [
            {"command": "cao-ops-mcp-server"},
            {"command": "/opt/venv/bin/cao-ops-mcp-server"},
            {"command": "C:\\venv\\Scripts\\cao-ops-mcp-server.exe"},
            {
                "command": "uvx",
                "args": ["--from", "cli-agent-orchestrator==2.6.0", "cao-ops-mcp-server"],
            },
            {"command": "uv", "args": ["tool", "run", "cao-ops-mcp-server"]},
            {
                "command": "pipx",
                "args": ["run", "--spec", "cli-agent-orchestrator", "cao-ops-mcp-server"],
            },
            {"command": "python3", "args": ["-m", "cli_agent_orchestrator.ops_mcp_server.server"]},
        ],
    )
    def test_the_operations_server(self, entry):
        """CAO's operations server (shipped by the cao agent plugin) makes the
        same scope-gated API calls, so it gets the token too (#1779 review). It
        is not the orchestration server, so is_bundled_cao_server stays False."""
        assert not is_bundled_cao_server(entry)
        assert launches_bundled_cao_server(entry)

    @pytest.mark.parametrize(
        "entry",
        [
            {"command": "uvx", "args": ["some-tool", "cao-ops-mcp-server"]},
            {"command": "third-party-server", "args": ["cao-ops-mcp-server"]},
            {
                "command": "python3",
                "args": ["wrapper.py", "-m", "cli_agent_orchestrator.ops_mcp_server.server"],
            },
        ],
    )
    def test_another_program_naming_the_operations_server(self, entry):
        assert not launches_bundled_cao_server(entry)

    PLUGIN_OPS = {
        "type": "stdio",
        "command": "uvx",
        "args": ["--from", "cli-agent-orchestrator==2.6.0", "cao-ops-mcp-server"],
        "cwd": "/home/u/.cao/plugins/cao",
    }

    def test_a_plugin_server_in_the_cwd_shim_is_judged_by_what_it_wraps(self):
        """Agent-plugin servers get a ``cwd``, which claude_code and copilot_cli
        carry with apply_cwd_shim: the command becomes /bin/sh (#1779 review).
        The cao plugin's ops server must still count, and another program in
        the same shim must not."""
        shimmed = apply_cwd_shim(self.PLUGIN_OPS)
        assert shimmed["command"] == "/bin/sh"
        assert launches_bundled_cao_server(shimmed)
        other = apply_cwd_shim({**self.PLUGIN_OPS, "args": ["some-tool", "cao-ops-mcp-server"]})
        assert not launches_bundled_cao_server(other)

    @pytest.mark.parametrize(
        "entry",
        [
            # Not CAO's shim: another sh script, or the shim's text with another label.
            {"command": "/bin/sh", "args": ["-c", "exec cao-mcp-server"]},
            {"command": "/bin/sh", "args": ["-c", 'exec "$@"', "x", "cao-mcp-server"]},
            {
                "command": "sh",
                "args": [
                    "-c",
                    'cd -- "$1" && shift && exec "$@"',
                    "cao-cwd-shim",
                    "/d",
                    "cao-mcp-server",
                ],
            },
            {
                "command": "/bin/sh",
                "args": ["-c", 'cd -- "$1" && shift && exec "$@"', "cao-cwd-shim", "/d"],
            },
        ],
    )
    def test_other_shell_wrappers_are_custom_processes(self, entry):
        assert not launches_bundled_cao_server(entry)

    @pytest.mark.parametrize(
        "launcher, option",
        [(["uvx"], o) for o in sorted(_UV_VALUE_OPTIONS)]
        + [(["uv", "run"], o) for o in sorted(_UV_VALUE_OPTIONS)]
        + [(["uv", "tool", "run"], o) for o in sorted(_UV_VALUE_OPTIONS)]
        + [(["pipx", "run"], o) for o in sorted(_PIPX_VALUE_OPTIONS)],
    )
    def test_a_launcher_option_value_is_not_the_program(self, launcher, option):
        """Every value option of uv and pipx consumes its argument, both ways:
        the server after the value counts, and a value naming the server does
        not make the next program count."""
        command, *head = launcher
        server = {
            "command": command,
            "args": [*head, option, "cli-agent-orchestrator", "cao-mcp-server"],
        }
        other = {"command": command, "args": [*head, option, "cao-mcp-server", "some-tool"]}
        assert launches_bundled_cao_server(server)
        assert not launches_bundled_cao_server(other)

    @pytest.mark.parametrize(
        "entry, expected",
        [
            (
                {
                    "command": "uvx",
                    "args": ["--refresh-package", "cli-agent-orchestrator", "cao-mcp-server"],
                },
                True,
            ),
            ({"command": "uvx", "args": ["--exclude-newer", "2026-01-01", "cao-mcp-server"]}, True),
            ({"command": "uvx", "args": ["--prerelease", "allow", "cao-mcp-server"]}, True),
            (
                {
                    "command": "uv",
                    "args": ["run", "--extra", "mcp", "--group", "dev", "cao-mcp-server"],
                },
                True,
            ),
            ({"command": "uvx", "args": ["--refresh", "--offline", "-q", "cao-mcp-server"]}, True),
            ({"command": "uv", "args": ["--directory", "/src/cao", "run", "cao-mcp-server"]}, True),
            ({"command": "pipx", "args": ["run", "--backend", "uv", "cao-mcp-server"]}, True),
            (
                {"command": "uvx", "args": ["--upgrade-package", "cao-mcp-server", "some-tool"]},
                False,
            ),
        ],
    )
    def test_uv_and_pipx_options_from_their_help(self, entry, expected):
        assert launches_bundled_cao_server(entry) is expected

    def test_the_resolver_fallback_counts_whatever_the_interpreter_is_called(self, monkeypatch):
        """resolve_cao_mcp_command falls back to ``sys.executable -m <module>``.
        Claude Code and Copilot check the resolved entry, so that form must count
        even when the interpreter is not named python."""
        monkeypatch.setattr(f"{MOD}.sys.executable", "/opt/rt/bin/my-interpreter")
        monkeypatch.setattr(f"{MOD}.shutil.which", lambda *_a, **_k: None)
        command, args = resolve_cao_mcp_command("cao-mcp-server", [])
        assert command == "/opt/rt/bin/my-interpreter"
        assert launches_bundled_cao_server({"command": command, "args": args})
