"""No input is typed into the shell that is left when Claude Code exits (follow-up to #1018, #2166).

The guard in ``terminal_service`` compares the pane's foreground process with the
shell read before the launch. Claude Code shares that name once it is ready, and
only if a running Claude shows another one: a ``claude`` that is a bash script
without ``exec`` shows ``bash`` for its whole life and must still get its input.

The provider's ``initialize()``, the database row, the status monitor, the inbox,
the HTTP routes and the CLI command are the real ones. The backend only records.
``launch()`` writes the shell name to the row itself, as ``create_terminal`` does.
``provider-rebuilt`` builds the provider object again from the row, as after a server
restart; the server itself, its monitor and the screen are not restarted.
"""

import asyncio
import uuid
from pathlib import Path
from test.api.conftest import client  # noqa: F401 -- fixture
from test.services.test_session_teardown_atomic import real_db  # noqa: F401 -- fixture
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import requests
from click.testing import CliRunner

from cli_agent_orchestrator.backends import registry
from cli_agent_orchestrator.backends.base import TerminalBackend
from cli_agent_orchestrator.cli.commands import session as session_command
from cli_agent_orchestrator.clients import database
from cli_agent_orchestrator.constants import API_BASE_URL
from cli_agent_orchestrator.models.terminal import ProviderExitedInputBlockedError, TerminalStatus
from cli_agent_orchestrator.providers.claude_code import ClaudeCodeProvider
from cli_agent_orchestrator.providers.manager import provider_manager
from cli_agent_orchestrator.services import terminal_service
from cli_agent_orchestrator.services.inbox_service import InboxService, inbox_service
from cli_agent_orchestrator.services.status_monitor import status_monitor

FIXTURES = Path(__file__).parents[1] / "providers" / "fixtures"
READY_SCREEN = (FIXTURES / "claude_code_865_startup_idle.txt").read_text(encoding="utf-8")
SHELL_PROMPT = "user@host:~/repo$ "
TASK = "please review `git log`"
MODULE = "cli_agent_orchestrator.providers.claude_code"


class Pane:
    """One terminal's pane: its foreground process, and what was typed after the launch."""

    def __init__(self):
        self.id = uuid.uuid4().hex[:8]
        self.front = "bash"
        self.typed = []
        self.backend = MagicMock(spec=TerminalBackend)
        self.backend.supports_event_inbox.return_value = False
        self.backend.get_native_status.return_value = None
        self.backend.get_history.return_value = READY_SCREEN
        self.backend.get_pane_current_command.side_effect = self._front
        self.backend.send_keys.side_effect = lambda _s, _w, text, **_k: self.typed.append(text)
        self.backend.send_special_key.side_effect = lambda _s, _w, key, **_k: self.typed.append(key)

    def _front(self, *_args):
        if isinstance(self.front, Exception):
            raise self.front
        return self.front

    def draw(self, text):
        status_monitor._process_chunk(self.id, text.replace("\r\n", "\n").replace("\n", "\r\n"))

    def launch(self, *, before="bash", running="claude"):
        """Run the real ``initialize()`` and store the row, as ``create_terminal`` does."""
        provider = ClaudeCodeProvider(self.id, "cao-s", "w-1")
        self.front = before

        async def _ready(*_args, **_kwargs):
            self.front = running
            return True

        with (
            patch(f"{MODULE}.wait_for_shell", AsyncMock(return_value=True)),
            patch(f"{MODULE}.wait_until_status", AsyncMock(side_effect=_ready)),
            patch.object(provider, "_build_claude_command", return_value="claude"),
            patch.object(provider, "_ensure_skip_bypass_prompt_setting"),
            patch.object(provider, "_handle_startup_prompts", AsyncMock()),
            patch.object(provider, "wait_until_input_ready", AsyncMock(return_value=True)),
        ):
            assert asyncio.run(provider.initialize()) is True
        assert self.typed == ["claude"]
        self.typed.clear()
        database.create_terminal(self.id, "cao-s", "w-1", "claude_code")
        if provider.shell_baseline:
            database.update_terminal_shell_command(self.id, provider.shell_baseline)
        provider_manager._providers[self.id] = provider
        self.draw(READY_SCREEN)
        return provider

    def exit_to_shell(self):
        self.front = "bash"
        self.draw("\n" + SHELL_PROMPT)
        # The screen still reads as ready, so the status alone does not stop input.
        assert status_monitor.get_status(self.id) == TerminalStatus.IDLE

    def rebuild_provider(self):
        """Forget only the provider object; the next lookup builds it again from the row."""
        provider_manager._providers.pop(self.id)


@pytest.fixture
def pane(real_db, monkeypatch):
    found = Pane()
    monkeypatch.setattr(registry, "_backend", found.backend)
    monkeypatch.setattr(InboxService, "_confirm_submitted", lambda *_a, **_k: True)
    monkeypatch.setattr(terminal_service, "inject_memory_context", lambda text, *_a, **_k: text)
    monkeypatch.setattr(ClaudeCodeProvider, "paste_submit_delay", 0.0)
    yield found
    provider_manager._providers.pop(found.id, None)
    status_monitor.clear_terminal(found.id)


