"""Unit tests for HerdrBackend — pane_id resolution and command construction."""

import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import psutil
import pytest

from cli_agent_orchestrator.backends.base import (
    TerminalBackend,
    TerminalBackendError,
    TerminalNotFoundError,
)
from cli_agent_orchestrator.backends.herdr_backend import HerdrBackend
from cli_agent_orchestrator.services import terminal_service

# --- Fixtures ---


@pytest.fixture
def backend(tmp_path):
    # Patch os.path.exists so _ensure_session_running finds the socket immediately,
    # avoiding the 5-second poll timeout in unit tests.
    #
    # focus_web_input takes the herdr session's focus lock, and the real path is
    # <tempdir>/cao-herdr-web-view-<uid>/cao/focus.lock: one file shared by every
    # pytest-xdist worker on the machine (and by a real cao-server or web view).
    # While another worker's focus test held it, this one polled with the module's
    # mocked time.sleep(0.02) and failed assert_not_called (CI, #1408). A lock
    # file of this test's own keeps the real locking code under test.
    lock_path = str(tmp_path / "focus.lock")
    with (
        patch("cli_agent_orchestrator.backends.herdr_backend.os.path.exists", return_value=True),
        patch(
            "cli_agent_orchestrator.backends.herdr_web_view.focus_lock_path",
            return_value=lock_path,
        ),
    ):
        backend = HerdrBackend(send_delay_ms=0)
        yield backend
    backend.release_web_input("")  # a focus test's lock, so the next test can take it


def _make_pane_list_response(panes):
    """Build a herdr pane list JSON envelope."""
    return json.dumps({"id": "cli:pane:list", "result": {"panes": panes, "type": "pane_list"}})


def _make_workspace_list_response(workspaces):
    """Build a herdr workspace list JSON envelope."""
    return json.dumps(
        {"id": "cli:workspace:list", "result": {"workspaces": workspaces, "type": "workspace_list"}}
    )


def _make_tab_list_response(tabs):
    """Build a herdr tab list JSON envelope."""
    return json.dumps({"id": "cli:tab:list", "result": {"tabs": tabs, "type": "tab_list"}})


def _completed(stdout="", returncode=0):
    """Create a mock CompletedProcess."""
    mock = MagicMock()
    mock.stdout = stdout
    mock.returncode = returncode
    mock.stderr = ""
    return mock


# --- Program in front of the pane ---

# Answers of ``herdr pane process-info``, captured from herdr 0.9.3 on Linux with
# stand-in programs. Paths are shortened.
HERDR_ANSWERS = json.loads(
    (Path(__file__).parent / "fixtures" / "herdr_0_9_3_process_info.json").read_text()
)
# What herdr answered for a shell at its prompt, with or without a child, and
# for a PTY proxy, whatever runs inside.
PROMPT = "at-the-prompt"
PROXY = "shell-integration"


def _changed(result=None, **info):
    """The captured answer of a shell at its prompt, with some fields replaced."""
    answer = json.loads(json.dumps(HERDR_ANSWERS[PROMPT]))
    answer["result"]["process_info"].update(info)
    answer["result"].update(result or {})
    return json.dumps(answer)


_SHELL = HERDR_ANSWERS[PROMPT]["result"]["process_info"]["shell_pid"]
NOT_KNOWN = {
    "another-pane": _changed(pane_id="w1:p9"),
    "no-pane-id": _changed(pane_id=None),
    "another-type": _changed({"type": "pane_info"}),
    "no-type": _changed({"type": None}),
    "no-group": _changed(foreground_process_group_id=None),
    "no-processes": _changed(foreground_processes=[]),
    "processes-null": _changed(foreground_processes=None),
    "process-is-text": _changed(foreground_processes=["bash"]),
    "name-is-list": _changed(foreground_processes=[{"name": ["bash"], "pid": _SHELL}]),
    "name-is-empty": _changed(foreground_processes=[{"name": "", "pid": _SHELL}]),
    "pid-is-float": _changed(foreground_processes=[{"name": "bash", "pid": float(_SHELL)}]),
    "pid-is-true": _changed(
        foreground_processes=[{"name": "bash", "pid": True}],
        foreground_process_group_id=1,
        shell_pid=1,
    ),
    "group-is-float": _changed(foreground_process_group_id=float(_SHELL)),
    "shell-pid-is-text": _changed(shell_pid=str(_SHELL)),
    "pid-too-large": _changed(
        foreground_processes=[{"name": "bash", "pid": 10**30}],
        foreground_process_group_id=10**30,
        shell_pid=10**30,
    ),
    "info-null": _changed({"process_info": None}),
    "info-list": _changed({"process_info": []}),
    "under-pane": '{"result": {"pane": {"foreground_processes": [{"name": "bash", "pid": 10}]}}}',
    "no-envelope": json.dumps(HERDR_ANSWERS[PROMPT]["result"]),
    "result-list": '{"result": []}',
    "list": "[]",
    "error": '{"error": {"code": "pane_not_found"}}',
    "cut-off": _changed()[:-5],
    "too-deep": "[" * 200_000,
    "not-json": "bash",
}


def _child(name, status=psutil.STATUS_SLEEPING):
    child = MagicMock()
    child.name.return_value = name
    child.status.return_value = status
    return child


class TestProgramInFront:
    """``get_pane_current_command`` and the input guard that relies on it (#1018).

    The guard refuses input when the pane shows the shell it was started from. So
    the shell may be named only when it is surely alone at its prompt.
    """

    @pytest.fixture
    def reply(self, backend):
        """What ``pane process-info`` answers; the backend's own parsing runs."""
        reply = _completed(json.dumps(HERDR_ANSWERS[PROMPT]))
        with (
            patch("subprocess.run", return_value=reply) as run,
            patch.object(backend, "_resolve_pane_id_from_window", return_value="w1:p2") as pane,
        ):
            reply.run, reply.pane = run, pane
            yield reply

    @pytest.fixture
    def answer(self, backend, reply):
        """Read one captured answer, with stand-ins for the machine's process table."""
        with (
            patch(
                "cli_agent_orchestrator.clients.tmux._command_inside_pty_proxy", return_value=None
            ) as inside,
            patch("cli_agent_orchestrator.backends.herdr_backend.psutil.Process") as process,
        ):

            def _read(name, below=(), inside_proxy=None):
                reply.stdout = json.dumps(HERDR_ANSWERS[name])
                info = HERDR_ANSWERS[name]["result"]["process_info"]
                reply.pane.return_value = info["pane_id"]
                process.return_value.children.return_value = list(below)
                inside.return_value = inside_proxy
                return self._read(backend)

            _read.inside, _read.process = inside, process
            yield _read

    @staticmethod
    def _read(backend):
        """The name, and whether CAO refuses input for an agent started from bash."""
        name = backend.get_pane_current_command("cao-test", "window-0")
        provider = MagicMock(shell_baseline="bash")
        metadata = {"tmux_session": "cao-test", "tmux_window": "window-0"}
        with patch("cli_agent_orchestrator.backends.registry._backend", backend):
            refused = terminal_service._pane_back_at_shell(provider, metadata) == "bash"
        return name, refused

    def test_a_shell_alone_at_its_prompt_is_named_and_refused(self, answer, reply):
        assert answer(PROMPT) == ("bash", True)
        assert reply.run.call_args[0][0][-4:] == ["pane", "process-info", "--pane", "w1:p2"]

    def test_a_dead_child_changes_nothing(self, answer):
        assert answer(PROMPT, below=[_child("codex", psutil.STATUS_ZOMBIE)]) == ("bash", True)

    @pytest.mark.parametrize(
        "child",
        [
            _child("python3"),
            _child("codex", psutil.STATUS_STOPPED),
            _child("gitstatusd-linux-x86_64"),
        ],
        ids=["background-job", "suspended-agent", "prompt-theme"],
    )
    def test_a_shell_with_a_live_child_is_not_known(self, answer, child):
        """Any live child: a name does not prove that a process is harmless."""
        assert answer(PROMPT, below=[child]) == (None, False)

    def test_an_agent_in_the_shells_own_group_is_not_known(self, answer):
        """Without job control the shell stays the leader while the agent runs.

        herdr's list alone settles it, also when the process table shows nothing.
        """
        assert answer("agent-without-job-control") == (None, False)

    @pytest.mark.parametrize("name", ["nested-shell", "nested-shell-with-file"])
    def test_a_lone_shell_that_is_not_the_panes_own_is_not_known(self, answer, name):
        assert answer(name) == (None, False)

    @pytest.mark.parametrize(
        ("name", "program"),
        [
            ("agent", "python3"),
            ("agent-with-helper-first", "python3"),
            ("start-script", "bash script"),
            ("agent-gone-helper-left", None),
        ],
    )
    def test_a_running_agent_is_not_the_shell(self, answer, name, program):
        assert answer(name) == (program, False)
        answer.inside.assert_not_called()

    def test_the_program_inside_a_pty_proxy_counts(self, answer):
        shell = _child("bash")
        assert answer(PROXY, [shell, _child("codex")], inside_proxy="codex") == ("codex", False)
        assert answer(PROXY, [shell], inside_proxy="bash") == ("bash", True)
        assert answer(PROXY, [shell, _child("codex")], inside_proxy="bash") == (None, False)

    @pytest.mark.parametrize(
        ("inner", "last_child", "expected"),
        [
            ("read line", "bash", ("bash", True)),
            ("bash {script}; :", "sleep", (None, False)),
        ],
        ids=["at-the-prompt", "start-script"],
    )
    def test_a_real_pty_proxy(self, backend, reply, tmp_path, inner, last_child, expected):
        """Inside a proxy a start script and the shell are both called ``bash``."""
        script = tmp_path / "start-agent"
        script.write_text("sleep 60\n:\n")
        proxy = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import os, pty, sys\n"
                "pid, fd = pty.fork()\n"
                "if pid == 0:\n"
                "    os.execvp('bash', ['bash', '-c', sys.argv[1]])\n"
                "os.waitpid(pid, 0)\n",
                "set -m; " + inner.format(script=script),
            ],
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 10
            below = []
            while below[-1:] != [last_child] and time.monotonic() < deadline:
                time.sleep(0.05)
                below = [c.name() for c in psutil.Process(proxy.pid).children(recursive=True)]
            assert below[-1:] == [last_child]
            info = HERDR_ANSWERS[PROXY]["result"]["process_info"]
            text = json.dumps(HERDR_ANSWERS[PROXY])
            reply.stdout = text.replace(str(info["shell_pid"]), str(proxy.pid))
            assert self._read(backend) == expected
        finally:
            for child in psutil.Process(proxy.pid).children(recursive=True):
                child.kill()
            proxy.kill()
            proxy.wait(timeout=10)

    def test_an_unreadable_process_table_is_not_known(self, answer):
        answer.process.side_effect = psutil.AccessDenied(1)
        assert answer(PROMPT) == (None, False)

    @pytest.mark.parametrize("stdout", NOT_KNOWN.values(), ids=NOT_KNOWN)
    def test_any_other_answer_is_not_known(self, backend, reply, stdout):
        reply.stdout = stdout
        assert self._read(backend) == (None, False)

    def test_a_failed_call_is_not_known(self, backend, reply):
        reply.returncode = 1
        assert self._read(backend) == (None, False)


# --- ABC Compliance ---


class TestHerdrBackendABC:
    """Verify HerdrBackend satisfies the ABC."""

    def test_is_instance_of_terminal_backend(self, backend):
        assert isinstance(backend, TerminalBackend)

    def test_all_methods_implemented(self, backend):
        for method in [
            "create_session",
            "session_exists",
            "list_sessions",
            "kill_session",
            "create_window",
            "kill_window",
            "send_keys",
            "send_special_key",
            "get_history",
            "get_pane_working_directory",
            "get_pane_current_command",
            "attach_session",
            "pipe_pane",
            "stop_pipe_pane",
        ]:
            assert callable(getattr(backend, method))


