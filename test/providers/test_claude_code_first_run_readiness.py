"""A fresh Claude Code launch is ready on the empty composer, not on the Welcome banner.

On a first run in a new folder Claude Code draws its "Welcome to Claude Code" /
"Claude Code v…" banner and THEN the folder-trust dialog. The startup handler used to
return as soon as the banner matched, so the trust dialog was never answered and init
timed out behind it (seen on 3 of 5 tool-less workflow-step launches). A fresh launch
now keeps polling, and answering dialogs, until the empty composer is drawn. A resumed
session keeps its rule: the banner or the bannerless composer (#1277).

Frames are recorded captures: the 2.1.288 startup screen (banner + ``❯ Try "..."``
composer) and the 2.1.322 trust dialog with "No, exit" preselected.
"""

from pathlib import Path
from test.providers.claude_ready_screen import BANNER_ONLY, READY_SCREEN
from unittest.mock import AsyncMock, patch

import pytest

from cli_agent_orchestrator.providers.claude_code import ClaudeCodeProvider

FIXTURES = Path(__file__).parent / "fixtures"
TRUST_DIALOG = (FIXTURES / "claude_code_1277_resume_trust_dialog.txt").read_text()
RESUMED_LONG = (FIXTURES / "claude_code_1277_resumed_ready_long.txt").read_text()
RESUME_ID = "00000000-0000-4000-8000-000000001277"


