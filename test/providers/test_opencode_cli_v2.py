"""Deterministic OpenCode generation and Mini protocol regression tests."""

import json
import shlex
import subprocess
import threading
from pathlib import Path
from unittest.mock import AsyncMock, Mock, PropertyMock, patch

import pytest

from cli_agent_orchestrator.backends.herdr_backend import HerdrBackend
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers.base import OutputExtractionRejected, ProviderExitedError
from cli_agent_orchestrator.providers.opencode_cli import (
    EXIT_CHECK_INTERVAL_S,
    INIT_TIMEOUT_S,
    SHELL_ONLY_GRACE_POLLS,
    OpenCodeCliProvider,
)
from cli_agent_orchestrator.utils.opencode_cli import detect_opencode_major


def provider(major=2):
    instance = OpenCodeCliProvider(
        "worker", "session", "worker", agent_profile="developer", model="test/model"
    )
    instance._cli_major = major
    return instance


@pytest.mark.parametrize(
    "version,major", [("1.4.2", 1), ("opencode v2.2.3", 2), ("2.3.0-beta.1", 2)]
)
def test_detect_generation_and_capabilities(version, major):
    with patch("cli_agent_orchestrator.utils.opencode_cli.subprocess.run") as run:
        run.side_effect = [
            Mock(returncode=0, stdout=version, stderr=""),
            Mock(returncode=0, stdout="--agent --model --standalone", stderr=""),
        ]
        assert detect_opencode_major() == major
        assert run.call_args.args[0] == ["opencode", *(["mini"] if major == 2 else []), "--help"]


@pytest.mark.parametrize("version", ["", "3.0.0", "0.9.0", "help output", "2.2"])
def test_reject_unknown_version(version):
    with patch(
        "cli_agent_orchestrator.utils.opencode_cli.subprocess.run",
        return_value=Mock(returncode=0, stdout=version, stderr=""),
    ):
        with pytest.raises(RuntimeError, match="Unsupported OpenCode"):
            detect_opencode_major()


@pytest.mark.parametrize(
    "help_text", ["--model --standalone", "--agent --standalone", "--agent --model"]
)
def test_reject_missing_mini_capabilities(help_text):
    with patch(
        "cli_agent_orchestrator.utils.opencode_cli.subprocess.run",
        side_effect=[
            Mock(returncode=0, stdout="2.2.3", stderr=""),
            Mock(returncode=0, stdout=help_text, stderr=""),
        ],
    ):
        with pytest.raises(RuntimeError, match="lacks required interactive flags"):
            detect_opencode_major()


@pytest.mark.parametrize("error", [FileNotFoundError(), subprocess.TimeoutExpired("opencode", 15)])
def test_probe_failure_is_actionable(error):
    with patch("cli_agent_orchestrator.utils.opencode_cli.subprocess.run", side_effect=error):
        with pytest.raises(RuntimeError, match="Cannot probe OpenCode"):
            detect_opencode_major()


def test_nonzero_probe_fails():
    with patch(
        "cli_agent_orchestrator.utils.opencode_cli.subprocess.run",
        return_value=Mock(returncode=1, stdout="", stderr="bad executable"),
    ):
        with pytest.raises(RuntimeError, match="bad executable"):
            detect_opencode_major()


@pytest.mark.parametrize("major", [1, 2])
def test_launch_agent_model_and_isolation(major):
    p = provider(major)
    words = shlex.split(p._build_launch_command())
    executable = words.index("opencode")
    assert words[executable:] == [
        "opencode",
        *(["mini", "--standalone"] if major == 2 else []),
        "--agent",
        "developer",
        "--model",
        "test/model",
    ]
    env = dict(word.split("=", 1) for word in words[:executable])
    assert env["OPENCODE_CONFIG_DIR"].endswith("/.aws/opencode")
    if major == 2:
        ui = json.loads(env["OPENCODE_CLI_CONFIG_CONTENT"])
        assert ui["mini"]["turn_summary"] == "show"
        assert ui["mini"]["footer"] == "show"
        assert "permissions" not in ui
    assert "--auto" not in words


@pytest.mark.parametrize(
    "text,status",
    [
        (
            "┃ Ask anything, / for commands, @ for context…\ndeveloper · model · ctrl+p menu",
            TerminalStatus.IDLE,
        ),
        ("developer · model · esc interrupt · ctrl+p menu", TerminalStatus.PROCESSING),
        ("developer · esc stop · ctrl+p menu", TerminalStatus.PROCESSING),
        (
            "› task\n\nDone\ndeveloper · Model · 2.3s\ndeveloper · ctrl+p menu",
            TerminalStatus.COMPLETED,
        ),
        ("developer · Model · 1m 8s\n› next task\nctrl+p menu", TerminalStatus.IDLE),
        (
            "ctrl+p menu\n△ Permission required\nAllow once Always Reject",
            TerminalStatus.WAITING_USER_ANSWER,
        ),
        ("△ Always allow", TerminalStatus.WAITING_USER_ANSWER),
        ("ERROR\nUnrecognized flag: --agent in command opencode", TerminalStatus.UNKNOWN),
        ("USAGE\nopencode mini [flags]", TerminalStatus.UNKNOWN),
        ("", TerminalStatus.UNKNOWN),
        ("◆ Which option?", TerminalStatus.UNKNOWN),
        ("◆ Which option?\nctrl+p menu", TerminalStatus.IDLE),
        ("ctrl+p menu\n› new task", TerminalStatus.UNKNOWN),
    ],
)
def test_mini_states(text, status):
    p = provider()
    assert p.get_status(text) == status
    assert p.get_status_from_screen(text.splitlines()) == status