# --- Command Construction ---


def _module_time() -> MagicMock:
    """A ``time`` stand-in for ``herdr_backend`` alone: real clock, mocked ``sleep``.

    Patching ``herdr_backend.time.sleep`` replaces the process-wide ``time.sleep``, so
    a thread still sleeping from another test in the same worker (a CI run saw five
    ``sleep(0.02)`` calls) was counted by ``assert_not_called``. Replacing
    the module's own ``time`` name leaves every other module's ``time.sleep`` real.
    """
    fake = MagicMock(wraps=time)
    fake.sleep = MagicMock()
    return fake


class TestHerdrBackendCommands:
    """Verify correct herdr CLI command construction for each method."""

    @patch("subprocess.run")
    def test_restore_session_env_runs_no_herdr_command(self, mock_run, backend):
        """``--env`` is pane-scoped on herdr (#1074): there is no workspace env to edit."""
        backend.restore_session_env("cao-test", "KIRO_HOME", "/h")
        mock_run.assert_not_called()

    @patch("subprocess.run")
    def test_session_exists_true(self, mock_run, backend):
        """session_exists returns True when workspace label matches."""
        ws = [{"label": "cao-test", "workspace_id": "w1"}]
        mock_run.return_value = _completed(_make_workspace_list_response(ws))

        assert backend.session_exists("cao-test") is True

    @patch("subprocess.run")
    def test_session_exists_false(self, mock_run, backend):
        """session_exists returns False when no workspace matches."""
        ws = [{"label": "other", "workspace_id": "w1"}]
        mock_run.return_value = _completed(_make_workspace_list_response(ws))

        assert backend.session_exists("cao-test") is False

    @patch("subprocess.run")
    def test_session_exists_returns_false_on_lookup_failure(self, mock_run, backend):
        """Lenient session_exists still collapses lookup failures to False."""
        failed = _completed(returncode=1)
        failed.stderr = "daemon unavailable"
        mock_run.return_value = failed

        assert backend.session_exists("cao-test") is False

    @patch("subprocess.run")
    @pytest.mark.parametrize(
        "exc",
        [
            subprocess.TimeoutExpired(cmd=["herdr", "workspace", "list"], timeout=30),
            FileNotFoundError("herdr"),
        ],
        ids=["timeout", "missing-cli"],
    )
    def test_session_exists_propagates_timeout_and_missing_cli(self, mock_run, backend, exc):
        """Lenient session_exists must keep propagating timeout and missing-CLI errors."""
        mock_run.side_effect = exc

        with pytest.raises(TerminalBackendError):
            backend.session_exists("cao-test")

    @patch("subprocess.run")
    @pytest.mark.parametrize(
        ("workspaces", "expected"),
        [
            ([{"label": "cao-test", "workspace_id": "w1"}], True),
            ([{"label": "other", "workspace_id": "w1"}], False),
        ],
        ids=["present", "absent"],
    )
    def test_session_exists_strict_bare_list(self, mock_run, backend, workspaces, expected):
        """session_exists_strict accepts bare top-level JSON workspace lists."""
        mock_run.return_value = _completed(json.dumps(workspaces))

        assert backend.session_exists_strict("cao-test") is expected

    @patch("subprocess.run")
    def test_session_exists_strict_true_and_false(self, mock_run, backend):
        """session_exists_strict returns True when present and False when absent."""
        mock_run.side_effect = [
            _completed(
                _make_workspace_list_response([{"label": "cao-test", "workspace_id": "w1"}])
            ),
            _completed(_make_workspace_list_response([{"label": "other", "workspace_id": "w1"}])),
        ]

        assert backend.session_exists_strict("cao-test") is True
        assert backend.session_exists_strict("cao-test") is False

    @patch("subprocess.run")
    def test_session_exists_strict_raises_on_nonzero_exit(self, mock_run, backend):
        """session_exists_strict must fail closed when workspace list exits non-zero (#2241)."""
        failed = _completed(returncode=1)
        failed.stderr = "secret /tmp/sock error"
        mock_run.return_value = failed

        with pytest.raises(TerminalBackendError, match="workspace list failed") as exc_info:
            backend.session_exists_strict("cao-test")
        assert "secret /tmp/sock error" not in str(exc_info.value)

    @patch("subprocess.run")
    @pytest.mark.parametrize(
        "stdout",
        [
            "not json",
            json.dumps({"result": {"error": "daemon unavailable"}}),
            json.dumps({"result": {"workspaces": "bad"}}),
            json.dumps({"result": {"workspaces": ["not-a-dict"]}}),
            json.dumps({"result": None}),
        ],
    )
    def test_session_exists_strict_raises_on_malformed_output(self, mock_run, backend, stdout):
        """session_exists_strict must fail closed on unparseable or unexpected JSON (#2241)."""
        mock_run.return_value = _completed(stdout)

        with pytest.raises(TerminalBackendError):
            backend.session_exists_strict("cao-test")

    @patch("subprocess.run")
    def test_list_sessions(self, mock_run, backend):
        """list_sessions returns workspace labels."""
        ws = [
            {"label": "cao-proj1", "workspace_id": "w1"},
            {"label": "cao-proj2", "workspace_id": "w2"},
        ]
        mock_run.return_value = _completed(_make_workspace_list_response(ws))

        result = backend.list_sessions()
        assert len(result) == 2
        assert result[0]["name"] == "cao-proj1"
        assert result[1]["name"] == "cao-proj2"

    @patch("subprocess.run")
    def test_prepare_web_attach_returns_single_pane_view(self, mock_run, backend):
        """Browser attachment runs the one-pane view, not herdr's shared-focus TUI."""
        ws = [{"label": "cao-test", "workspace_id": "w1"}]
        tabs = [{"tab_id": "tab-1", "workspace_id": "w1", "label": "developer-abcd"}]
        mock_run.side_effect = [
            _completed(_make_workspace_list_response(ws)),
            _completed(_make_tab_list_response(tabs)),
        ]

        command = backend.prepare_web_attach("cao-test", "developer-abcd")

        assert command[1:3] == ["-m", "cli_agent_orchestrator.backends.herdr_web_view"]
        args = dict(zip(command[3::2], command[4::2]))
        assert args["--herdr-session"] == "cao"
        assert args["--workspace"] == "cao-test"
        assert args["--tab"] == "developer-abcd"
        assert args["--socket"].endswith("/herdr/sessions/cao/herdr.sock")
        # Attaching no longer moves herdr's focus: input does, per frame.
        assert all("focus" not in call.args[0] for call in mock_run.call_args_list)

    def test_prepare_web_attach_input_scopes_by_herdr_session(self, backend):
        """Input focus is serialised per herdr session and names the tab by its labels."""
        with patch.object(backend, "prepare_web_attach", return_value=["view"]):
            argv, focus = backend.prepare_web_attach_input("cao-test", "developer-abcd")

        assert argv == ["view"]
        assert focus == ("herdr:cao", json.dumps(["cao-test", "developer-abcd"]))

    @staticmethod
    def _snapshot(ws_focused, tab_focused):
        return json.dumps(
            {
                "result": {
                    "snapshot": {
                        "workspaces": [
                            {"workspace_id": "w1", "label": "cao-test", "focused": ws_focused}
                        ],
                        "tabs": [
                            {
                                "tab_id": "w1:t2",
                                "workspace_id": "w1",
                                "label": "developer-abcd",
                                "focused": tab_focused,
                            }
                        ],
                    }
                }
            }
        )

    @patch("cli_agent_orchestrator.backends.herdr_backend.time", new_callable=_module_time)
    def test_focus_web_input_focuses_and_settles_when_elsewhere(self, mock_time, backend):
        """A focus change is followed by a settle wait, so the next key is not lost."""
        target = json.dumps(["cao-test", "developer-abcd"])
        with (
            patch.object(backend, "_resolve_workspace_id", return_value="w1"),
            patch.object(
                backend,
                "_run_herdr",
                side_effect=[_completed(self._snapshot(True, False)), _completed()],
            ) as run,
        ):
            backend.focus_web_input(target)

        assert run.call_args_list[-1].args[0] == ["tab", "focus", "w1:t2"]
        mock_time.sleep.assert_called_once()

    @patch("cli_agent_orchestrator.backends.herdr_backend.time", new_callable=_module_time)
    def test_focus_web_input_skips_when_already_focused(self, mock_time, backend):
        """Typing into the focused tab costs no focus command and no wait."""
        target = json.dumps(["cao-test", "developer-abcd"])
        with (
            patch.object(backend, "_resolve_workspace_id", return_value="w1"),
            patch.object(
                backend, "_run_herdr", return_value=_completed(self._snapshot(True, True))
            ) as run,
        ):
            backend.focus_web_input(target)

        assert run.call_count == 1
        mock_time.sleep.assert_not_called()

    def test_focus_web_input_rejects_malformed_target(self, backend):
        with pytest.raises(TerminalBackendError):
            backend.focus_web_input("not-json")

    @pytest.fixture
    def lock_path(self, tmp_path):
        path = str(tmp_path / "focus.lock")
        with patch(
            "cli_agent_orchestrator.backends.herdr_web_view.focus_lock_path", return_value=path
        ):
            yield path

    def _focus(self, backend, focused=True):
        with (
            patch.object(backend, "_resolve_workspace_id", return_value="w1"),
            patch.object(
                backend,
                "_run_herdr",
                side_effect=[_completed(self._snapshot(True, focused)), _completed()],
            ),
            patch("cli_agent_orchestrator.backends.herdr_backend.time.sleep"),
        ):
            backend.focus_web_input(json.dumps(["cao-test", "developer-abcd"]))

    def test_focus_web_input_holds_the_focus_lock_until_released(self, backend, lock_path):
        """A web view must not move herdr's focus while this frame is on its way."""
        from cli_agent_orchestrator.backends import herdr_web_view

        self._focus(backend)
        assert herdr_web_view.try_lock(lock_path) is None

        backend.release_web_input("")
        fd = herdr_web_view.try_lock(lock_path)
        assert fd is not None
        herdr_web_view.unlock(fd)

    def test_focus_web_input_waits_for_a_view_resizing(self, backend, lock_path):
        from cli_agent_orchestrator.backends import herdr_web_view

        view_fd = herdr_web_view.try_lock(lock_path)
        timer = threading.Timer(0.2, herdr_web_view.unlock, args=(view_fd,))
        timer.start()
        started = time.monotonic()
        self._focus(backend)
        timer.join()
        assert time.monotonic() - started >= 0.15
        backend.release_web_input("")

    def test_focus_web_input_gives_up_rather_than_race_a_resize(self, backend, lock_path):
        from cli_agent_orchestrator.backends import herdr_backend, herdr_web_view

        view_fd = herdr_web_view.try_lock(lock_path)
        try:
            with (
                patch.object(herdr_backend, "_HERDR_WEB_FOCUS_LOCK_TIMEOUT_S", 0.1),
                pytest.raises(TerminalBackendError, match="focus lock"),
            ):
                self._focus(backend)
        finally:
            herdr_web_view.unlock(view_fd)

    def test_a_failed_focus_releases_the_lock(self, backend, lock_path):
        from cli_agent_orchestrator.backends import herdr_web_view

        with (
            patch.object(backend, "_resolve_workspace_id", side_effect=TerminalBackendError("x")),
            pytest.raises(TerminalBackendError),
        ):
            backend.focus_web_input(json.dumps(["cao-test", "developer-abcd"]))
        fd = herdr_web_view.try_lock(lock_path)
        assert fd is not None
        herdr_web_view.unlock(fd)

    def test_no_state_directory_logs_once_and_lets_input_through(self, backend, caplog):
        """The views do not move the focus without the lock, so input stays safe."""
        with patch(
            "cli_agent_orchestrator.backends.herdr_web_view.focus_lock_path", return_value=None
        ):
            self._focus(backend)
            self._focus(backend)
        warnings = [r for r in caplog.records if "focus lock" in r.getMessage()]
        assert len(warnings) == 1
        assert backend._web_focus_lock_fd is None

    def test_a_lock_file_it_cannot_open_drops_the_frame(self, backend, tmp_path):
        """A view may still hold the lock, so the focus must not move (review P3)."""
        path = str(tmp_path / "missing-dir" / "focus.lock")
        with (
            patch(
                "cli_agent_orchestrator.backends.herdr_web_view.focus_lock_path",
                return_value=path,
            ),
            patch.object(backend, "_run_herdr") as run,
            pytest.raises(TerminalBackendError, match="focus lock unusable"),
        ):
            backend.focus_web_input(json.dumps(["cao-test", "developer-abcd"]))
        run.assert_not_called()

    def test_release_without_a_turn_is_harmless(self, backend):
        backend.release_web_input("")
        backend.release_web_input("")

    def test_prepare_web_attach_propagates_tab_not_found(self, backend):
        """Browser attachment propagates a missing requested Herdr tab."""
        error = TerminalNotFoundError("cao-test:missing-window")

        with (
            patch.object(backend, "_resolve_workspace_id", return_value="w1"),
            patch.object(backend, "_resolve_tab_id", side_effect=error),
            pytest.raises(TerminalNotFoundError) as exc_info,
        ):
            backend.prepare_web_attach("cao-test", "missing-window")

        assert exc_info.value is error

    @patch("subprocess.run")
    def test_create_session_calls_workspace_create(self, mock_run, backend):
        """create_session should call herdr workspace create with --label and native --env."""
        # Include root_pane.pane_id so _parse_new_pane_id succeeds and the pane
        # cache is seeded directly from the create response (no list scan needed).
        ws_create_resp = _completed(
            json.dumps(
                {
                    "id": "cli:workspace:create",
                    "result": {
                        "workspace_id": "w_new",
                        "root_pane": {
                            "pane_id": "w_new-1",
                            "workspace_id": "w_new",
                            "tab_id": "tab-0",
                        },
                        "type": "workspace_created",
                    },
                }
            )
        )
        mock_run.side_effect = [
            ws_create_resp,  # workspace create
            _completed(),  # tab rename (root tab labeled with window_name)
        ]

        backend.create_session("cao-myproj", "window-0", "tid1", "/home/user/project")

        # First call should be workspace create, carrying env natively via --env
        cmd = mock_run.call_args_list[0][0][0]
        assert cmd[:3] == ["herdr", "--session", "cao"]
        assert "workspace" in cmd
        assert "create" in cmd
        assert "--label" in cmd
        assert "cao-myproj" in cmd
        assert "--cwd" in cmd
        assert "/home/user/project" in cmd
        # Env is injected natively as --env KEY=VALUE argv pairs (no send-text).
        assert "--env" in cmd
        assert "CAO_TERMINAL_ID=tid1" in cmd
        assert "CAO_SESSION_NAME=cao-myproj" in cmd

    @staticmethod
    def _workspace_create_resp():
        """workspace create response carrying a root pane_id for cache seeding."""
        return _completed(
            json.dumps(
                {
                    "id": "cli:workspace:create",
                    "result": {
                        "workspace_id": "w_new",
                        "root_pane": {
                            "pane_id": "w_new-1",
                            "workspace_id": "w_new",
                            "tab_id": "tab-0",
                        },
                        "type": "workspace_created",
                    },
                }
            )
        )

    @patch("subprocess.run")
    def test_create_session_forwards_extra_env(self, mock_run, backend):
        """extra_env from cao launch --env is forwarded natively as --env argv pairs."""
        mock_run.side_effect = [
            self._workspace_create_resp(),  # workspace create
            _completed(),  # tab rename
        ]

        backend.create_session(
            "cao-myproj",
            "window-0",
            "tid1",
            "/home/user/project",
            extra_env={"AWS_REGION": "us-west-2", "MNEMOSYNE_DIR": "/root/mn"},
        )

        cmd = mock_run.call_args_list[0][0][0]
        assert "AWS_REGION=us-west-2" in cmd
        assert "MNEMOSYNE_DIR=/root/mn" in cmd
        # CAO identity vars still present
        assert "CAO_TERMINAL_ID=tid1" in cmd

    @patch("subprocess.run")
    def test_create_session_drops_blocked_and_oversized_env(self, mock_run, backend):
        """Blocked-prefix and oversized extra_env values are filtered out (tmux parity)."""
        mock_run.side_effect = [
            self._workspace_create_resp(),
            _completed(),
        ]

        backend.create_session(
            "cao-myproj",
            "window-0",
            "tid1",
            "/home/user/project",
            extra_env={
                "CLAUDE_SECRET": "x",  # blocked prefix
                "BIG": "x" * 2048,  # at the 2048-byte cap -> dropped
                "OK": "kept",
            },
        )

        cmd = mock_run.call_args_list[0][0][0]
        joined = " ".join(cmd)
        assert "CLAUDE_SECRET" not in joined
        assert "BIG=" not in joined
        assert "OK=kept" in cmd

    @patch("subprocess.run")
    def test_create_session_env_value_is_single_argv_token(self, mock_run, backend):
        """Native --env passes each value as one literal argv token (no shell, no quoting).

        Under the former shell ``export`` path a value containing a space needed
        ``shlex.quote`` to avoid word-splitting/injection. With native --env the
        value is a single argv element handed to subprocess with shell=False, so
        it travels verbatim and cannot break out — the injection surface is gone.
        """
        mock_run.side_effect = [
            self._workspace_create_resp(),
            _completed(),
        ]

        backend.create_session(
            "cao-myproj",
            "window-0",
            "tid1",
            "/home/user/project",
            extra_env={"AWS_PROFILE": "my profile"},
        )

        cmd = mock_run.call_args_list[0][0][0]
        # The space-containing value is one argv token, unquoted, and never
        # wrapped in a shell ``export`` statement.
        assert "AWS_PROFILE=my profile" in cmd
        assert not any("export" in tok for tok in cmd)

    @patch("subprocess.run")
    def test_create_session_rejects_metachar_env_value_on_herdr(self, mock_run, backend):
        """Documents the intentional fail-closed divergence from tmux: herdr env
        values must be sanitizer-safe (no shell metacharacters).

        The value ``p@ss$word`` contains ``$``, which the herdr arg sanitizer
        (_SAFE_ARG_RE) rejects. _run_herdr wraps the sanitizer's ValueError as a
        TerminalBackendError, so create_session raises before ever reaching
        subprocess.run for the workspace create. The tmux backend, by contrast,
        would accept the same value. Keeping herdr strict is a deliberate,
        safety-conservative choice, and this test pins it so it can't silently
        change.
        """
        # create should not even reach subprocess for the workspace create if the
        # env value is rejected during arg sanitization.
        with pytest.raises((ValueError, TerminalBackendError)):
            backend.create_session("cao-x", "win-0", "tid1", "/tmp", extra_env={"TOK": "p@ss$word"})
        mock_run.assert_not_called()

    @patch("subprocess.run")
    def test_create_window_forwards_extra_env(self, mock_run, backend):
        """create_window threads extra_env into the injected exports too."""
        ws = [{"label": "cao-test", "workspace_id": "w1"}]
        tab_create_resp = _completed(
            json.dumps(
                {
                    "id": "cli:tab:create",
                    "result": {
                        "root_pane": {
                            "pane_id": "w1-2",
                            "workspace_id": "w1",
                            "tab_id": "tab-1",
                        },
                        "type": "tab_created",
                    },
                }
            )
        )
        mock_run.side_effect = [
            _completed(_make_workspace_list_response(ws)),  # _resolve_workspace_id
            tab_create_resp,  # tab create (carries --env natively)
        ]

        backend.create_window(
            "cao-test",
            "window-1",
            "tid2",
            extra_env={"AWS_REGION": "eu-central-1"},
        )

        tab_create_call = next(c[0][0] for c in mock_run.call_args_list if "create" in c[0][0])
        assert "--env" in tab_create_call
        assert "AWS_REGION=eu-central-1" in tab_create_call
        # CAO identity vars ride along on the same tab create argv.
        assert "CAO_TERMINAL_ID=tid2" in tab_create_call

    @patch("subprocess.run")
    def test_kill_session_calls_workspace_close(self, mock_run, backend):
        """kill_session resolves workspace_id, closes it, and confirms absence."""
        ws = [{"label": "cao-test", "workspace_id": "w_abc123"}]
        mock_run.side_effect = [
            _completed(_make_workspace_list_response(ws)),  # _resolve_workspace_id
            _completed(),  # workspace close
            _completed(_make_workspace_list_response([])),  # post-close confirmation
        ]

        result = backend.kill_session("cao-test")

        assert result is True
        close_call = mock_run.call_args_list[1][0][0]
        assert "workspace" in close_call
        assert "close" in close_call
        assert "w_abc123" in close_call
        assert "--label" not in close_call
        confirm_call = mock_run.call_args_list[2][0][0]
        assert "workspace" in confirm_call
        assert "list" in confirm_call
        assert "cao-test" not in backend._workspace_cache

    @patch("subprocess.run")
    def test_kill_session_returns_false_when_workspace_still_present(self, mock_run, backend):
        """kill_session returns False when close exits 0 but workspace stays listed (#2241)."""
        ws = [{"label": "cao-test", "workspace_id": "w_abc123"}]
        mock_run.side_effect = [
            _completed(_make_workspace_list_response(ws)),  # _resolve_workspace_id
            _completed(),  # workspace close reports success
            _completed(_make_workspace_list_response(ws)),  # still listed!
        ]

        assert backend.kill_session("cao-test") is False
        assert "cao-test" not in backend._workspace_cache

    @patch("subprocess.run")
    def test_kill_session_returns_false_when_post_close_check_fails(self, mock_run, backend):
        """kill_session returns False when post-close workspace list fails (#2241)."""
        ws = [{"label": "cao-test", "workspace_id": "w_abc123"}]
        failed = _completed(returncode=1)
        failed.stderr = "daemon unavailable"
        mock_run.side_effect = [
            _completed(_make_workspace_list_response(ws)),  # _resolve_workspace_id
            _completed(),  # workspace close reports success
            failed,  # cannot confirm
        ]

        assert backend.kill_session("cao-test") is False
        assert "cao-test" not in backend._workspace_cache

    @patch("subprocess.run")
    def test_send_keys_calls_send_text_then_enter(self, mock_run, backend):
        """send_keys should call pane send-text then pane send-keys Enter."""
        # Resolution path: workspace list + tab list + pane list (3 calls)
        ws = [{"label": "cao-test", "workspace_id": "w1"}]
        tabs = [{"tab_id": "tab-0", "workspace_id": "w1", "label": "window-0"}]
        panes = [{"tab_id": "tab-0", "pane_id": "w1-1", "workspace_id": "w1"}]

        mock_run.side_effect = [
            _completed(_make_workspace_list_response(ws)),  # workspace list
            _completed(_make_tab_list_response(tabs)),  # tab list
            _completed(_make_pane_list_response(panes)),  # pane list
            _completed(),  # send-text
            _completed(),  # send-keys Enter
        ]

        backend.send_keys("cao-test", "window-0", "hello world", enter_count=1)

        calls = [c[0][0] for c in mock_run.call_args_list]
        # After the 3 resolution calls: send-text then send-keys Enter
        assert "send-text" in calls[-2]
        assert "hello world" in calls[-2]
        assert "send-keys" in calls[-1]
        assert "Enter" in calls[-1]

    @staticmethod
    def _send_keys_responses():
        ws = [{"label": "cao-test", "workspace_id": "w1"}]
        tabs = [{"tab_id": "tab-0", "workspace_id": "w1", "label": "window-0"}]
        panes = [{"tab_id": "tab-0", "pane_id": "w1-1", "workspace_id": "w1"}]
        return [
            _completed(_make_workspace_list_response(ws)),
            _completed(_make_tab_list_response(tabs)),
            _completed(_make_pane_list_response(panes)),
            _completed(),  # send-text
            _completed(),  # send-keys Enter
        ]

    @patch("subprocess.run")
    def test_send_keys_pre_write_hook_fires_immediately_before_send_text(self, mock_run, backend):
        """The pane lookup only reads, so the hook runs once, right before send-text (#709)."""
        mock_run.side_effect = self._send_keys_responses()
        calls_at_hook_time = []

        backend.send_keys(
            "cao-test",
            "window-0",
            "hello world",
            pre_write_hook=lambda: calls_at_hook_time.append(mock_run.call_count),
        )

        # The 3 resolution calls have run; send-text is the 4th.
        assert calls_at_hook_time == [3]
        assert "send-text" in mock_run.call_args_list[3][0][0]

    @patch("subprocess.run")
    def test_send_keys_without_pre_write_hook_is_unchanged(self, mock_run, backend):
        mock_run.side_effect = self._send_keys_responses()

        backend.send_keys("cao-test", "window-0", "hello world")

        assert mock_run.call_count == 5

    @patch("subprocess.run")
    def test_send_keys_force_bracketed_wraps_when_pane_runs_a_real_tui(self, mock_run, backend):
        ws = [{"label": "cao-test", "workspace_id": "w1"}]
        tabs = [{"tab_id": "tab-0", "workspace_id": "w1", "label": "window-0"}]
        panes = [{"tab_id": "tab-0", "pane_id": "w1-1", "workspace_id": "w1"}]

        mock_run.side_effect = [
            _completed(_make_workspace_list_response(ws)),
            _completed(_make_tab_list_response(tabs)),
            _completed(_make_pane_list_response(panes)),
            _completed(),  # send-text
            _completed(),  # send-keys Enter
        ]

        with patch.object(backend, "get_pane_current_command", return_value="node"):
            backend.send_keys("cao-test", "window-0", "hello world", force_bracketed_paste=True)

        send_text_call = mock_run.call_args_list[-2][0][0]
        text_arg = send_text_call[send_text_call.index("send-text") + 2]
        assert text_arg == "\x1b[200~hello world\x1b[201~"

    @patch("subprocess.run")
    def test_send_keys_force_bracketed_skips_wrap_for_bare_shell(self, mock_run, backend):
        ws = [{"label": "cao-test", "workspace_id": "w1"}]
        tabs = [{"tab_id": "tab-0", "workspace_id": "w1", "label": "window-0"}]
        panes = [{"tab_id": "tab-0", "pane_id": "w1-1", "workspace_id": "w1"}]

        mock_run.side_effect = [
            _completed(_make_workspace_list_response(ws)),
            _completed(_make_tab_list_response(tabs)),
            _completed(_make_pane_list_response(panes)),
            _completed(),  # send-text
            _completed(),  # send-keys Enter
        ]

        with patch.object(backend, "get_pane_current_command", return_value="bash"):
            backend.send_keys(
                "cao-test", "window-0", "claude --continue", force_bracketed_paste=True
            )

        send_text_call = mock_run.call_args_list[-2][0][0]
        text_arg = send_text_call[send_text_call.index("send-text") + 2]
        assert text_arg == "claude --continue"

    @patch("subprocess.run")
    def test_send_keys_non_forced_skips_the_pane_command_probe(self, mock_run, backend):
        """force_bracketed_paste=False (the default) never calls
        get_pane_current_command at all -- no wasted herdr round-trip."""
        ws = [{"label": "cao-test", "workspace_id": "w1"}]
        tabs = [{"tab_id": "tab-0", "workspace_id": "w1", "label": "window-0"}]
        panes = [{"tab_id": "tab-0", "pane_id": "w1-1", "workspace_id": "w1"}]

        mock_run.side_effect = [
            _completed(_make_workspace_list_response(ws)),
            _completed(_make_tab_list_response(tabs)),
            _completed(_make_pane_list_response(panes)),
            _completed(),  # send-text
            _completed(),  # send-keys Enter
        ]

        with patch.object(backend, "get_pane_current_command") as mock_get:
            backend.send_keys("cao-test", "window-0", "hello world")

        mock_get.assert_not_called()

    @patch("subprocess.run")
    def test_send_special_key_enter(self, mock_run, backend):
        """send_special_key with empty string sends Enter."""
        ws = [{"label": "cao-test", "workspace_id": "w1"}]
        tabs = [{"tab_id": "tab-0", "workspace_id": "w1", "label": "window-0"}]
        panes = [{"tab_id": "tab-0", "pane_id": "w1-1", "workspace_id": "w1"}]

        mock_run.side_effect = [
            _completed(_make_workspace_list_response(ws)),
            _completed(_make_tab_list_response(tabs)),
            _completed(_make_pane_list_response(panes)),
            _completed(),  # send-keys Enter
        ]

        backend.send_special_key("cao-test", "window-0", "")

        cmd = mock_run.call_args_list[-1][0][0]
        assert "send-keys" in cmd
        assert "Enter" in cmd

    @patch("subprocess.run")
    def test_get_history_calls_pane_read(self, mock_run, backend):
        """get_history should call herdr pane read with correct flags."""
        ws = [{"label": "cao-test", "workspace_id": "w1"}]
        tabs = [{"tab_id": "tab-0", "workspace_id": "w1", "label": "window-0"}]
        panes = [{"tab_id": "tab-0", "pane_id": "w1-1", "workspace_id": "w1"}]

        mock_run.side_effect = [
            _completed(_make_workspace_list_response(ws)),
            _completed(_make_tab_list_response(tabs)),
            _completed(_make_pane_list_response(panes)),
            _completed(stdout="pane output here"),  # pane read
        ]

        result = backend.get_history("cao-test", "window-0", tail_lines=50)

        assert result == "pane output here"
        cmd = mock_run.call_args_list[-1][0][0]
        assert "pane" in cmd
        assert "read" in cmd
        assert "--lines" in cmd
        assert "50" in cmd

    @patch("subprocess.run")
    def test_get_history_strip_escapes_requests_text_format(self, mock_run, backend):
        """strip_escapes=True maps to herdr's --format text (ANSI stripped)."""
        ws = [{"label": "cao-test", "workspace_id": "w1"}]
        tabs = [{"tab_id": "tab-0", "workspace_id": "w1", "label": "window-0"}]
        panes = [{"tab_id": "tab-0", "pane_id": "w1-1", "workspace_id": "w1"}]

        mock_run.side_effect = [
            _completed(_make_workspace_list_response(ws)),
            _completed(_make_tab_list_response(tabs)),
            _completed(_make_pane_list_response(panes)),
            _completed(stdout="plain text"),  # pane read
        ]

        backend.get_history("cao-test", "window-0", tail_lines=50, strip_escapes=True)

        cmd = mock_run.call_args_list[-1][0][0]
        assert "--format" in cmd
        assert cmd[cmd.index("--format") + 1] == "text"

    @pytest.mark.parametrize("keyword", ["join_wrapped", "input_pane"])
    @patch("subprocess.run")
    def test_get_history_accepts_a_keyword_and_reads_the_same_way(self, mock_run, backend, keyword):
        """Contract parity: herdr has no rejoin flag, and it types into the pane
        that it reads. So these change nothing here rather than raising (a
        TypeError inside the codex startup check, or inside the read of the
        input box, would be swallowed and silently disable them)."""
        ws = [{"label": "cao-test", "workspace_id": "w1"}]
        tabs = [{"tab_id": "tab-0", "workspace_id": "w1", "label": "window-0"}]
        panes = [{"tab_id": "tab-0", "pane_id": "w1-1", "workspace_id": "w1"}]

        mock_run.side_effect = [
            _completed(_make_workspace_list_response(ws)),
            _completed(_make_tab_list_response(tabs)),
            _completed(_make_pane_list_response(panes)),
            _completed(stdout="pane output here"),  # pane read
        ]

        result = backend.get_history("cao-test", "window-0", **{keyword: True})

        assert result == "pane output here"
        cmd = mock_run.call_args_list[-1][0][0]
        assert cmd[-5:] == ["read", "w1-1", "--source", "recent", "--lines", "500"][-5:]

    @patch("subprocess.run")
    def test_get_history_default_omits_format(self, mock_run, backend):
        """strip_escapes=False leaves format unset (herdr default preserved)."""
        ws = [{"label": "cao-test", "workspace_id": "w1"}]
        tabs = [{"tab_id": "tab-0", "workspace_id": "w1", "label": "window-0"}]
        panes = [{"tab_id": "tab-0", "pane_id": "w1-1", "workspace_id": "w1"}]

        mock_run.side_effect = [
            _completed(_make_workspace_list_response(ws)),
            _completed(_make_tab_list_response(tabs)),
            _completed(_make_pane_list_response(panes)),
            _completed(stdout="output"),  # pane read
        ]

        backend.get_history("cao-test", "window-0", tail_lines=50)

        cmd = mock_run.call_args_list[-1][0][0]
        assert "--format" not in cmd

    @patch("subprocess.run")
    def test_get_history_full_history_requests_exactly_what_herdr_can_return(
        self, mock_run, backend
    ):
        """full_history must ask for herdr's read ceiling, no more, no less (#728).

        A flagless ``pane read`` returns a screenful (herdr defaults ``--lines``
        to 80), which is why the deepest rung of get_output's ladder read LESS
        than the 5000-line rung before it. But herdr also clamps every read to
        1000 lines (v0.9.5 ``src/app/api_helpers.rs:117``), so asking for more
        than that is a lie in the argv: the request looks deep and the reply
        is still 1000 lines. Ask for the ceiling itself.
        """
        from cli_agent_orchestrator.constants import HERDR_PANE_READ_MAX_LINES

        ws = [{"label": "cao-test", "workspace_id": "w1"}]
        tabs = [{"tab_id": "tab-0", "workspace_id": "w1", "label": "window-0"}]
        panes = [{"tab_id": "tab-0", "pane_id": "w1-1", "workspace_id": "w1"}]

        mock_run.side_effect = [
            _completed(_make_workspace_list_response(ws)),
            _completed(_make_tab_list_response(tabs)),
            _completed(_make_pane_list_response(panes)),
            _completed(stdout="deep scrollback"),  # pane read
        ]

        backend.get_history("cao-test", "window-0", full_history=True)

        cmd = mock_run.call_args_list[-1][0][0]
        assert "--lines" in cmd, "the deepest rung must name a line count"
        requested = int(cmd[cmd.index("--lines") + 1])
        assert requested == HERDR_PANE_READ_MAX_LINES == backend.max_history_lines

    @patch("subprocess.run")
    def test_get_history_visible_only_requests_bounded_recent_read(self, mock_run, backend):
        """visible_only=True approximates the viewport with a small recent read.

        Pins behaviour that predates mode=screen (the Kiro identity check reads
        this arm); get_screen below reuses the same argv."""
        ws = [{"label": "cao-test", "workspace_id": "w1"}]
        tabs = [{"tab_id": "tab-0", "workspace_id": "w1", "label": "window-0"}]
        panes = [{"tab_id": "tab-0", "pane_id": "w1-1", "workspace_id": "w1"}]

        mock_run.side_effect = [
            _completed(_make_workspace_list_response(ws)),
            _completed(_make_tab_list_response(tabs)),
            _completed(_make_pane_list_response(panes)),
            _completed(stdout="screen content"),
        ]

        result = backend.get_history("cao-test", "window-0", visible_only=True)

        assert result == "screen content"
        cmd = mock_run.call_args_list[-1][0][0]
        assert "--source" in cmd and cmd[cmd.index("--source") + 1] == "recent"
        assert "--lines" in cmd and cmd[cmd.index("--lines") + 1] == "50"

    @patch("subprocess.run")
    def test_get_history_visible_only_with_strip_escapes(self, mock_run, backend):
        """visible_only + strip_escapes produces plain text via --format text.

        Pins behaviour that predates mode=screen: get_history never raised for
        these flags, and still does not."""
        ws = [{"label": "cao-test", "workspace_id": "w1"}]
        tabs = [{"tab_id": "tab-0", "workspace_id": "w1", "label": "window-0"}]
        panes = [{"tab_id": "tab-0", "pane_id": "w1-1", "workspace_id": "w1"}]

        mock_run.side_effect = [
            _completed(_make_workspace_list_response(ws)),
            _completed(_make_tab_list_response(tabs)),
            _completed(_make_pane_list_response(panes)),
            _completed(stdout="plain screen"),
        ]

        result = backend.get_history("cao-test", "window-0", visible_only=True, strip_escapes=True)

        assert result == "plain screen"
        cmd = mock_run.call_args_list[-1][0][0]
        assert "--format" in cmd and cmd[cmd.index("--format") + 1] == "text"

    def _screen_run(self, mock_run, read):
        ws = [{"label": "cao-test", "workspace_id": "w1"}]
        tabs = [{"tab_id": "tab-0", "workspace_id": "w1", "label": "window-0"}]
        panes = [{"tab_id": "tab-0", "pane_id": "w1-1", "workspace_id": "w1"}]
        mock_run.side_effect = [
            _completed(_make_workspace_list_response(ws)),
            _completed(_make_tab_list_response(tabs)),
            _completed(_make_pane_list_response(panes)),
            read,
        ]

    @patch("subprocess.run")
    def test_get_screen_is_the_visible_plain_text_read(self, mock_run, backend):
        self._screen_run(mock_run, _completed(stdout="plain screen"))
        assert backend.get_screen("cao-test", "window-0") == "plain screen"
        cmd = mock_run.call_args_list[-1][0][0]
        assert cmd[cmd.index("--lines") + 1] == "50"
        assert cmd[cmd.index("--format") + 1] == "text"

    @patch("subprocess.run")
    def test_get_screen_of_an_empty_screen_is_empty(self, mock_run, backend):
        self._screen_run(mock_run, _completed(stdout=""))
        assert backend.get_screen("cao-test", "window-0") == ""

    @patch("subprocess.run")
    def test_get_screen_raises_on_a_failed_pane_read(self, mock_run, backend):
        """Copilot on #2048: get_history turns a failed read into "", which mode=screen
        would serve as an empty screen with HTTP 200."""
        self._screen_run(mock_run, _completed(returncode=1))
        with pytest.raises(TerminalBackendError, match="pane read failed"):
            backend.get_screen("cao-test", "window-0")

    @patch("subprocess.run")
    def test_get_history_visible_only_still_returns_empty_on_a_failed_read(self, mock_run, backend):
        """The other visible_only callers (Kiro identity, status monitor) keep their ""."""
        self._screen_run(mock_run, _completed(returncode=1))
        assert backend.get_history("cao-test", "window-0", visible_only=True) == ""

    def test_max_history_lines_is_herdrs_documented_read_clamp(self, backend):
        """The cap get_output clips its ladder to must be the number herdr
        enforces, not CAO's tmux floor: ``lines.min(1000)`` in herdr v0.9.5
        ``src/app/api_helpers.rs:117`` (default 80 at ``:118``)."""
        assert backend.max_history_lines == 1000

    @patch("subprocess.run")
    def test_get_pane_working_directory(self, mock_run, backend):
        """get_pane_working_directory should parse cwd from pane get."""
        ws = [{"label": "cao-test", "workspace_id": "w1"}]
        tabs = [{"tab_id": "tab-0", "workspace_id": "w1", "label": "window-0"}]
        panes = [{"tab_id": "tab-0", "pane_id": "w1-1", "workspace_id": "w1"}]
        pane_info = json.dumps(
            {
                "id": "cli:pane:get",
                "result": {"pane": {"cwd": "/home/user/project"}, "type": "pane_info"},
            }
        )

        mock_run.side_effect = [
            _completed(_make_workspace_list_response(ws)),
            _completed(_make_tab_list_response(tabs)),
            _completed(_make_pane_list_response(panes)),
            _completed(stdout=pane_info),  # pane get
        ]

        result = backend.get_pane_working_directory("cao-test", "window-0")
        assert result == "/home/user/project"

    @pytest.mark.parametrize("field", ["process_info", "pane", None])
    @pytest.mark.parametrize("names", [["bash"], []])
    def test_the_shell_of_a_new_pane_is_read_in_each_shape(self, backend, field, names):
        """herdr 0.9.3 answers with the first one."""
        info = {"foreground_processes": [{"name": name} for name in names]}
        answer = {"result": {field: info} if field else info}
        with (
            patch.object(backend, "_resolve_pane_id_from_window", return_value="w1:p1"),
            patch.object(backend, "_run_herdr", return_value=_completed(stdout=json.dumps(answer))),
        ):
            assert backend.get_pane_shell("s", "w") == (names[0] if names else None)

    def test_the_launch_shell_is_found_by_pid_in_a_foreground_group(self, backend):
        info = {
            "shell_pid": 20,
            "foreground_processes": [{"pid": 10, "name": "awk"}, {"pid": 20, "name": "zsh"}],
        }
        answer = {"result": {"type": "pane_process_info", "process_info": info}}
        with (
            patch.object(backend, "_resolve_pane_id_from_window", return_value="w1:p1"),
            patch.object(backend, "_run_herdr", return_value=_completed(stdout=json.dumps(answer))),
        ):
            assert backend.get_pane_shell("s", "w") == "zsh"

    @pytest.mark.parametrize("case", ["nested-shell", "agent-gone-helper-left"])
    def test_launch_shell_is_unknown_when_its_pid_is_absent(self, backend, case):
        answer = HERDR_ANSWERS[case]
        pane_id = answer["result"]["process_info"]["pane_id"]
        with (
            patch.object(backend, "_resolve_pane_id_from_window", return_value=pane_id),
            patch.object(backend, "_run_herdr", return_value=_completed(stdout=json.dumps(answer))),
        ):
            assert backend.get_pane_shell("s", "w") is None

    @patch("subprocess.run")
    def test_pipe_pane_is_noop(self, mock_run, backend):
        """pipe_pane should be a no-op (no subprocess calls)."""
        backend.pipe_pane("cao-test", "window-0", "/tmp/log.txt")
        mock_run.assert_not_called()

    @patch("subprocess.run")
    def test_stop_pipe_pane_is_noop(self, mock_run, backend):
        """stop_pipe_pane should be a no-op (no subprocess calls)."""
        backend.stop_pipe_pane("cao-test", "window-0")
        mock_run.assert_not_called()


