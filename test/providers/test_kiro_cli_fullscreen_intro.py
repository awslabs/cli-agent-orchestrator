"""Kiro 3.14.0's first-launch fullscreen picker fails startup at once (#2143)."""

from pathlib import Path
from test.providers.test_kiro_cli_v3_launch import _KC, FakePane
from unittest.mock import patch

import pytest

from cli_agent_orchestrator.models.kiro_engine import KiroEngine
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers.kiro_cli import KiroCliProvider, _refuse_fullscreen_intro
from cli_agent_orchestrator.providers.kiro_v3_schema import KiroV3Refusal

FIXTURES = Path(__file__).parent / "fixtures"
PICKER = (FIXTURES / "kiro_cli_tui_3_14_0_fullscreen_intro.txt").read_text(encoding="utf-8")
CONSENT = (FIXTURES / "kiro_trust_all_tools_dialog_active.txt").read_text(encoding="utf-8")
IDLE = "›  ask a question or describe a task ↵\n"


class ConsentThenPickerPane(FakePane):
    def send_special_key(self, _session, _window, key):
        self.keys.append(key)
        if key == "Enter":
            self.screen = PICKER


async def _launch(pane, engine):
    provider = KiroCliProvider("t1234567", "sess", "win", "v3ro", engine=engine)
    with (
        patch(f"{_KC}.get_backend", return_value=pane),
        patch(f"{_KC}.wait_for_shell", return_value=True),
        patch(f"{_KC}.get_server_settings", return_value={"provider_init_timeout": 2}),
        patch(f"{_KC}.load_agent_profile", side_effect=FileNotFoundError("no profile")),
        patch("cli_agent_orchestrator.services.status_monitor.status_monitor") as monitor,
    ):
        monitor.get_status.side_effect = lambda _terminal: provider.get_status(pane.screen)
        await provider.initialize()
    return provider


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", [KiroEngine.V2, KiroEngine.V3])
async def test_fullscreen_picker_refuses_startup_at_once(tmp_path, engine):
    pane = FakePane(str(tmp_path), ready=PICKER)
    provider = KiroCliProvider("t1234567", "sess", "win", "v3ro", engine=engine)
    assert provider.get_status(PICKER) == TerminalStatus.PROCESSING
    with pytest.raises(KiroV3Refusal, match="Fullscreen is here") as excinfo:
        await _launch(pane, engine)
    assert excinfo.value.code == "kiro_startup_fullscreen_dialog"
    assert "kiro-cli settings chat.startFullscreen false" in str(excinfo.value)
    assert pane.keys == []
    assert pane.texts == [pane.command]


@pytest.mark.asyncio
async def test_v2_fullscreen_picker_after_consent_refuses_and_sends_no_further_key(tmp_path):
    pane = ConsentThenPickerPane(str(tmp_path), ready=CONSENT)
    with pytest.raises(KiroV3Refusal, match="Fullscreen is here"):
        await _launch(pane, KiroEngine.V2)
    assert pane.keys == ["Down", "Enter"]
    assert pane.texts == [pane.command]


@pytest.mark.parametrize(
    "screen",
    [
        PICKER + "\n" + IDLE,
        PICKER.replace("esc to skip · ↑↓ to navigate · ↵ to select", ""),
        PICKER.replace("Skip for now", ""),
        PICKER.replace("Fullscreen is here. We suggest it:", "Another dialog"),
        "❯ Something else\n esc to skip · ↑↓ to navigate · ↵ to select\n",
        CONSENT,
    ],
    ids=["answered", "no_footer", "no_option", "no_title", "other_selector", "consent"],
)
def test_other_screens_are_not_the_fullscreen_picker(screen):
    _refuse_fullscreen_intro(screen)


@pytest.mark.asyncio
async def test_v2_unread_startup_screen_keeps_waiting_for_the_prompt(tmp_path):
    pane = FakePane(str(tmp_path), ready="plain")
    provider = KiroCliProvider("t1234567", "sess", "win", "v3ro", engine=KiroEngine.V2)
    with (
        patch(f"{_KC}.get_backend", return_value=pane),
        patch.object(pane, "get_history", side_effect=RuntimeError("capture failed")),
        patch(f"{_KC}.get_server_settings", return_value={"provider_init_timeout": 2}),
        patch("cli_agent_orchestrator.services.status_monitor.status_monitor") as monitor,
    ):
        monitor.get_status.return_value = TerminalStatus.IDLE
        assert await provider._wait_ready_accepting_trust_dialog() is True
    assert pane.keys == []


@pytest.mark.parametrize("selected", [0, 1, 2])
def test_fullscreen_picker_refuses_each_selected_option_with_terminal_escapes(selected):
    options = ["Use fullscreen", "Skip for now", "Keep inline, don't ask again"]
    lines = []
    for line in PICKER.splitlines():
        plain = line.strip().removeprefix("❯").strip()
        if plain in options:
            index = options.index(plain)
            line = "    " + ("❯ " if index == selected else "  ") + plain
        lines.append("\x1b[32m" + line + "\x1b[0m")
    screen = "\n".join(lines)
    with pytest.raises(KiroV3Refusal) as excinfo:
        _refuse_fullscreen_intro(screen)
    assert excinfo.value.code == "kiro_startup_fullscreen_dialog"