def test_mini_response_preserves_newlines_and_excludes_previous_turn():
    text = "› old task\n\nold answer\ndeveloper · Model · 1s\n› new task\ncontinued prompt\n\nNew answer\n```python\nprint(1)\n```\ndeveloper · Model · 2s\n┃ Ask anything…\nctrl+p menu"
    p = provider()
    p.record_dispatched_message("new task\ncontinued prompt")
    assert p.extract_last_message_from_script(text) == "New answer\n```python\nprint(1)\n```"


def test_real_v223_completed_capture():
    capture = (Path(__file__).parent / "fixtures/opencode_mini_completed.txt").read_text()
    p = provider()
    assert p.get_status(capture) == TerminalStatus.COMPLETED
    assert p.get_status_from_screen(capture.splitlines()) == TerminalStatus.COMPLETED
    p.record_dispatched_message("Reply with exactly CAO_V2_PROBE_OK. Do not use tools.")
    assert p.extract_last_message_from_script(capture) == "CAO_V2_PROBE_OK"


@pytest.mark.parametrize(
    "text", ["› task\n\npartial", "developer · Model · 2s", "› task\ndeveloper · Model · 2s"]
)
def test_extraction_fails_closed(text):
    with pytest.raises(ValueError):
        provider().extract_last_message_from_script(text)


@pytest.mark.asyncio
async def test_initialization_probes_v2_and_vetoes_exited_ready_frame():
    p = provider()
    with (
        patch("cli_agent_orchestrator.providers.opencode_cli.get_backend") as backend,
        patch(
            "cli_agent_orchestrator.providers.opencode_cli.wait_for_shell",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "cli_agent_orchestrator.providers.opencode_cli.detect_opencode_major", return_value=2
        ),
        patch(
            "cli_agent_orchestrator.providers.opencode_cli.wait_until_status",
            new=AsyncMock(return_value=True),
        ),
    ):
        backend.return_value.get_pane_current_command.return_value = "bash"
        backend.return_value.get_history.return_value = "ctrl+p menu"
        with pytest.raises(ProviderExitedError, match="failed during initialization"):
            await p.initialize()
        assert not p._initialized
        assert (
            "opencode mini --standalone --agent developer"
            in backend.return_value.send_keys.call_args.args[2]
        )


def test_exited_worker_is_never_ready():
    p = provider()
    p._initialized = True
    p._shell_baseline = "bash"
    with patch("cli_agent_orchestrator.providers.opencode_cli.get_backend") as backend:
        backend.return_value.get_pane_current_command.return_value = "bash"
        assert p.get_status("ctrl+p menu") == TerminalStatus.ERROR
        assert p.get_status_from_screen(["ctrl+p menu"]) == TerminalStatus.ERROR


def test_multiline_dispatched_prompt_does_not_leak_into_result():
    p = provider()
    p.record_dispatched_message(
        "First paragraph\n\nSecond paragraph with a longword\n› quoted line"
    )
    capture = "› First paragraph\n\nSecond paragraph with a long\nword\n› quoted line\n\nActual answer\nwith two lines\ndeveloper · Model · 3s\nctrl+p menu"
    assert p.extract_last_message_from_script(capture) == "Actual answer\nwith two lines"


def test_wrong_dispatch_cannot_return_previous_result():
    p = provider()
    p.record_dispatched_message("new task")
    with pytest.raises(ValueError, match="does not match"):
        p.extract_last_message_from_script("› old task\n\nOld reply\ndeveloper · Model · 2s")


def test_launch_quotes_agent_model_and_config_paths(monkeypatch):
    from cli_agent_orchestrator.providers import opencode_cli

    monkeypatch.setattr(
        opencode_cli, "OPENCODE_CONFIG_FILE", Path("/tmp/config space/opencode.json")
    )
    monkeypatch.setattr(opencode_cli, "OPENCODE_CONFIG_DIR", Path("/tmp/config space"))
    p = provider()
    p._agent_profile = "agent with spaces; echo nope"
    p._model = "provider/model; echo nope"
    words = shlex.split(p._build_launch_command())
    assert "OPENCODE_CONFIG=/tmp/config space/opencode.json" in words
    assert words[-3:] == [p._agent_profile, "--model", p._model]


@pytest.mark.asyncio
async def test_unknown_cli_never_launches_worker():
    p = provider()
    with (
        patch("cli_agent_orchestrator.providers.opencode_cli.get_backend") as backend,
        patch(
            "cli_agent_orchestrator.providers.opencode_cli.wait_for_shell",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "cli_agent_orchestrator.providers.opencode_cli.detect_opencode_major",
            side_effect=RuntimeError("Unsupported OpenCode version"),
        ),
    ):
        with pytest.raises(RuntimeError, match="Unsupported"):
            await p.initialize()
        backend.return_value.send_keys.assert_not_called()


@pytest.mark.parametrize("major", [1, 2])
@pytest.mark.parametrize(
    "output", ["ERROR\nUnrecognized flag: --agent", "USAGE\nopencode mini [flags]"]
)
def test_help_and_launch_errors_are_never_ready(major, output):
    p = provider(major)
    assert p.get_status(output) == TerminalStatus.UNKNOWN
    assert p.get_status_from_screen(output.splitlines()) == TerminalStatus.UNKNOWN


@pytest.mark.asyncio
async def test_running_cli_showing_help_aborts_initialization():
    p = provider()
    p._shell_baseline = "bash"
    with patch("cli_agent_orchestrator.providers.opencode_cli.get_backend") as backend:
        backend.return_value.get_pane_current_command.return_value = "opencode"
        backend.return_value.get_history.return_value = "USAGE\nopencode mini [flags]"
        with pytest.raises(ProviderExitedError, match="initialization"):
            await p._check_startup()