# --- Error Handling ---


class TestHerdrBackendErrors:
    """Verify error wrapping behavior."""

    @patch("subprocess.run")
    def test_nonzero_exit_raises_backend_error(self, mock_run, backend):
        """Non-zero herdr exit should raise TerminalBackendError."""
        mock_run.return_value = _completed(returncode=1)
        mock_run.return_value.stderr = "workspace not found"

        with pytest.raises(TerminalBackendError, match="herdr command failed"):
            backend._run_herdr(["workspace", "close", "--label", "missing"])

    @patch("subprocess.run")
    def test_herdr_not_found_raises_backend_error(self, mock_run, backend):
        """FileNotFoundError from herdr should raise TerminalBackendError."""
        mock_run.side_effect = FileNotFoundError("herdr")

        with pytest.raises(TerminalBackendError, match="herdr CLI not found"):
            backend._run_herdr(["workspace", "list"])


# --- Multi-pane resolution (S-008) ---


class TestMultiPaneResolution:
    """Test _resolve_pane_id_from_window with multiple panes in one workspace."""

    @pytest.fixture
    def backend(self):
        with patch(
            "cli_agent_orchestrator.backends.herdr_backend.os.path.exists", return_value=True
        ):
            yield HerdrBackend(send_delay_ms=0)

    @patch("subprocess.run")
    def test_resolves_correct_pane_via_window_mapping(self, mock_run, backend):
        """With window→terminal mapping, resolves correct pane via fresh tab+pane lookup.

        First call: workspace list (cache miss) + tab list + pane list = 3 subprocess calls.
        Second call: workspace cache hit + tab list + pane list = 2 subprocess calls.
        """
        ws = [{"label": "cao-test", "workspace_id": "w1"}]
        tabs = [
            {"tab_id": "tab-1", "workspace_id": "w1", "label": "developer-abc1"},
            {"tab_id": "tab-2", "workspace_id": "w1", "label": "developer-abc2"},
        ]
        panes = [
            {"tab_id": "tab-1", "pane_id": "w1-1", "workspace_id": "w1"},
            {"tab_id": "tab-2", "pane_id": "w1-2", "workspace_id": "w1"},
        ]

        mock_run.side_effect = [
            _completed(_make_workspace_list_response(ws)),  # workspace list (cache miss)
            _completed(_make_tab_list_response(tabs)),  # tab list
            _completed(_make_pane_list_response(panes)),  # pane list
            # second call: workspace cache hit, so only tab + pane needed
            _completed(_make_tab_list_response(tabs)),
            _completed(_make_pane_list_response(panes)),
        ]

        assert backend._resolve_pane_id_from_window("cao-test", "developer-abc1") == "w1-1"
        assert backend._resolve_pane_id_from_window("cao-test", "developer-abc2") == "w1-2"

    @patch("subprocess.run")
    def test_wrong_window_raises_not_found(self, mock_run, backend):
        """A tab with no matching pane raises TerminalNotFoundError keyed on session:window."""
        ws = [{"label": "cao-test", "workspace_id": "w1"}]
        # Tab exists but no panes match its tab_id
        tabs = [{"tab_id": "tab-x", "workspace_id": "w1", "label": "unknown-win"}]
        panes = [{"tab_id": "tab-other", "pane_id": "w1-1", "workspace_id": "w1"}]

        mock_run.side_effect = [
            _completed(_make_workspace_list_response(ws)),
            _completed(_make_tab_list_response(tabs)),
            _completed(_make_pane_list_response(panes)),
        ]

        with pytest.raises(TerminalNotFoundError, match="cao-test:unknown-win"):
            backend._resolve_pane_id_from_window("cao-test", "unknown-win")

    @patch("subprocess.run")
    def test_no_matching_tab_raises_not_found(self, mock_run, backend):
        """No tab for the window: _resolve_tab_id raises TerminalBackendError, which is
        re-raised as TerminalNotFoundError keyed on session:window. No silent fallback to
        an arbitrary pane in the workspace."""
        ws = [{"label": "cao-test", "workspace_id": "w1"}]
        # Tabs exist in the workspace but none match the requested window label
        tabs = [{"tab_id": "tab-other", "workspace_id": "w1", "label": "some-other-window"}]

        mock_run.side_effect = [
            _completed(_make_workspace_list_response(ws)),
            _completed(_make_tab_list_response(tabs)),
        ]

        with pytest.raises(TerminalNotFoundError, match="cao-test:unmapped-window"):
            backend._resolve_pane_id_from_window("cao-test", "unmapped-window")

    @patch("subprocess.run")
    def test_three_terminals_each_resolves_correctly(self, mock_run, backend):
        """Three terminals each resolve to their distinct pane via fresh tab+pane lookup.

        First call: workspace list (cache miss) + tab + pane = 3 calls.
        Second/third calls: workspace cache hit + tab + pane = 2 calls each.
        Total: 7 subprocess calls.
        """
        ws = [{"label": "cao-proj", "workspace_id": "w5"}]
        tabs = [
            {"tab_id": "tab-c", "workspace_id": "w5", "label": "conductor-a1"},
            {"tab_id": "tab-w", "workspace_id": "w5", "label": "worker-b2"},
            {"tab_id": "tab-r", "workspace_id": "w5", "label": "reviewer-c3"},
        ]
        panes = [
            {"tab_id": "tab-c", "pane_id": "w5-1", "workspace_id": "w5"},
            {"tab_id": "tab-w", "pane_id": "w5-2", "workspace_id": "w5"},
            {"tab_id": "tab-r", "pane_id": "w5-3", "workspace_id": "w5"},
        ]

        mock_run.side_effect = [
            _completed(_make_workspace_list_response(ws)),  # workspace list (cache miss)
            _completed(_make_tab_list_response(tabs)),
            _completed(_make_pane_list_response(panes)),
            # second + third calls: workspace cache hit
            _completed(_make_tab_list_response(tabs)),
            _completed(_make_pane_list_response(panes)),
            _completed(_make_tab_list_response(tabs)),
            _completed(_make_pane_list_response(panes)),
        ]

        assert backend._resolve_pane_id_from_window("cao-proj", "conductor-a1") == "w5-1"
        assert backend._resolve_pane_id_from_window("cao-proj", "worker-b2") == "w5-2"
        assert backend._resolve_pane_id_from_window("cao-proj", "reviewer-c3") == "w5-3"

    @patch("subprocess.run")
    def test_resolve_pane_id_from_window_always_does_fresh_lookup(self, mock_run, backend):
        """Calling _resolve_pane_id_from_window twice returns fresh results each call,
        even when pane_id shifts between calls (simulates post-deletion renumbering).

        First call: workspace list (cache miss) + tab list + pane list = 3 subprocess calls.
        Second call: workspace cache hit + tab list + pane list = 2 subprocess calls.
        Total: 5 subprocess calls.
        """
        ws = [{"label": "cao-test", "workspace_id": "w1"}]
        tabs = [{"tab_id": "tab-1", "workspace_id": "w1", "label": "window-0"}]
        # First call: pane_id is w1-3; second call: pane_id shifted to w1-2
        first_panes = [{"tab_id": "tab-1", "pane_id": "w1-3", "workspace_id": "w1"}]
        second_panes = [{"tab_id": "tab-1", "pane_id": "w1-2", "workspace_id": "w1"}]

        mock_run.side_effect = [
            _completed(_make_workspace_list_response(ws)),  # workspace list (cache miss)
            _completed(_make_tab_list_response(tabs)),
            _completed(_make_pane_list_response(first_panes)),
            # second call: workspace cache hit, so only tab + pane
            _completed(_make_tab_list_response(tabs)),
            _completed(_make_pane_list_response(second_panes)),
        ]

        first_result = backend._resolve_pane_id_from_window("cao-test", "window-0")
        second_result = backend._resolve_pane_id_from_window("cao-test", "window-0")

        assert first_result == "w1-3"
        assert second_result == "w1-2"
        # 3 calls (first) + 2 calls (second, workspace cached) = 5 total
        assert mock_run.call_count == 5

    @patch("subprocess.run")
    def test_resolve_pane_id_from_window_uses_tab_id(self, mock_run, backend):
        """When multiple panes exist in the workspace, the correct one is returned by
        matching tab_id (not just the first pane in workspace order)."""
        ws = [{"label": "cao-test", "workspace_id": "w1"}]
        tabs = [
            {"tab_id": "tab-other", "workspace_id": "w1", "label": "other-window"},
            {"tab_id": "tab-target", "workspace_id": "w1", "label": "target-window"},
        ]
        # target pane appears second — a first-pane-wins strategy would return wrong result
        panes = [
            {"tab_id": "tab-other", "pane_id": "w1-1", "workspace_id": "w1"},
            {"tab_id": "tab-target", "pane_id": "w1-2", "workspace_id": "w1"},
        ]

        mock_run.side_effect = [
            _completed(_make_workspace_list_response(ws)),
            _completed(_make_tab_list_response(tabs)),
            _completed(_make_pane_list_response(panes)),
        ]

        result = backend._resolve_pane_id_from_window("cao-test", "target-window")
        assert result == "w1-2"