@pytest.fixture
def cao(client, monkeypatch):
    """Send the CLI's HTTP calls to the real app, without a port."""

    def _request(method):
        def _send(url, **kwargs):
            answer = client.request(method, url.removeprefix(API_BASE_URL), **kwargs)
            response = requests.Response()
            response.status_code, response._content = answer.status_code, answer.content
            response.url = url
            return response

        return _send

    monkeypatch.setattr(session_command.api_http, "get", _request("GET"))
    monkeypatch.setattr(session_command.api_http, "post", _request("POST"))
    return CliRunner()


def _inbox(pane):
    message = database.create_inbox_message("aaaaaaaa", pane.id, TASK)
    inbox_service.deliver_pending(pane.id)
    (row,) = [m for m in database.get_inbox_messages(pane.id) if m.id == message.id]
    return row.status.value


def _session_send(cao, pane):
    return cao.invoke(
        session_command.session, ["send", "cao-s", TASK, "--terminal", pane.id, "--async"]
    )


class TestAfterClaudeExits:
    @pytest.fixture(autouse=True, params=["same-provider", "provider-rebuilt"])
    def _exited(self, request, pane):
        pane.launch()
        pane.exit_to_shell()
        if request.param == "provider-rebuilt":
            pane.rebuild_provider()

    def test_inbox_message_is_not_typed(self, pane):
        assert _inbox(pane) == "failed"
        assert pane.typed == []

    def test_input_is_not_typed(self, pane, client):
        response = client.post(f"/terminals/{pane.id}/input", params={"message": TASK})
        assert response.status_code == 409
        assert "bare shell" in response.text
        assert pane.typed == []

    def test_key_is_not_typed(self, pane, client):
        response = client.post(f"/terminals/{pane.id}/key", params={"key": "Enter"})
        assert response.status_code == 409
        assert pane.typed == []

    def test_cao_session_send_is_not_typed(self, pane, cao):
        result = _session_send(cao, pane)
        assert result.exit_code != 0
        assert "409" in result.output
        assert pane.typed == []


# What the pane shows before the launch, and while Claude Code runs.
RUNNING = {
    "claude": {},
    "wrapper-script-without-exec": {"before": "bash", "running": "bash"},
    "shell-could-not-be-read": {"before": None, "running": "claude"},
    "shell-read-failed": {"before": RuntimeError("tmux gone"), "running": "claude"},
    "claude-could-not-be-read": {"before": "bash", "running": None},
}


class TestWhileClaudeRuns:
    """Controls: a running Claude Code gets everything, however its launch looks."""

    @pytest.fixture(autouse=True, params=list(RUNNING))
    def _running(self, request, pane):
        pane.launch(**RUNNING[request.param])

    @pytest.fixture(autouse=True, params=["same-provider", "provider-rebuilt"])
    def _rebuilt(self, request, _running, pane):
        if request.param == "provider-rebuilt":
            pane.rebuild_provider()

    def test_inbox_message_is_typed(self, pane):
        assert _inbox(pane) == "delivered"
        assert len(pane.typed) == 1 and TASK in pane.typed[0]

    def test_input_is_typed(self, pane, client):
        response = client.post(f"/terminals/{pane.id}/input", params={"message": TASK})
        assert response.status_code == 200
        assert pane.typed == [TASK]

    def test_key_is_typed(self, pane, client):
        response = client.post(f"/terminals/{pane.id}/key", params={"key": "Enter"})
        assert response.status_code == 200
        assert pane.typed == ["Enter"]

    def test_cao_session_send_is_typed(self, pane, cao):
        result = _session_send(cao, pane)
        assert result.exit_code == 0, result.output
        assert pane.typed == [TASK]


class TestRecordedShell:
    @pytest.mark.parametrize("how", list(RUNNING))
    def test_only_a_name_that_tells_the_two_apart_is_recorded(self, pane, how):
        provider = pane.launch(**RUNNING[how])
        expected = "bash" if how == "claude" else None
        assert provider.shell_baseline == expected
        assert database.get_terminal_metadata(pane.id)["shell_command"] == expected

    def test_a_relaunch_in_the_same_pane_gets_input_again(self, pane):
        pane.launch()
        pane.exit_to_shell()
        with pytest.raises(ProviderExitedInputBlockedError):
            terminal_service.send_input(pane.id, TASK)

        pane.front = "claude"
        pane.draw(READY_SCREEN)
        assert terminal_service.send_input(pane.id, TASK) is True
        assert pane.typed == [TASK]

    def test_it_is_not_recorded_before_claude_is_ready(self, pane):
        """A name set earlier would refuse input to a wrapper that is still starting."""
        provider = ClaudeCodeProvider(pane.id, "cao-s", "w-1")
        seen = []

        async def _never_ready(*_args, **_kwargs):
            seen.append(provider.shell_baseline)
            return False

        with (
            patch(f"{MODULE}.wait_for_shell", AsyncMock(return_value=True)),
            patch(f"{MODULE}.wait_until_status", AsyncMock(side_effect=_never_ready)),
            patch.object(provider, "_build_claude_command", return_value="claude"),
            patch.object(provider, "_ensure_skip_bypass_prompt_setting"),
            patch.object(provider, "_handle_startup_prompts", AsyncMock()),
        ):
            with pytest.raises(TimeoutError):
                asyncio.run(provider.initialize())
        assert seen == [None]
        assert provider.shell_baseline is None