@pytest.mark.parametrize(
    "dialog",
    [
        "△ Permission",
        "△ Reject permission",
        "△ Reject",
        "◆ Pick a target\nA B C\nenter choose   esc dismiss",
    ],
)
def test_mini_permission_and_question_dialogs(dialog):
    p = provider()
    assert p.get_status(dialog) == TerminalStatus.WAITING_USER_ANSWER
    assert p.get_status_from_screen(dialog.splitlines()) == TerminalStatus.WAITING_USER_ANSWER
    assert p.get_status(dialog + "\nctrl+p menu") == TerminalStatus.IDLE


@pytest.mark.parametrize("major", [1, 2])
def test_manager_restores_persisted_generation_without_probing_installed_cli(major):
    from cli_agent_orchestrator.providers.manager import ProviderManager

    original = provider(major)
    metadata = {
        "provider": "opencode_cli",
        "tmux_session": "session",
        "tmux_window": "worker",
        "agent_profile": "developer",
        "provider_variant": original.runtime_variant,
    }
    with (
        patch(
            "cli_agent_orchestrator.providers.manager.get_terminal_metadata", return_value=metadata
        ),
        patch(
            "cli_agent_orchestrator.providers.opencode_cli.detect_opencode_major",
            side_effect=AssertionError("must not probe installed CLI"),
        ),
    ):
        restored = ProviderManager().get_provider("worker")
    assert restored.runtime_variant == original.runtime_variant
    if major == 2:
        capture = "› next task\n\nValidated answer\ndeveloper · Model · 2s\nctrl+p menu"
        assert restored.get_status(capture) == TerminalStatus.COMPLETED
        assert restored.get_status_from_screen(capture.splitlines()) == TerminalStatus.COMPLETED
        restored.record_dispatched_message("next task")
        assert restored.extract_last_message_from_script(capture) == "Validated answer"
    else:
        assert restored.get_status("ctrl+p commands") == TerminalStatus.IDLE


@pytest.mark.parametrize("footer,major", [("ctrl+p commands", 1), ("ctrl+p menu", 2)])
def test_upgrade_era_terminal_recovered_from_live_pane(footer, major):
    from cli_agent_orchestrator.providers.manager import ProviderManager

    metadata = {
        "provider": "opencode_cli",
        "tmux_session": "session",
        "tmux_window": "worker",
        "agent_profile": "developer",
    }
    with (
        patch(
            "cli_agent_orchestrator.providers.manager.get_terminal_metadata", return_value=metadata
        ),
        patch("cli_agent_orchestrator.providers.opencode_cli.get_backend") as backend,
    ):
        backend.return_value.get_history.return_value = footer
        restored = ProviderManager().get_provider("worker")
        backend.return_value.get_history.assert_called_once_with(
            "session", "worker", visible_only=True
        )
    assert restored.runtime_variant == f"opencode-v{major}"


@pytest.mark.parametrize(
    "variant,screen",
    [(None, ""), (None, "ctrl+p menu\nctrl+p commands"), ("opencode-v3", "ctrl+p menu")],
)
def test_unknown_restored_generation_fails_closed_without_caching(variant, screen):
    from cli_agent_orchestrator.providers.manager import ProviderManager

    metadata = {
        "provider": "opencode_cli",
        "tmux_session": "session",
        "tmux_window": "worker",
        "agent_profile": "developer",
        "provider_variant": variant,
    }
    manager = ProviderManager()
    with (
        patch(
            "cli_agent_orchestrator.providers.manager.get_terminal_metadata", return_value=metadata
        ),
        patch("cli_agent_orchestrator.providers.opencode_cli.get_backend") as backend,
    ):
        backend.return_value.get_history.return_value = screen
        with pytest.raises((ValueError, RuntimeError)):
            manager.get_provider("worker")
    assert manager.list_providers() == {}


def test_missing_dispatch_rejects_multiline_prompt_instead_of_guessing_boundary():
    p = provider()
    capture = "› First paragraph\n\nPRIVATE PROMPT CONTINUATION\n\nAnswer\ndeveloper · Model · 2s"
    with pytest.raises(OutputExtractionRejected, match="dispatched task is unavailable"):
        p.extract_last_message_from_script(capture)


@pytest.mark.parametrize("tail_lines", [2000, None])
@pytest.mark.parametrize("failure", ["missing_dispatch", "missing_summary", "wrong_echo"])
def test_get_output_never_falls_back_to_unvalidated_mini_transcript(tail_lines, failure):
    from cli_agent_orchestrator.services import terminal_service

    p = provider()
    capture = "› PRIVATE USER PROMPT\n\nUNVALIDATED CONTENT\ndeveloper · Model · 2s"
    if failure == "missing_summary":
        p.record_dispatched_message("PRIVATE USER PROMPT")
        capture = "› PRIVATE USER PROMPT\n\nUNVALIDATED CONTENT"
    elif failure == "wrong_echo":
        p.record_dispatched_message("different task")
    metadata = {"tmux_session": "session", "tmux_window": "worker"}
    with (
        patch.object(
            OpenCodeCliProvider,
            "extraction_tail_lines",
            new_callable=PropertyMock,
            return_value=tail_lines,
        ),
        patch.object(terminal_service, "get_terminal_metadata", return_value=metadata),
        patch.object(terminal_service.provider_manager, "get_provider", return_value=p),
        patch.object(terminal_service.status_monitor, "get_buffer", return_value=capture),
        patch.object(terminal_service, "get_backend") as backend,
    ):
        backend.return_value.get_history.return_value = capture
        with pytest.raises(OutputExtractionRejected):
            terminal_service.get_output("worker", terminal_service.OutputMode.LAST)
        assert backend.return_value.get_history.call_count == 1
        # Explicit transcript viewing is separate from publishing an answer.
        assert terminal_service.get_output("worker", terminal_service.OutputMode.FULL) == capture