# --- Durable snapshot-backed pane_id map ---


def test_get_pane_id_fresh_map_hit_skips_refresh(monkeypatch):
    import time as _t

    from cli_agent_orchestrator.backends.herdr_backend import HerdrBackend

    backend = HerdrBackend.__new__(HerdrBackend)
    backend._herdr_session = "cao"
    backend._pane_cache = {}
    backend._pane_id_map = {"term_a": "w1:p1"}
    backend._pane_id_map_ts = _t.time()  # fresh
    called = {"n": 0}
    monkeypatch.setattr(
        backend, "_refresh_pane_id_map", lambda: called.__setitem__("n", called["n"] + 1)
    )
    assert backend.get_pane_id("term_a") == "w1:p1"
    assert called["n"] == 0  # fresh hit, no refresh


def test_get_pane_id_stale_map_refreshes(monkeypatch):
    """A real herdr restart = populated-but-stale map. The TTL must expire the
    stale entry and trigger a refresh that returns the new pane_id."""
    from cli_agent_orchestrator.backends.herdr_backend import HerdrBackend

    backend = HerdrBackend.__new__(HerdrBackend)
    backend._herdr_session = "cao"
    backend._pane_cache = {}
    backend._pane_id_map = {"term_a": "w1:p1"}  # stale id from before restart
    backend._pane_id_map_ts = 0.0  # far in the past => stale (> TTL)

    def fake_refresh():
        # A successful refresh rebuilds the map AND stamps the timestamp fresh
        # (mirrors the real _refresh_pane_id_map success path).
        backend._pane_id_map = {"term_a": "w2:p5"}  # fresh id post-restart
        backend._pane_id_map_ts = time.time()

    monkeypatch.setattr(backend, "_refresh_pane_id_map", fake_refresh)

    # Stale hit must NOT be returned; refresh fires and yields the new id.
    assert backend.get_pane_id("term_a") == "w2:p5"