class _Clock:
    """A monotonic clock that advances one second per read."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        self.now += 1.0
        return self.now


async def _run(provider, frames, *, outer_timeout=60.0, idle_gap=20.0):
    """Run the real startup handler over ``frames`` (each read is the next; the last repeats)."""
    clock = _Clock()
    frames = list(frames)

    def _history(*_a, **_k):
        return frames.pop(0) if len(frames) > 1 else frames[0]

    with (
        patch("cli_agent_orchestrator.backends.registry._backend") as backend,
        patch("cli_agent_orchestrator.providers.claude_code.time.monotonic", clock),
        patch("cli_agent_orchestrator.providers.claude_code.asyncio.sleep", AsyncMock()),
    ):
        backend.get_history.side_effect = _history
        await provider._handle_startup_prompts(idle_gap=idle_gap, outer_timeout=outer_timeout)
    return backend, clock


def _fresh() -> ClaudeCodeProvider:
    return ClaudeCodeProvider("tready", "sess", "win")


def _resumed() -> ClaudeCodeProvider:
    return ClaudeCodeProvider("tready", "sess", "win", resume_session_id=RESUME_ID)


@pytest.mark.asyncio
async def test_banner_then_trust_then_composer_answers_trust_once_and_is_ready():
    """The P13 first run: the banner first, the trust dialog after it, then the REPL."""
    provider = _fresh()
    # The dialog and the REPL draw below the banner, which stays in the buffer. The
    # idle gap is pinned past the cap, so only the composer can end the loop early.
    backend, clock = await _run(
        provider,
        [
            BANNER_ONLY,
            BANNER_ONLY,
            BANNER_ONLY + TRUST_DIALOG,
            BANNER_ONLY + TRUST_DIALOG + READY_SCREEN,
        ],
        idle_gap=1000.0,
    )

    # "No, exit" is preselected in the recorded dialog: Down, then Enter, once.
    assert [c.args[2] for c in backend.send_special_key.call_args_list] == ["Down", "Enter"]
    backend.send_keys.assert_not_called()
    assert backend.get_history.call_count == 4
    assert clock.now < 60
    assert provider._startup_ready_seen is True


@pytest.mark.asyncio
async def test_welcome_banner_alone_is_not_ready():
    """Banner and nothing else: not ready, and the handler stops one idle gap after it.

    The banner starts the idle-gap clock (as a handled prompt does), so a screen that
    never draws a two-rail composer costs the idle gap, not the whole outer cap.
    """
    provider = _fresh()
    for banner in (BANNER_ONLY, "Welcome to Claude Code v2.1.235"):
        backend, clock = await _run(provider, [banner], outer_timeout=60.0, idle_gap=20.0)

        assert 20 <= clock.now < 30
        assert provider._startup_ready_seen is False
        backend.send_special_key.assert_not_called()
        backend.send_keys.assert_not_called()


@pytest.mark.asyncio
async def test_fresh_legacy_one_rail_screen_stops_after_the_idle_gap():
    """#1855 follow-up: the older TUI draws one rail ABOVE ❯ and none below it.

    extract_current_composer returns None for it, so the composer check never passes.
    The banner on the same screen starts the idle-gap clock, and the handler ends after
    the idle gap instead of running to the outer cap. It is not the ready signal:
    wait_until_status() stays the readiness gate.
    """
    rule = "─" * 40
    legacy = f"{BANNER_ONLY}\n{rule}\n❯ \n  ? for shortcuts\n"
    provider = _fresh()
    assert provider.extract_current_composer(legacy) is None

    backend, clock = await _run(provider, [legacy], outer_timeout=60.0, idle_gap=5.0)

    assert 5 <= clock.now < 15
    assert provider._startup_ready_seen is False
    backend.send_special_key.assert_not_called()
    backend.send_keys.assert_not_called()


@pytest.mark.asyncio
async def test_trust_dialog_inside_the_banner_idle_gap_is_still_answered():
    """The banner clock does not cut off the first-run trust dialog that follows it."""
    provider = _fresh()
    backend, clock = await _run(
        provider,
        [
            BANNER_ONLY,
            BANNER_ONLY,
            BANNER_ONLY + TRUST_DIALOG,
            BANNER_ONLY + TRUST_DIALOG + READY_SCREEN,
        ],
        idle_gap=10.0,
    )

    assert [c.args[2] for c in backend.send_special_key.call_args_list] == ["Down", "Enter"]
    assert backend.get_history.call_count == 4
    assert clock.now < 60
    assert provider._startup_ready_seen is True


@pytest.mark.asyncio
async def test_no_banner_keeps_waiting_to_the_outer_cap():
    """Without a banner or a prompt the idle clock never starts (issue #400 rule).

    A cold start can draw its first screen late, so a launch that has shown nothing CAO
    recognises (here only the echoed launch command) still waits for the outer cap.
    """
    echoed = "user@host:/tmp/proj$ claude --append-system-prompt '> `memory_store` tools'\n"
    provider = _fresh()
    backend, clock = await _run(provider, [echoed], outer_timeout=30.0, idle_gap=5.0)

    assert clock.now >= 30
    assert provider._startup_ready_seen is False
    backend.send_special_key.assert_not_called()


@pytest.mark.asyncio
async def test_fresh_launch_with_the_composer_is_ready_at_once():
    """A normal fresh launch (folder already trusted) is ready on its first read."""
    provider = _fresh()
    backend, clock = await _run(provider, [READY_SCREEN])

    assert backend.get_history.call_count == 1
    assert clock.now < 10
    backend.send_special_key.assert_not_called()
    backend.send_keys.assert_not_called()
    assert provider._startup_ready_seen is True


@pytest.mark.asyncio
async def test_fresh_launch_with_text_in_the_composer_is_not_the_ready_screen():
    """Only the EMPTY composer counts (bare ❯ or the Try placeholder), not typed text."""
    rule = "─" * 40
    typed = f"{BANNER_ONLY}\n{rule}\n❯ some text a user typed\n{rule}\n"
    provider = _fresh()
    _backend, clock = await _run(provider, [typed], outer_timeout=60.0, idle_gap=20.0)

    # Not ready; the banner above it ends the wait one idle gap later.
    assert 20 <= clock.now < 30
    assert provider._startup_ready_seen is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "screen", [BANNER_ONLY, RESUMED_LONG], ids=["banner_only", "composer_without_banner"]
)
async def test_resumed_session_rule_is_unchanged(screen):
    """A resume is still ready on the banner alone or on the bannerless composer."""
    provider = _resumed()
    backend, clock = await _run(provider, [screen])

    assert backend.get_history.call_count == 1
    assert clock.now < 10
    assert provider._startup_ready_seen is True