def test_prompt_prefix_is_not_a_validated_full_echo():
    p = provider()
    p.record_dispatched_message("task")
    with pytest.raises(OutputExtractionRejected, match="does not match"):
        p.extract_last_message_from_script(
            "› task PRIVATE PROMPT CONTINUATION\n\nAnswer\ndeveloper · Model · 2s"
        )


@pytest.mark.parametrize("major,footer", [(1, "ctrl+p commands"), (2, "ctrl+p menu")])
def test_restored_uninitialized_answer_error_is_not_startup_error(major, footer):
    p = provider(major)
    frame = "Error: Cannot find module left-pad\n" + footer
    assert p.get_status(frame) == TerminalStatus.IDLE
    assert p.get_status_from_screen(frame.splitlines()) == TerminalStatus.IDLE


@pytest.mark.asyncio
async def test_startup_ignores_history_before_launch():
    p = provider()
    p._startup_history = "error: failed to refresh shell completions cache\n"
    with patch("cli_agent_orchestrator.providers.opencode_cli.get_backend") as backend:
        backend.return_value.get_history.return_value = p._startup_history + "ctrl+p menu"
        await p._check_startup()
        backend.return_value.get_history.return_value += "\nError: invalid credentials"
        with pytest.raises(ProviderExitedError):
            await p._check_startup()


@pytest.mark.parametrize("screen", [False, True])
def test_busy_exit_checks_cached_but_ready_checks_fresh(screen):
    p = provider()
    p._initialized = True
    p._shell_baseline = "bash"
    detect = (lambda text: p.get_status_from_screen(text.splitlines())) if screen else p.get_status
    with (
        patch("cli_agent_orchestrator.providers.opencode_cli.get_backend") as backend,
        patch(
            "cli_agent_orchestrator.providers.opencode_cli.time.monotonic", return_value=10
        ) as clock,
    ):
        command = backend.return_value.get_pane_current_command
        command.return_value = "opencode"
        for _ in range(10):
            assert detect("esc stop ctrl+p menu") == TerminalStatus.PROCESSING
        assert command.call_count == 1
        clock.return_value = 10 + EXIT_CHECK_INTERVAL_S - 0.001
        detect("esc stop ctrl+p menu")
        assert command.call_count == 1
        clock.return_value = 10 + EXIT_CHECK_INTERVAL_S
        detect("esc stop ctrl+p menu")
        assert command.call_count == 2
        command.return_value = "bash"
        assert detect("ctrl+p menu") == TerminalStatus.ERROR
        assert command.call_count == 3


@pytest.mark.parametrize("screen", [False, True])
@pytest.mark.parametrize("completed", [False, True])
@pytest.mark.parametrize("keep_footer", [False, True])
def test_exit_after_ready_read_bypasses_busy_cache(screen, completed, keep_footer):
    p = provider()
    p._initialized = True
    p._shell_baseline = "bash"
    detect = (lambda text: p.get_status_from_screen(text.splitlines())) if screen else p.get_status
    frame = "ctrl+p menu"
    if completed:
        frame = "› task\n\nDone\ndeveloper · Model · 2s\n" + frame
    with (
        patch("cli_agent_orchestrator.providers.opencode_cli.get_backend") as backend,
        patch(
            "cli_agent_orchestrator.providers.opencode_cli.time.monotonic", return_value=100
        ) as clock,
    ):
        command = backend.return_value.get_pane_current_command
        command.return_value = "opencode"
        assert detect(frame) == (TerminalStatus.COMPLETED if completed else TerminalStatus.IDLE)
        clock.return_value = 100.5
        command.return_value = "bash"
        exit_frame = (frame + "\n" if keep_footer else "") + "user@host ~ % "
        assert detect(exit_frame) == TerminalStatus.ERROR
        assert command.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("major", [1, 2])
@pytest.mark.parametrize("failure", [False, True])
async def test_initialize_captures_history_before_launch_off_event_loop(major, failure):
    p = provider(major)
    loop_thread = threading.get_ident()
    launched = False
    captures = []
    old_history = "error: failed to refresh shell completions cache\nuser@host ~ % "
    footer = "ctrl+p commands" if major == 1 else "ctrl+p menu"

    def history(*args):
        assert threading.get_ident() != loop_thread
        captures.append(launched)
        return old_history + (
            "opencode\n" + ("Unrecognized flag: --agent\n" if failure else "") + footer
            if launched
            else ""
        )

    def launch(*args):
        nonlocal launched
        launched = True

    async def wait_ready(*args, on_poll, **kwargs):
        await on_poll()
        return True

    with (
        patch("cli_agent_orchestrator.providers.opencode_cli.get_backend") as backend,
        patch(
            "cli_agent_orchestrator.providers.opencode_cli.wait_for_shell",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "cli_agent_orchestrator.providers.opencode_cli.detect_opencode_major",
            return_value=major,
        ),
        patch(
            "cli_agent_orchestrator.providers.opencode_cli.wait_until_status",
            side_effect=wait_ready,
        ),
    ):
        backend.return_value.get_history.side_effect = history
        backend.return_value.send_keys.side_effect = launch
        backend.return_value.get_pane_current_command.side_effect = lambda *args: (
            "opencode" if launched else "bash"
        )
        if failure:
            with pytest.raises(ProviderExitedError, match="Unrecognized flag"):
                await p.initialize()
            assert not p._initialized
        else:
            assert await p.initialize()
            assert p._initialized
        assert captures[0] is False
        assert all(captures[1:])