def test_get_pane_id_failed_refresh_does_not_return_stale_entry(monkeypatch):
    """P2: if refresh FAILS (map + ts left unchanged), an already-expired entry
    must NOT be returned — get_pane_id must fall through to the label fallback,
    not hand back the stale pane the TTL just judged too old."""
    from cli_agent_orchestrator.backends.herdr_backend import HerdrBackend

    backend = HerdrBackend.__new__(HerdrBackend)
    backend._herdr_session = "cao"
    backend._pane_cache = {}
    backend._pane_id_map = {"term_a": "stale:pane"}  # expired entry
    backend._pane_id_map_ts = 0.0  # far past => stale

    # Failed refresh: real _refresh_pane_id_map preserves map + ts on failure.
    monkeypatch.setattr(backend, "_refresh_pane_id_map", lambda: None)
    # Label fallback resolves the true current pane.
    monkeypatch.setattr(backend, "_resolve_pane_id_from_window", lambda s, w: "w9:p9")

    result = backend.get_pane_id("term_a", session_name="cao-x", window_name="win-0")
    assert result == "w9:p9"  # NOT "stale:pane"


def test_refresh_pane_id_map_builds_from_snapshot(backend):
    """Direct coverage of the real parse path + `api snapshot` invocation."""
    snap = {
        "id": "cli:api:snapshot",
        "result": {
            "snapshot": {
                "panes": [
                    {"pane_id": "w1:p1", "terminal_id": "term_a"},
                    {"pane_id": "w1:p2", "terminal_id": "term_b"},
                    {"pane_id": "w1:p3"},  # missing terminal_id -> skipped
                ]
            }
        },
    }
    with patch.object(backend, "_run_herdr", return_value=_completed(json.dumps(snap))) as mock_run:
        backend._refresh_pane_id_map()
    assert backend._pane_id_map == {"term_a": "w1:p1", "term_b": "w1:p2"}
    assert backend._pane_id_map_ts > 0
    # invoked `api snapshot`
    assert mock_run.call_args[0][0] == ["api", "snapshot"]


