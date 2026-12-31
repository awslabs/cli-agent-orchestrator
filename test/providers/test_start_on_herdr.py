"""On herdr, the program in front of the pane does not decide how a start goes.

herdr shows a shell that runs a slow hook before the launch the same way as a
shell at its prompt. So during a start the shell in front is not an exit there.
It counts once the start has succeeded. OpenCode has no exit check there at all.
"""

from unittest.mock import AsyncMock, Mock, patch

import pytest

from cli_agent_orchestrator.backends.herdr_backend import HerdrBackend
from cli_agent_orchestrator.backends.tmux_backend import TmuxBackend
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.providers.base import ProviderExitedError
from cli_agent_orchestrator.providers.codex import CodexProvider
from cli_agent_orchestrator.providers.kiro_cli import KiroCliProvider
from cli_agent_orchestrator.providers.omp import OmpProvider
from cli_agent_orchestrator.providers.opencode_cli import (
    SHELL_ONLY_GRACE_POLLS,
    OpenCodeCliProvider,
)
from cli_agent_orchestrator.providers.vibe_cli import VibeCliProvider
from cli_agent_orchestrator.services import terminal_service

PANE = ("1e293d67", "cao-session", "developer-abcd", "developer")
METADATA = {"tmux_session": PANE[1], "tmux_window": PANE[2]}


@pytest.fixture
def use(monkeypatch):
    """Make a stand-in for the given backend class the active backend."""

    def _use(kind):
        backend = Mock(spec=kind, foreground_shows_start=kind.foreground_shows_start)
        backend.get_pane_current_command.return_value = "bash"
        backend.get_history.return_value = "  >_ OpenAI Codex (v0.162.1)\n› \n"
        backend.get_native_status.return_value = None
        monkeypatch.setattr("cli_agent_orchestrator.backends.registry._backend", backend)
        return backend

    return _use


def _refused(provider) -> bool:
    """Whether CAO refuses a message or a key for this terminal now."""
    return terminal_service._pane_back_at_shell(provider, METADATA) is not None


@pytest.mark.parametrize("kind", [CodexProvider, KiroCliProvider, OmpProvider, VibeCliProvider])
def test_the_shell_counts_only_after_the_start(use, kind):
    use(HerdrBackend)
    provider = kind(*PANE)
    provider.shell_baseline = "bash"
    assert not _refused(provider)

    provider._initialized = True
    assert _refused(provider)


def test_on_tmux_the_shell_counts_from_the_launch(use):
    use(TmuxBackend)
    provider = CodexProvider(*PANE)
    provider.shell_baseline = "bash"
    assert _refused(provider)


async def _start_codex(fronts):
    """Run a Codex start; every poll of the readiness wait sees the next program in front."""
    provider = CodexProvider(*PANE[:3], None)
    from cli_agent_orchestrator.backends.registry import get_backend

    async def wait_ready(*_args, on_poll, **_kwargs):
        for front in fronts:
            get_backend().get_pane_current_command.return_value = front
            # What the wait reads: a shell in front must not turn a ready screen into ERROR.
            assert provider.get_status("") == TerminalStatus.IDLE
            await on_poll()
        return True

    module = "cli_agent_orchestrator.providers.codex."
    with (
        patch(module + "wait_for_shell", AsyncMock(return_value=True)),
        patch(module + "wait_until_status", side_effect=wait_ready),
        patch(module + "asyncio.sleep", AsyncMock()),
    ):
        assert await provider.initialize() is True
    return provider


@pytest.mark.asyncio
@pytest.mark.parametrize("fronts", [["bash", "bash", "codex"], ["direnv", "bash"]])
async def test_a_slow_shell_hook_does_not_end_a_codex_start(use, fronts, caplog):
    use(HerdrBackend)
    provider = await _start_codex(fronts)

    assert provider.shell_baseline == "bash"
    assert _refused(provider) is (fronts[-1] == "bash")
    assert "could not be read before launching" not in caplog.text


@pytest.mark.asyncio
async def test_on_tmux_the_shell_in_front_still_ends_a_codex_start(use):
    use(TmuxBackend).supports_event_inbox.return_value = False
    provider = CodexProvider(*PANE[:3], None)
    provider.shell_baseline = "bash"
    with pytest.raises(ProviderExitedError):
        await provider._raise_if_exited_during_startup()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fronts",
    [["bash"] * (SHELL_ONLY_GRACE_POLLS + 2) + ["opencode"], ["direnv", "bash", "opencode"]],
    ids=["slow-hook", "hook-program"],
)
async def test_opencode_has_no_exit_check(use, fronts):
    backend = use(HerdrBackend)
    provider = OpenCodeCliProvider(*PANE)

    async def wait_ready(*_args, on_poll, **_kwargs):
        for backend.get_pane_current_command.return_value in fronts:
            await on_poll()
        return True

    module = "cli_agent_orchestrator.providers.opencode_cli."
    with (
        patch(module + "wait_for_shell", AsyncMock(return_value=True)),
        patch(module + "detect_opencode_major", return_value=2),
        patch(module + "wait_until_status", side_effect=wait_ready),
    ):
        assert await provider.initialize() is True

    backend.get_pane_current_command.return_value = "bash"
    assert provider.shell_baseline is None
    assert not _refused(provider)