LAUNCH_SHELL_PANE = "user@host ~ % opencode mini --standalone --agent developer\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("major,footer", [(1, "ctrl+p commands"), (2, "ctrl+p menu")])
async def test_startup_rejects_ready_frame_on_launch_shell_before_grace(major, footer):
    """A ready frame on a bare launch shell fails on the first check, not after grace."""
    p = provider(major)
    p._shell_baseline = "bash"
    p._startup_history = "user@host ~ % "
    with patch("cli_agent_orchestrator.providers.opencode_cli.get_backend") as backend:
        backend.return_value.get_pane_current_command.return_value = "bash"
        backend.return_value.get_history.return_value = LAUNCH_SHELL_PANE + footer
        with pytest.raises(ProviderExitedError, match="failed during initialization"):
            await p._check_startup()
    assert p._shell_only_polls == 0


@pytest.mark.asyncio
async def test_startup_check_does_not_treat_pre_takeover_shell_as_exit():
    """A pane still on the launch shell, with no error and no ready frame, is
    an in-progress start, not a failed one. herdr-app can report this while
    OpenCode has not yet replaced the shell.
    """
    p = provider()
    p._shell_baseline = "bash"
    p._startup_history = "user@host ~ % "
    with patch("cli_agent_orchestrator.providers.opencode_cli.get_backend") as backend:
        backend.return_value.get_pane_current_command.return_value = "bash"
        backend.return_value.get_history.return_value = LAUNCH_SHELL_PANE
        await p._check_startup()


def test_native_idle_on_launch_shell_is_not_ready_during_init():
    """herdr native IDLE before the TUI takes the pane must not look ready."""
    p = provider()
    p._shell_baseline = "bash"
    with (
        patch("cli_agent_orchestrator.providers.opencode_cli.get_backend") as backend,
        patch("cli_agent_orchestrator.backends.registry._backend") as native,
    ):
        backend.return_value.get_pane_current_command.return_value = "bash"
        native.get_native_status.return_value = TerminalStatus.IDLE
        native.get_history.return_value = LAUNCH_SHELL_PANE
        native.supports_event_inbox.return_value = True
        assert p.get_status("") == TerminalStatus.UNKNOWN


@pytest.mark.asyncio
@pytest.mark.parametrize("major,footer", [(1, "ctrl+p commands"), (2, "ctrl+p menu")])
async def test_initialize_waits_out_eager_native_idle_then_succeeds(major, footer):
    """Native IDLE on the launch shell must not abort or complete init.

    After OpenCode takes the pane and paints its idle footer, initialize
    succeeds for both CLI generations. This drives native IDLE only; the
    buffer path is covered separately.
    """
    p = provider(major)
    phase = {"launched": False, "ready": False}
    prompt = "user@host ~ % "

    def pane_command(*_args):
        if phase["ready"]:
            return "opencode"
        return "bash"

    def history(*_args, **_kwargs):
        if not phase["launched"]:
            return prompt
        text = prompt + "opencode mini --standalone --agent developer\n"
        if phase["ready"]:
            return text + footer
        return text

    async def wait_ready(*args, on_poll, **kwargs):
        del args, kwargs
        for _ in range(3):
            status = p.get_status("")
            await on_poll()
            assert status not in {TerminalStatus.IDLE, TerminalStatus.COMPLETED}
        phase["ready"] = True
        status = p.get_status("")
        await on_poll()
        return status in {TerminalStatus.IDLE, TerminalStatus.COMPLETED}

    with (
        patch("cli_agent_orchestrator.providers.opencode_cli.get_backend") as backend,
        patch("cli_agent_orchestrator.backends.registry._backend") as native,
        patch(
            "cli_agent_orchestrator.providers.opencode_cli.wait_for_shell",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "cli_agent_orchestrator.providers.opencode_cli.detect_opencode_major",
            return_value=major,
        ),
        patch(
            "cli_agent_orchestrator.providers.opencode_cli.wait_until_status",
            side_effect=wait_ready,
        ),
    ):
        backend.return_value.get_pane_current_command.side_effect = pane_command
        backend.return_value.get_history.side_effect = history
        backend.return_value.send_keys.side_effect = lambda *_args: phase.update(launched=True)
        native.get_pane_current_command.side_effect = pane_command
        native.get_history.side_effect = history
        native.get_native_status.return_value = TerminalStatus.IDLE
        native.supports_event_inbox.return_value = True
        assert await p.initialize() is True
        assert p._initialized


async def _start_on(backend, fronts):
    """Run ``initialize`` on ``backend``; each check of the start sees the next front."""
    p = provider()
    front = iter(fronts)
    backend.get_history.return_value = LAUNCH_SHELL_PANE
    backend.get_pane_current_command.return_value = "bash"

    async def wait_ready(*args, on_poll, **kwargs):
        del args, kwargs
        for backend.get_pane_current_command.return_value in front:
            await on_poll()
        return True

    module = "cli_agent_orchestrator.providers.opencode_cli."
    with (
        patch(module + "get_backend", return_value=backend),
        patch(module + "wait_for_shell", new=AsyncMock(return_value=True)),
        patch(module + "detect_opencode_major", return_value=2),
        patch(module + "wait_until_status", side_effect=wait_ready),
        patch.object(p, "_foreground_is_ready", return_value=True),
    ):
        assert await p.initialize() is True
    return p


SLOW_STARTS = {
    "slow-shell-hook": ["bash"] * (SHELL_ONLY_GRACE_POLLS + 2),
    "hook-program-then-shell": ["direnv", "bash"],
}


@pytest.mark.asyncio
@pytest.mark.parametrize("before", SLOW_STARTS.values(), ids=SLOW_STARTS)
async def test_on_herdr_the_shell_in_front_does_not_end_a_start(before):
    """herdr cannot tell a launch that is slow in a shell hook from one that failed."""
    p = await _start_on(Mock(spec=HerdrBackend), [*before, "opencode"])

    assert p.shell_baseline == "bash"