def test_refresh_pane_id_map_survives_error(backend):
    """A failing/raising snapshot leaves the map and ts unchanged, no raise."""
    backend._pane_id_map = {"term_x": "w9:p9"}
    backend._pane_id_map_ts = 0.0
    from cli_agent_orchestrator.backends.base import TerminalBackendError

    with patch.object(backend, "_run_herdr", side_effect=TerminalBackendError("timeout")):
        backend._refresh_pane_id_map()  # must not raise
    assert backend._pane_id_map == {"term_x": "w9:p9"}  # unchanged


# --- Session socket path ---


class TestSessionSocketPath:
    """Test _session_socket_path for named and default sessions."""

    @patch.dict("os.environ", {"XDG_CONFIG_HOME": "/custom/config"})
    def test_named_session_uses_subdir(self):
        """Named session should produce <config_home>/herdr/<name>/herdr.sock."""
        with patch(
            "cli_agent_orchestrator.backends.herdr_backend.os.path.exists", return_value=True
        ):
            b = HerdrBackend(herdr_session="cao")
        assert b._session_socket_path() == "/custom/config/herdr/sessions/cao/herdr.sock"

    @patch.dict("os.environ", {"XDG_CONFIG_HOME": "/custom/config"})
    def test_default_session_uses_flat_path(self):
        """'default' session should produce <config_home>/herdr/herdr.sock (no subdir)."""
        with patch(
            "cli_agent_orchestrator.backends.herdr_backend.os.path.exists", return_value=True
        ):
            b = HerdrBackend(herdr_session="default")
        assert b._session_socket_path() == "/custom/config/herdr/herdr.sock"

    @patch.dict("os.environ", {"XDG_CONFIG_HOME": "/custom/config"})
    def test_arbitrary_session_name(self):
        """An arbitrary session name should appear as a subdirectory."""
        with patch(
            "cli_agent_orchestrator.backends.herdr_backend.os.path.exists", return_value=True
        ):
            b = HerdrBackend(herdr_session="my-workspace")
        assert b._session_socket_path() == "/custom/config/herdr/sessions/my-workspace/herdr.sock"


# --- Ensure session running ---


