"""Codex's hooks review: a startup dialog that CAO must neither answer nor type into.

The ``codex_hooks_*_v0180`` fixtures are ``tmux capture-pane -p`` output of Codex
0.180.0 with one SessionStart hook that was never reviewed: the menu it draws
before its composer, the table behind "1. Review hooks" (opened with ``/hooks``,
at 220 and at 50 columns), and the pane after Escape closed the table. Only the
project path was changed.
"""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers.codex import CodexProvider, _startup_state

FIXTURES = Path(__file__).parent / "fixtures"
DIALOGS = {
    name: (FIXTURES / f"codex_hooks_{name}_v0180.txt").read_text(encoding="utf-8")
    for name in ("menu", "panel", "panel_narrow")
}
CLOSED = (FIXTURES / "codex_hooks_closed_v0180.txt").read_text(encoding="utf-8")
every_dialog = pytest.mark.parametrize("name", sorted(DIALOGS))


@pytest.fixture
def backend():
    """tmux's shape: no native status, and Codex is the pane's foreground process."""
    backend = MagicMock()
    backend.get_native_status.return_value = None
    backend.supports_event_inbox.return_value = False
    backend.get_pane_current_command.return_value = "codex"
    with patch("cli_agent_orchestrator.backends.registry._backend", backend):
        yield backend


def _provider(initialized: bool = True) -> CodexProvider:
    provider = CodexProvider("test1234", "test-session", "window-0")
    provider._initialized = initialized
    return provider


@every_dialog
@pytest.mark.parametrize("initialized", [False, True])
def test_dialog_reads_as_waiting_on_the_user(backend, name, initialized):
    provider = _provider(initialized)
    pane = DIALOGS[name]
    assert provider.get_status(pane) == TerminalStatus.WAITING_USER_ANSWER
    assert provider.get_status_from_screen(pane.split("\n")) == TerminalStatus.WAITING_USER_ANSWER


def test_table_without_unreviewed_hooks_reads_as_waiting(backend):
    """``/hooks`` with nothing to review has another footer, and eats input too."""
    pane = DIALOGS["panel"].replace(
        "t trust all · enter review · esc close", "enter details · esc close"
    )
    assert pane != DIALOGS["panel"]
    assert _provider().get_status(pane) == TerminalStatus.WAITING_USER_ANSWER


def test_closed_dialog_reads_as_idle(backend):
    assert _provider().get_status(CLOSED) == TerminalStatus.IDLE


@every_dialog
def test_dialog_left_above_the_composer_is_history(backend, name):
    pane = DIALOGS[name].rstrip() + "\n\n" + CLOSED
    assert _provider().get_status(pane) == TerminalStatus.IDLE


@every_dialog
def test_reply_that_quotes_the_dialog_is_not_waiting(backend, name):
    composer = CLOSED[CLOSED.index("────") :]
    pane = f"› what did the screen show?\n\n• It showed:\n{DIALOGS[name].rstrip()}\n\n{composer}"
    assert _provider().get_status(pane) != TerminalStatus.WAITING_USER_ANSWER


def test_half_drawn_menu_holds_startup(backend):
    """Without its footer the menu's "› 1. Review hooks" row would read as ready."""
    pane = DIALOGS["menu"].replace("  enter confirm · esc skip", "").rstrip()
    assert _startup_state(pane) == "transitional"
    assert _provider(initialized=False).get_status(pane) == TerminalStatus.WAITING_USER_ANSWER


@pytest.mark.asyncio
@every_dialog
async def test_startup_handler_settles_and_sends_no_key(backend, name):
    backend.get_history.return_value = DIALOGS[name]
    outcome = await _provider(False)._handle_trust_prompt(idle_gap=20.0, outer_timeout=5.0)
    assert outcome == "settled"
    backend.send_keys.assert_not_called()
    backend.send_special_key.assert_not_called()


@pytest.mark.asyncio
async def test_initialize_succeeds_with_the_menu_on_screen(backend):
    """The terminal stays up for a person to answer, instead of a failed start."""
    backend.get_history.return_value = DIALOGS["menu"]
    backend.get_pane_current_command.side_effect = ["zsh"] + ["codex"] * 20
    module = "cli_agent_orchestrator.providers.codex"
    with (
        patch(f"{module}.wait_for_shell", AsyncMock(return_value=True)),
        patch(f"{module}.wait_until_status", AsyncMock(return_value=True)),
        patch(f"{module}.asyncio.sleep", AsyncMock()),
    ):
        assert await _provider(False).initialize() is True
    backend.send_special_key.assert_not_called()


class TestNativeStatus:
    """herdr supplies its own agent state, which does not have to know this dialog."""

    @every_dialog
    @pytest.mark.parametrize("native", [TerminalStatus.IDLE, TerminalStatus.COMPLETED])
    def test_ready_verdict_with_the_dialog_open_is_waiting(self, backend, name, native):
        backend.get_native_status.return_value = native
        backend.get_history.return_value = DIALOGS[name]
        assert _provider().get_status("") == TerminalStatus.WAITING_USER_ANSWER

    @pytest.mark.parametrize("pane", [CLOSED, "", RuntimeError("herdr failed")])
    def test_native_verdict_stands_without_a_dialog(self, backend, pane):
        backend.get_native_status.return_value = TerminalStatus.IDLE
        backend.get_history.side_effect = [pane]
        assert _provider().get_status("") == TerminalStatus.IDLE