@pytest.mark.asyncio
@pytest.mark.parametrize("front", ["bash", None])
async def test_on_herdr_no_shell_is_recorded_unless_opencode_is_seen(front):
    """Else a running OpenCode could be refused its input later."""
    p = await _start_on(Mock(spec=HerdrBackend), [front])

    assert p.shell_baseline is None


@pytest.mark.asyncio
@pytest.mark.parametrize("before", SLOW_STARTS.values(), ids=SLOW_STARTS)
async def test_other_backends_still_end_a_start_that_is_back_at_the_shell(before):
    with pytest.raises(ProviderExitedError, match="failed during initialization"):
        await _start_on(Mock(), [*before, "opencode"])


@pytest.mark.asyncio
async def test_startup_fails_fast_after_takeover_returns_to_shell():
    """Once OpenCode has been in the foreground, a silent return to the shell
    must abort init immediately, even with no recognised error text.
    """
    p = provider()
    p._shell_baseline = "bash"
    p._startup_history = "user@host ~ % "
    with patch("cli_agent_orchestrator.providers.opencode_cli.get_backend") as backend:
        backend.return_value.get_pane_current_command.return_value = "opencode"
        backend.return_value.get_history.return_value = LAUNCH_SHELL_PANE + "starting\n"
        await p._check_startup()
        backend.return_value.get_pane_current_command.return_value = "bash"
        backend.return_value.get_history.return_value = LAUNCH_SHELL_PANE + "user@host ~ % "
        with pytest.raises(ProviderExitedError, match="failed during initialization"):
            await p._check_startup()


@pytest.mark.asyncio
async def test_a_child_command_not_found_does_not_abort_a_live_opencode():
    """A child of OpenCode printing "command not found" is not a missing binary."""
    p = provider()
    p._shell_baseline = "bash"
    p._startup_history = "user@host ~ % "
    with patch("cli_agent_orchestrator.providers.opencode_cli.get_backend") as backend:
        backend.return_value.get_pane_current_command.return_value = "opencode"
        backend.return_value.get_history.return_value = (
            "user@host ~ % opencode\nsh: rg: command not found\n"
        )
        await p._check_startup()
    assert p._opencode_took_over is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "output",
    [
        "bash: opencode: command not found",
        "zsh: command not found: opencode",
        "opencode: command not found",
    ],
)
async def test_startup_fails_fast_on_shell_command_not_found(output):
    p = provider()
    p._shell_baseline = "bash"
    p._startup_history = "user@host ~ % "
    with patch("cli_agent_orchestrator.providers.opencode_cli.get_backend") as backend:
        backend.return_value.get_pane_current_command.return_value = "bash"
        backend.return_value.get_history.return_value = "user@host ~ % opencode\n" + output
        with pytest.raises(ProviderExitedError, match="failed during initialization"):
            await p._check_startup()


@pytest.mark.asyncio
async def test_initialize_timeout_reports_when_opencode_never_took_the_pane():
    p = provider()
    pane = "user@host ~ % opencode mini --standalone --agent developer\n"

    async def wait_never(*args, on_poll, **kwargs):
        del args, kwargs
        await on_poll()
        return False

    with (
        patch("cli_agent_orchestrator.providers.opencode_cli.get_backend") as backend,
        patch(
            "cli_agent_orchestrator.providers.opencode_cli.wait_for_shell",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "cli_agent_orchestrator.providers.opencode_cli.detect_opencode_major",
            return_value=2,
        ),
        patch(
            "cli_agent_orchestrator.providers.opencode_cli.wait_until_status",
            side_effect=wait_never,
        ),
    ):
        backend.return_value.get_pane_current_command.return_value = "bash"
        backend.return_value.get_history.return_value = pane
        with pytest.raises(TimeoutError, match="never replaced the shell") as exc:
            await p.initialize()
    assert "Pane tail:" in str(exc.value)
    assert "opencode mini" in str(exc.value)


@pytest.mark.asyncio
async def test_initialize_timeout_after_takeover_keeps_pane_tail():
    p = provider()
    pane = "user@host ~ % opencode\nstarting\n"

    async def wait_after_takeover(*args, on_poll, **kwargs):
        del args, kwargs
        await on_poll()
        return False

    with (
        patch("cli_agent_orchestrator.providers.opencode_cli.get_backend") as backend,
        patch(
            "cli_agent_orchestrator.providers.opencode_cli.wait_for_shell",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "cli_agent_orchestrator.providers.opencode_cli.detect_opencode_major",
            return_value=2,
        ),
        patch(
            "cli_agent_orchestrator.providers.opencode_cli.wait_until_status",
            side_effect=wait_after_takeover,
        ),
    ):
        backend.return_value.get_pane_current_command.side_effect = [
            "bash",  # baseline
            "opencode",  # on_poll / takeover
            "opencode",  # timeout lookup, if any
        ]
        backend.return_value.get_history.return_value = pane
        with pytest.raises(TimeoutError, match="Pane tail:") as exc:
            await p.initialize()
    assert "never replaced the shell" not in str(exc.value)
    assert "foreground was unknown" not in str(exc.value)
    assert "starting" in str(exc.value)