class TestEnsureSessionRunning:
    """Test _ensure_session_running startup logic."""

    def test_does_nothing_when_socket_exists(self):
        """If socket already exists, no Popen should be called."""
        with patch(
            "cli_agent_orchestrator.backends.herdr_backend.os.path.exists", return_value=True
        ):
            with patch("subprocess.Popen") as mock_popen:
                HerdrBackend(herdr_session="cao")
        mock_popen.assert_not_called()

    def test_starts_server_when_socket_absent(self):
        """If socket is absent, Popen should be called with herdr server args."""
        # Socket absent initially, then appears after first poll.
        exists_sequence = [False, True]

        def exists_side_effect(path):
            return exists_sequence.pop(0) if exists_sequence else True

        with patch(
            "cli_agent_orchestrator.backends.herdr_backend.os.path.exists",
            side_effect=exists_side_effect,
        ):
            with patch("subprocess.Popen") as mock_popen:
                with patch("time.sleep"):
                    HerdrBackend(herdr_session="cao")

        mock_popen.assert_called_once()
        cmd = mock_popen.call_args[0][0]
        assert cmd == ["herdr", "--session", "cao", "server"]

    def test_refuses_missing_socket_when_auto_start_disabled(self):
        """A system-managed server must never be spawned by this backend."""
        with patch(
            "cli_agent_orchestrator.backends.herdr_backend.os.path.exists",
            return_value=False,
        ):
            with patch("subprocess.Popen") as mock_popen:
                with pytest.raises(TerminalBackendError) as exc_info:
                    HerdrBackend(herdr_session="systemd-cao", auto_start=False)

        assert (
            str(exc_info.value)
            == "herdr isn't running for session 'systemd-cao', and terminal.herdr_auto_start is false. "
            "Start the herdr server that owns this session (for example, its systemd service), "
            "then retry."
        )
        mock_popen.assert_not_called()

    def test_logs_warning_when_socket_never_appears(self):
        """If socket never appears within 15s, a warning is logged and no error raised."""
        # Simulate clock: first call returns 0.0 (sets deadline=15.0),
        # all subsequent calls return 16.0 (past deadline, exits loop).
        # Using a counter so exhaustion from logging internals is not an issue.
        call_count = {"n": 0}

        def fake_time():
            call_count["n"] += 1
            return 0.0 if call_count["n"] == 1 else 16.0

        with patch(
            "cli_agent_orchestrator.backends.herdr_backend.os.path.exists",
            return_value=False,
        ):
            with patch("subprocess.Popen"):
                with patch("cli_agent_orchestrator.backends.herdr_backend.time.sleep"):
                    with patch(
                        "cli_agent_orchestrator.backends.herdr_backend.time.time",
                        side_effect=fake_time,
                    ):
                        # Should not raise
                        HerdrBackend(herdr_session="cao")


# --- create_window window_shell ---


class TestCreateWindowWindowShell:
    """Verify create_window handles window_shell correctly."""

    @patch("time.sleep")
    @patch("subprocess.run")
    def test_create_window_with_window_shell(self, mock_run, mock_sleep, backend):
        """When window_shell is provided, pane run is called after a 0.5s sleep."""
        ws = [{"label": "cao-test", "workspace_id": "w1"}]
        tab_create_resp = _completed(
            json.dumps(
                {
                    "id": "cli:tab:create",
                    "result": {
                        "root_pane": {"pane_id": "w1-5", "workspace_id": "w1"},
                        "type": "tab_created",
                    },
                }
            )
        )
        mock_run.side_effect = [
            _completed(_make_workspace_list_response(ws)),  # _resolve_workspace_id
            tab_create_resp,  # tab create (env injected natively via --env)
            _completed(),  # pane run
        ]

        backend.create_window(
            "cao-test",
            "restored-win",
            "tid99",
            "/home/user",
            window_shell="cat '/path/file'; exec /bin/bash -l",
        )

        mock_sleep.assert_called_once_with(0.5)
        pane_run_call = mock_run.call_args_list[-1][0][0]
        assert "pane" in pane_run_call
        assert "run" in pane_run_call
        assert "w1-5" in pane_run_call
        assert "cat '/path/file'; exec /bin/bash -l" in pane_run_call

    @patch("time.sleep")
    @patch("subprocess.run")
    def test_create_window_window_shell_failure_is_nonfatal(self, mock_run, mock_sleep, backend):
        """If pane run raises, create_window still returns window_name without raising."""
        ws = [{"label": "cao-test", "workspace_id": "w1"}]
        tab_create_resp = _completed(
            json.dumps(
                {
                    "id": "cli:tab:create",
                    "result": {
                        "root_pane": {"pane_id": "w1-6", "workspace_id": "w1"},
                        "type": "tab_created",
                    },
                }
            )
        )
        pane_run_fail = _completed(returncode=1)
        pane_run_fail.stderr = "pane not found"
        mock_run.side_effect = [
            _completed(_make_workspace_list_response(ws)),  # _resolve_workspace_id
            tab_create_resp,  # tab create (env injected natively via --env)
            pane_run_fail,  # pane run (fails)
        ]

        result = backend.create_window(
            "cao-test",
            "restored-win",
            "tid99",
            "/home/user",
            window_shell="exec /bin/bash -l",
        )

        assert result == "restored-win"


# --- get_native_status() mapping ---


class TestGetNativeStatus:
    """Verify get_native_status() returns correct TerminalStatus for all herdr states."""

    from cli_agent_orchestrator.models.terminal import TerminalStatus as _TS

    def _make_pane_get_response(self, agent_status: str) -> str:
        return json.dumps(
            {
                "id": "cli:pane:get",
                "result": {
                    "pane": {"pane_id": "w1-1", "agent_status": agent_status},
                    "type": "pane_info",
                },
            }
        )

    def _setup_fresh_resolution(self, backend):
        """Pre-populate the workspace cache for tests.

        _resolve_pane_id_from_window performs fresh tab+pane lookups. Pre-populating
        the workspace cache (which has a TTL and is stable) means tests only need to
        mock tab list, pane list, and pane get — not workspace list as well.
        """
        backend._workspace_cache["s"] = ("w1", time.time())

    def _make_resolution_side_effects(self, pane_get_response):
        """Build the mock side_effect sequence for a fresh resolution + pane get call."""
        tabs = [{"tab_id": "tab-1", "workspace_id": "w1", "label": "w"}]
        panes = [{"tab_id": "tab-1", "pane_id": "w1-1", "workspace_id": "w1"}]
        return [
            _completed(_make_tab_list_response(tabs)),  # tab list
            _completed(_make_pane_list_response(panes)),  # pane list
            pane_get_response,  # pane get
        ]

    @patch("subprocess.run")
    def test_working_returns_processing(self, mock_run, backend):
        self._setup_fresh_resolution(backend)
        mock_run.side_effect = self._make_resolution_side_effects(
            _completed(self._make_pane_get_response("working"))
        )

        from cli_agent_orchestrator.models.terminal import TerminalStatus

        result = backend.get_native_status("s", "w")
        assert result == TerminalStatus.PROCESSING

    @patch("subprocess.run")
    def test_blocked_returns_waiting_user_answer(self, mock_run, backend):
        self._setup_fresh_resolution(backend)
        mock_run.side_effect = self._make_resolution_side_effects(
            _completed(self._make_pane_get_response("blocked"))
        )

        from cli_agent_orchestrator.models.terminal import TerminalStatus

        result = backend.get_native_status("s", "w")
        assert result == TerminalStatus.WAITING_USER_ANSWER

    @patch("subprocess.run")
    def test_done_returns_completed(self, mock_run, backend):
        self._setup_fresh_resolution(backend)
        mock_run.side_effect = self._make_resolution_side_effects(
            _completed(self._make_pane_get_response("done"))
        )

        from cli_agent_orchestrator.models.terminal import TerminalStatus

        result = backend.get_native_status("s", "w")
        assert result == TerminalStatus.COMPLETED

    @patch("subprocess.run")
    def test_idle_returns_idle(self, mock_run, backend):
        self._setup_fresh_resolution(backend)
        mock_run.side_effect = self._make_resolution_side_effects(
            _completed(self._make_pane_get_response("idle"))
        )

        from cli_agent_orchestrator.models.terminal import TerminalStatus

        result = backend.get_native_status("s", "w")
        assert result == TerminalStatus.IDLE

    @patch("subprocess.run")
    def test_unknown_returns_none(self, mock_run, backend):
        """herdr 'unknown' -> None (not ERROR): a wrapped exec launch hides the
        agent CLI, so herdr never registers it and reports 'unknown' for a
        healthy pane. None lets the caller resolve status another way."""
        self._setup_fresh_resolution(backend)
        mock_run.side_effect = self._make_resolution_side_effects(
            _completed(self._make_pane_get_response("unknown"))
        )

        result = backend.get_native_status("s", "w")
        assert result is None

    @patch("subprocess.run")
    def test_unrecognized_status_returns_none(self, mock_run, backend):
        """Any agent_status herdr may add later that CAO does not map -> None,
        same as 'unknown' (never leaks through as a bogus status)."""
        self._setup_fresh_resolution(backend)
        mock_run.side_effect = self._make_resolution_side_effects(
            _completed(self._make_pane_get_response("some-future-state"))
        )

        result = backend.get_native_status("s", "w")
        assert result is None

    @patch("subprocess.run")
    def test_command_failure_returns_none(self, mock_run, backend):
        self._setup_fresh_resolution(backend)
        pane_get_fail = _completed(returncode=1)
        mock_run.side_effect = self._make_resolution_side_effects(pane_get_fail)

        result = backend.get_native_status("s", "w")
        assert result is None


# --- Tests for _sanitize_herdr_args (security boundary) ---


class TestSanitizeHerdrArgs:
    """Tests for the argument validation/sanitization gate."""

    def test_happy_path_workspace_create(self):
        from cli_agent_orchestrator.backends.herdr_backend import _sanitize_herdr_args

        result = _sanitize_herdr_args(["workspace", "create", "--label", "my-session"])
        assert result == ["workspace", "create", "--label", "my-session"]

    def test_happy_path_pane_list(self):
        from cli_agent_orchestrator.backends.herdr_backend import _sanitize_herdr_args

        result = _sanitize_herdr_args(["pane", "list"])
        assert result == ["pane", "list"]

    def test_happy_path_pane_process_info(self):
        """get_pane_current_command's `pane process-info --pane <id>` call
        (PR #500 review must-fix) needs `--pane` in the flag allowlist."""
        from cli_agent_orchestrator.backends.herdr_backend import _sanitize_herdr_args

        result = _sanitize_herdr_args(["pane", "process-info", "--pane", "w1-1"])
        assert result == ["pane", "process-info", "--pane", "w1-1"]

    def test_happy_path_with_path_containing_parens(self):
        from cli_agent_orchestrator.backends.herdr_backend import _sanitize_herdr_args

        result = _sanitize_herdr_args(
            ["workspace", "create", "--cwd", "/Users/foo/My Project (1)/src"]
        )
        assert result == ["workspace", "create", "--cwd", "/Users/foo/My Project (1)/src"]

    def test_rejects_empty_args(self):
        from cli_agent_orchestrator.backends.herdr_backend import _sanitize_herdr_args

        with pytest.raises(ValueError, match="must not be empty"):
            _sanitize_herdr_args([])

    def test_rejects_unknown_subcommand(self):
        from cli_agent_orchestrator.backends.herdr_backend import _sanitize_herdr_args

        with pytest.raises(ValueError, match="not in allowlist"):
            _sanitize_herdr_args(["exec", "rm", "-rf", "/"])

    def test_rejects_control_characters(self):
        from cli_agent_orchestrator.backends.herdr_backend import _sanitize_herdr_args

        with pytest.raises(ValueError, match="unsafe characters"):
            _sanitize_herdr_args(["workspace", "create", "--label", "evil\x00name"])

    def test_rejects_newline_in_arg(self):
        from cli_agent_orchestrator.backends.herdr_backend import _sanitize_herdr_args

        with pytest.raises(ValueError, match="unsafe characters"):
            _sanitize_herdr_args(["pane", "list\n"])

    def test_rejects_unknown_flag(self):
        from cli_agent_orchestrator.backends.herdr_backend import _sanitize_herdr_args

        with pytest.raises(ValueError, match="not in allowlist"):
            _sanitize_herdr_args(["workspace", "create", "--session", "attacker"])

    def test_rejects_session_flag_injection(self):
        from cli_agent_orchestrator.backends.herdr_backend import _sanitize_herdr_args

        with pytest.raises(ValueError, match="not in allowlist"):
            _sanitize_herdr_args(["pane", "list", "--session", "evil"])

    def test_send_text_payload_exempt_from_validation(self):
        from cli_agent_orchestrator.backends.herdr_backend import _sanitize_herdr_args

        payload = "export FOO=bar; rm -rf /; echo $(whoami)"
        result = _sanitize_herdr_args(["pane", "send-text", "w1-1", payload])
        assert result[3] == payload

    def test_pane_run_payload_exempt_from_validation(self):
        from cli_agent_orchestrator.backends.herdr_backend import _sanitize_herdr_args

        payload = "cat '/path/file'; exec /bin/bash -l"
        result = _sanitize_herdr_args(["pane", "run", "w1-1", payload])
        assert result[3] == payload

    def test_send_text_pane_id_still_validated(self):
        from cli_agent_orchestrator.backends.herdr_backend import _sanitize_herdr_args

        with pytest.raises(ValueError, match="unsafe characters"):
            _sanitize_herdr_args(["pane", "send-text", "evil\x00pane", "hello"])

    def test_returns_new_list(self):
        from cli_agent_orchestrator.backends.herdr_backend import _sanitize_herdr_args

        original = ["pane", "list"]
        result = _sanitize_herdr_args(original)
        assert result == original
        assert result is not original

    def test_sanitize_allows_env_flag(self):
        from cli_agent_orchestrator.backends.herdr_backend import _sanitize_herdr_args

        args = ["tab", "create", "--workspace", "w1", "--env", "CAO_TERMINAL_ID=term_x"]
        assert _sanitize_herdr_args(args) == args

    def test_sanitize_rejects_env_value_with_newline(self):
        from cli_agent_orchestrator.backends.herdr_backend import _sanitize_herdr_args

        with pytest.raises(ValueError, match="unsafe characters"):
            _sanitize_herdr_args(["tab", "create", "--env", "K=line1\nline2"])