@pytest.mark.asyncio
async def test_initialize_timeout_accepts_an_empty_pane():
    p = provider()

    async def wait_never(*args, on_poll, **kwargs):
        del args, kwargs
        await on_poll()
        return False

    with (
        patch("cli_agent_orchestrator.providers.opencode_cli.get_backend") as backend,
        patch(
            "cli_agent_orchestrator.providers.opencode_cli.wait_for_shell",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "cli_agent_orchestrator.providers.opencode_cli.detect_opencode_major",
            return_value=2,
        ),
        patch(
            "cli_agent_orchestrator.providers.opencode_cli.wait_until_status",
            side_effect=wait_never,
        ),
    ):
        backend.return_value.get_pane_current_command.return_value = "bash"
        backend.return_value.get_history.return_value = None
        with pytest.raises(TimeoutError, match="never replaced the shell") as exc:
            await p.initialize()
    assert "Pane tail:" not in str(exc.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "commands",
    [
        ["bash", None],
        ["bash", ""],
    ],
)
async def test_initialize_timeout_reports_unknown_foreground_when_read_fails(commands):
    p = provider()
    pane = "user@host ~ % opencode mini --standalone --agent developer\n"

    async def wait_never(*args, on_poll, **kwargs):
        del args, kwargs
        await on_poll()
        return False

    with (
        patch("cli_agent_orchestrator.providers.opencode_cli.get_backend") as backend,
        patch(
            "cli_agent_orchestrator.providers.opencode_cli.wait_for_shell",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "cli_agent_orchestrator.providers.opencode_cli.detect_opencode_major",
            return_value=2,
        ),
        patch(
            "cli_agent_orchestrator.providers.opencode_cli.wait_until_status",
            side_effect=wait_never,
        ),
    ):
        backend.return_value.get_pane_current_command.side_effect = commands
        backend.return_value.get_history.return_value = pane
        with pytest.raises(TimeoutError, match="Pane foreground was unknown") as exc:
            await p.initialize()
    assert "never replaced the shell" not in str(exc.value)
    assert f"after {INIT_TIMEOUT_S:g} seconds" in str(exc.value)
    assert "Pane tail:" in str(exc.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "commands",
    [
        [None, "opencode"],
        ["", "bash"],
    ],
)
async def test_initialize_timeout_reports_unknown_shell_baseline(commands):
    p = provider()
    pane = "user@host ~ % opencode mini --standalone --agent developer\n"

    async def wait_never(*args, on_poll, **kwargs):
        del args, kwargs
        await on_poll()
        return False

    with (
        patch("cli_agent_orchestrator.providers.opencode_cli.get_backend") as backend,
        patch(
            "cli_agent_orchestrator.providers.opencode_cli.wait_for_shell",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "cli_agent_orchestrator.providers.opencode_cli.detect_opencode_major",
            return_value=2,
        ),
        patch(
            "cli_agent_orchestrator.providers.opencode_cli.wait_until_status",
            side_effect=wait_never,
        ),
    ):
        backend.return_value.get_pane_current_command.side_effect = commands
        backend.return_value.get_history.return_value = pane
        with pytest.raises(TimeoutError, match="Launch shell baseline was unknown") as exc:
            await p.initialize()
    assert "Pane foreground was unknown" not in str(exc.value)
    assert "never replaced the shell" not in str(exc.value)
    assert f"after {INIT_TIMEOUT_S:g} seconds" in str(exc.value)
    assert "Pane tail:" in str(exc.value)


def test_buffer_idle_on_launch_shell_is_not_ready_during_init():
    """tmux has no native status. A footer in the buffer is still not ready
    while the launch shell is in front and init has not finished.
    """
    p = provider(1)
    p._shell_baseline = "bash"
    with (
        patch("cli_agent_orchestrator.providers.opencode_cli.get_backend") as backend,
        patch.object(p, "_resolve_native_status", return_value=None),
    ):
        backend.return_value.get_pane_current_command.return_value = "bash"
        assert p.get_status("ctrl+p commands") == TerminalStatus.UNKNOWN


def test_native_completed_on_launch_shell_is_not_ready_during_init():
    p = provider()
    p._shell_baseline = "bash"
    with (
        patch("cli_agent_orchestrator.providers.opencode_cli.get_backend") as backend,
        patch("cli_agent_orchestrator.backends.registry._backend") as native,
    ):
        backend.return_value.get_pane_current_command.return_value = "bash"
        native.get_native_status.return_value = TerminalStatus.COMPLETED
        native.get_history.return_value = LAUNCH_SHELL_PANE
        native.supports_event_inbox.return_value = True
        assert p.get_status("") == TerminalStatus.UNKNOWN


def test_unknown_foreground_is_not_ready_and_does_not_latch():
    p = provider()
    p._shell_baseline = "bash"
    with (
        patch("cli_agent_orchestrator.providers.opencode_cli.get_backend") as backend,
        patch("cli_agent_orchestrator.backends.registry._backend") as native,
    ):
        backend.return_value.get_pane_current_command.return_value = None
        native.get_native_status.return_value = TerminalStatus.IDLE
        native.get_history.return_value = LAUNCH_SHELL_PANE
        native.supports_event_inbox.return_value = True
        assert p.get_status("") == TerminalStatus.UNKNOWN
        assert p._opencode_took_over is False


@pytest.mark.asyncio
async def test_unknown_foreground_then_shell_does_not_look_like_a_crash():
    p = provider()
    p._shell_baseline = "bash"
    p._startup_history = "user@host ~ % "
    with patch("cli_agent_orchestrator.providers.opencode_cli.get_backend") as backend:
        backend.return_value.get_history.return_value = LAUNCH_SHELL_PANE
        backend.return_value.get_pane_current_command.return_value = None
        await p._check_startup()
        assert p._opencode_took_over is False
        backend.return_value.get_pane_current_command.return_value = "bash"
        await p._check_startup()
        assert p._opencode_took_over is False


@pytest.mark.asyncio
async def test_shell_only_grace_then_fails():
    p = provider()
    p._shell_baseline = "bash"
    p._startup_history = "user@host ~ % "
    with patch("cli_agent_orchestrator.providers.opencode_cli.get_backend") as backend:
        backend.return_value.get_pane_current_command.return_value = "bash"
        backend.return_value.get_history.return_value = "sh: 1: opencode: not found\n"
        for _ in range(SHELL_ONLY_GRACE_POLLS):
            await p._check_startup()
        with pytest.raises(ProviderExitedError, match="failed during initialization"):
            await p._check_startup()


@pytest.mark.asyncio
async def test_initialize_does_not_accept_a_launch_shell_ready_status():
    p = provider()
    calls = {"n": 0}

    async def wait_ready(*args, on_poll, **kwargs):
        del args, kwargs
        await on_poll()
        calls["n"] += 1
        return calls["n"] == 1

    with (
        patch("cli_agent_orchestrator.providers.opencode_cli.get_backend") as backend,
        patch(
            "cli_agent_orchestrator.providers.opencode_cli.wait_for_shell",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "cli_agent_orchestrator.providers.opencode_cli.detect_opencode_major",
            return_value=2,
        ),
        patch(
            "cli_agent_orchestrator.providers.opencode_cli.wait_until_status",
            side_effect=wait_ready,
        ),
        patch(
            "cli_agent_orchestrator.providers.opencode_cli.asyncio.sleep",
            new=AsyncMock(),
        ),
    ):
        backend.return_value.get_pane_current_command.return_value = "bash"
        backend.return_value.get_history.return_value = LAUNCH_SHELL_PANE
        with pytest.raises(TimeoutError, match="never replaced the shell"):
            await p.initialize()
    assert p._initialized is False
    assert calls["n"] >= 2


@pytest.mark.asyncio
async def test_initialize_resets_a_stale_takeover_latch():
    p = provider()
    p._opencode_took_over = True
    phase = {"ready": False}
    footer = "ctrl+p menu"

    def pane_command(*_args):
        return "opencode" if phase["ready"] else "bash"

    def history(*_args, **_kwargs):
        text = LAUNCH_SHELL_PANE
        if phase["ready"]:
            return text + footer
        return text

    async def wait_ready(*args, on_poll, **kwargs):
        del args, kwargs
        await on_poll()
        phase["ready"] = True
        await on_poll()
        return True

    with (
        patch("cli_agent_orchestrator.providers.opencode_cli.get_backend") as backend,
        patch("cli_agent_orchestrator.backends.registry._backend") as native,
        patch(
            "cli_agent_orchestrator.providers.opencode_cli.wait_for_shell",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "cli_agent_orchestrator.providers.opencode_cli.detect_opencode_major",
            return_value=2,
        ),
        patch(
            "cli_agent_orchestrator.providers.opencode_cli.wait_until_status",
            side_effect=wait_ready,
        ),
    ):
        backend.return_value.get_pane_current_command.side_effect = pane_command
        backend.return_value.get_history.side_effect = history
        native.get_pane_current_command.side_effect = pane_command
        native.get_history.side_effect = history
        native.get_native_status.return_value = TerminalStatus.IDLE
        native.supports_event_inbox.return_value = True
        assert await p.initialize() is True
        assert p._initialized


def test_cleanup_clears_the_takeover_latch():
    p = provider()
    p._opencode_took_over = True
    p._shell_baseline = "bash"
    p._initialized = True
    p.cleanup()
    assert p._opencode_took_over is False
    assert p._shell_baseline is None
    assert p._initialized is False


@pytest.mark.parametrize("ansi", [False, True])
def test_manager_restores_legacy_permission_dialog(ansi):

    from cli_agent_orchestrator.providers.manager import ProviderManager
    from cli_agent_orchestrator.utils.text import strip_terminal_escapes

    frame = (Path(__file__).parent / "fixtures/opencode_cli_permission.ansi.txt").read_text()
    if not ansi:
        frame = strip_terminal_escapes(frame)
    metadata = {
        "provider": "opencode_cli",
        "tmux_session": "session",
        "tmux_window": "worker",
        "agent_profile": "developer",
    }
    with (
        patch(
            "cli_agent_orchestrator.providers.manager.get_terminal_metadata", return_value=metadata
        ),
        patch("cli_agent_orchestrator.providers.opencode_cli.get_backend") as backend,
    ):
        backend.return_value.get_history.return_value = frame
        restored = ProviderManager().get_provider("worker")
    assert restored.runtime_variant == "opencode-v1"
    assert restored.get_status(frame) == TerminalStatus.WAITING_USER_ANSWER
    assert (
        restored.get_status_from_screen(strip_terminal_escapes(frame).splitlines())
        == TerminalStatus.WAITING_USER_ANSWER
    )


@pytest.mark.parametrize(
    "task,body,error",
    [
        ("task", "Answer without a user marker", "No user message"),
        (" \t\n", "› task\n\nAnswer", "Empty OpenCode Mini dispatched task"),
        ("task", "› task\n\n", "does not match"),
        ("long task", "› long", "does not match"),
    ],
)
def test_mini_rejects_unverifiable_response_boundaries(task, body, error):
    p = provider()
    p.record_dispatched_message(task)
    with pytest.raises(OutputExtractionRejected, match=error):
        p.extract_last_message_from_script(body + "\ndeveloper · Model · 2s")


def test_v2_footer_takes_precedence_over_old_permission_heading_on_restore():
    p = provider()
    with patch("cli_agent_orchestrator.providers.opencode_cli.get_backend") as backend:
        backend.return_value.get_history.return_value = "△ Permission required\nctrl+p menu"
        p.restore_runtime_variant(None)
    assert p.runtime_variant == "opencode-v2"
    assert p.get_status("△ Permission required\nctrl+p menu") == TerminalStatus.IDLE