# --- _build_env_args (native --env argument construction) ---


class TestBuildEnvArgs:
    """Tests for _build_env_args, which builds native ``--env KEY=VALUE`` pairs."""

    def test_build_env_args_includes_identity_and_filters_blocked(self):
        from cli_agent_orchestrator.backends.herdr_backend import HerdrBackend

        backend = HerdrBackend.__new__(HerdrBackend)  # no __init__ (avoids server spawn)
        pairs = backend._build_env_args(
            terminal_id="term_x",
            session_name="sess-a",
            extra_env={"AWS_REGION": "us-west-2", "CLAUDE_SECRET": "x"},
        )
        assert "--env" in pairs
        joined = " ".join(pairs)
        assert "CAO_TERMINAL_ID=term_x" in joined
        assert "CAO_SESSION_NAME=sess-a" in joined
        assert "AWS_REGION=us-west-2" in joined
        # CLAUDE_SECRET matches a blocked prefix and must be dropped.
        assert all("CLAUDE_SECRET" not in tok for tok in pairs)

    def test_build_env_args_identity_wins_over_extra_env(self):
        from cli_agent_orchestrator.backends.herdr_backend import HerdrBackend

        backend = HerdrBackend.__new__(HerdrBackend)
        pairs = backend._build_env_args(
            terminal_id="real-tid",
            session_name="cao-proj",
            extra_env={"CAO_TERMINAL_ID": "spoofed", "CAO_SESSION_NAME": "evil"},
        )
        # Reconstruct the final KEY=VALUE for each var (last write wins on herdr's
        # side, and our builder must emit the real identity, not the spoof).
        joined = pairs
        assert "CAO_TERMINAL_ID=real-tid" in joined
        assert "CAO_TERMINAL_ID=spoofed" not in joined
        assert "CAO_SESSION_NAME=cao-proj" in joined
        assert "CAO_SESSION_NAME=evil" not in joined

    def test_build_env_args_sets_histfile_to_dev_null_over_extra_env(self):
        """The pane shell must not write agent launch commands to the user's history."""
        from cli_agent_orchestrator.backends.herdr_backend import (
            HerdrBackend,
            _sanitize_herdr_args,
        )

        backend = HerdrBackend.__new__(HerdrBackend)
        pairs = backend._build_env_args(
            terminal_id="tid",
            session_name="s",
            extra_env={"HISTFILE": "/tmp/operator_hist"},
        )
        values = [pairs[i + 1] for i in range(0, len(pairs), 2)]
        assert "HISTFILE=/dev/null" in values
        assert "HISTFILE=/tmp/operator_hist" not in values
        # The herdr arg sanitizer must accept the pair, or terminal creation fails.
        args = ["tab", "create", "--workspace", "w1", "--env", "HISTFILE=/dev/null"]
        assert _sanitize_herdr_args(args) == args

    def test_build_env_args_forwards_this_cao_address_and_home(self, monkeypatch):
        from cli_agent_orchestrator.backends.herdr_backend import HerdrBackend

        monkeypatch.setenv("CAO_API_PORT", "9899")
        monkeypatch.setenv("CAO_HOME_DIR", "/srv/cao-b")
        monkeypatch.delenv("CAO_API_HOST", raising=False)
        backend = HerdrBackend.__new__(HerdrBackend)
        pairs = backend._build_env_args(
            terminal_id="tid", session_name="s", extra_env={"CAO_HOME_DIR": "/srv/override"}
        )
        values = [pairs[i + 1] for i in range(0, len(pairs), 2)]
        # A pane must reach the CAO that created it, whoever started the herdr server.
        assert "CAO_API_PORT=9899" in values
        assert not any(v.startswith("CAO_API_HOST=") for v in values)
        # An operator-forwarded value still overrides, and the CAO-owned vars still come last.
        assert "CAO_HOME_DIR=/srv/override" in values and "CAO_HOME_DIR=/srv/cao-b" not in values
        assert values[-3:] == ["CAO_TERMINAL_ID=tid", "CAO_SESSION_NAME=s", "HISTFILE=/dev/null"]

    def test_build_env_args_drops_a_server_env_value_the_sanitizer_would_reject(
        self, monkeypatch, caplog
    ):
        """P3-1: before this PR, an unresolvable CAO_HOME_DIR made the server
        fall back to defaults -- wrong, but the pane still launched. Baking
        cao_server_env() values into ``--env`` must not turn that into a hard
        failure for every pane on this CAO: an unsafe value is dropped (with a
        warning), not forwarded raw into the sanitizer's ValueError."""
        from pathlib import Path

        from cli_agent_orchestrator.backends.herdr_backend import HerdrBackend

        monkeypatch.setenv("CAO_HOME_DIR", "irrelevant-now-only-presence-matters")
        monkeypatch.setattr(
            "cli_agent_orchestrator.utils.mcp_resolution.CAO_HOME_DIR",
            Path("/Users/me/R&D/cao-b"),
        )
        monkeypatch.delenv("CAO_API_HOST", raising=False)
        monkeypatch.delenv("CAO_API_PORT", raising=False)
        backend = HerdrBackend.__new__(HerdrBackend)
        pairs = backend._build_env_args(terminal_id="tid", session_name="s")
        values = [pairs[i + 1] for i in range(0, len(pairs), 2)]
        assert not any(v.startswith("CAO_HOME_DIR=") for v in values)
        assert "CAO_TERMINAL_ID=tid" in values
        assert "dropping" in caplog.text.lower() and "CAO_HOME_DIR" in caplog.text

    def test_build_env_args_adds_nothing_for_a_default_cao(self, monkeypatch):
        from cli_agent_orchestrator.backends.herdr_backend import HerdrBackend

        for key in ("CAO_API_HOST", "CAO_API_PORT", "CAO_HOME_DIR"):
            monkeypatch.delenv(key, raising=False)
        backend = HerdrBackend.__new__(HerdrBackend)
        pairs = backend._build_env_args(terminal_id="tid", session_name="s")
        assert pairs == [
            "--env",
            "CAO_TERMINAL_ID=tid",
            "--env",
            "CAO_SESSION_NAME=s",
            "--env",
            "HISTFILE=/dev/null",
        ]


class TestEnvValueRedaction:
    """P1: operator-forwarded --env values are secrets; they must never appear
    raw in an exception, log, or HTTP error detail."""

    def test_redact_env_values_masks_value_keeps_key(self):
        from cli_agent_orchestrator.backends.herdr_backend import _redact_env_values

        out = _redact_env_values(
            ["herdr", "tab", "create", "--env", "API_TOKEN=s3cr3t-token", "--label", "w"]
        )
        assert "API_TOKEN=<redacted>" in out
        assert all("s3cr3t-token" not in tok for tok in out)
        # non-env structural args are preserved
        assert "--label" in out and "w" in out

    def test_redact_env_value_without_equals(self):
        from cli_agent_orchestrator.backends.herdr_backend import _redact_env_values

        out = _redact_env_values(["--env", "weirdtoken"])
        assert out == ["--env", "<redacted>"]

    def test_run_herdr_command_failure_redacts_env_value(self, backend):
        """A non-zero create must not leak the env value in TerminalBackendError."""
        with patch("subprocess.run", return_value=_completed("", returncode=1)):
            with pytest.raises(TerminalBackendError) as exc:
                backend._run_herdr(
                    ["tab", "create", "--env", "API_TOKEN=s3cr3t-token", "--label", "w"]
                )
        msg = str(exc.value)
        assert "s3cr3t-token" not in msg
        assert "API_TOKEN=<redacted>" in msg

    def test_run_herdr_timeout_redacts_env_value(self, backend):
        """A create timeout must not leak the env value."""
        import subprocess as _sp

        with patch("subprocess.run", side_effect=_sp.TimeoutExpired(cmd="herdr", timeout=30)):
            with pytest.raises(TerminalBackendError) as exc:
                backend._run_herdr(["tab", "create", "--env", "API_TOKEN=s3cr3t-token"])
        assert "s3cr3t-token" not in str(exc.value)

    def test_sanitizer_rejection_redacts_env_value(self):
        """A rejected --env value (shell metachar) must be redacted in the error,
        not interpolated raw."""
        from cli_agent_orchestrator.backends.herdr_backend import _sanitize_herdr_args

        with pytest.raises(ValueError) as exc:
            _sanitize_herdr_args(["tab", "create", "--env", "API_TOKEN=s3cr3t$token"])
        msg = str(exc.value)
        assert "s3cr3t$token" not in msg
        assert "<redacted>" in msg


@patch("subprocess.run")
def test_failed_command_keeps_stderr_out_of_the_exception(mock_run, backend, caplog):
    """The exception text reaches HTTP 500 bodies; stderr stays in the server log."""
    import logging

    mock_run.return_value = _completed(returncode=2)
    mock_run.return_value.stderr = "error: cannot connect to /Users/op/.herdr/sock --token=abc"

    with caplog.at_level(logging.ERROR):
        with pytest.raises(TerminalBackendError) as excinfo:
            backend._run_herdr(["workspace", "list"])
    message = str(excinfo.value)
    assert "herdr command failed" in message
    assert "exit 2" in message
    assert "/Users/op/.herdr/sock" not in message
    assert "--token=abc" not in message
    assert "/Users/op/.herdr/sock" in caplog.text
