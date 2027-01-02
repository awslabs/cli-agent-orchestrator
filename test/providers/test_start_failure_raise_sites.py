"""Each provider's start timeouts declare their ``POST /sessions`` reason where they are raised.

A provider's readiness wait raises ``provider_not_ready_error(...)`` and says itself whether that
wait follows ``provider_init_timeout``; its shell wait raises ``shell_not_ready_error(...)``. Both are
plain ``TimeoutError``s, as before. These tests tie the
declaration to the provider's own source and, for a sample, to the wait it really made, so a
provider change cannot leave a client giving the wrong remedy.
"""

import ast
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cli_agent_orchestrator.models.provider import ProviderType
from cli_agent_orchestrator.providers.base import ProviderExitedError
from cli_agent_orchestrator.providers.hermes import HermesProvider
from cli_agent_orchestrator.providers.minimax_code import MiniMaxCodeProvider
from cli_agent_orchestrator.providers.mock_cli import MockCliProvider
from cli_agent_orchestrator.providers.omp import OmpProvider
from cli_agent_orchestrator.utils.start_failure import (
    StartReason,
    start_failure_of,
)

PROVIDERS = Path(__file__).resolve().parents[2] / "src" / "cli_agent_orchestrator" / "providers"

# module -> (provider type, whether its readiness wait follows provider_init_timeout). A wait
# of max(floor, T) follows it only while T is at least the floor (pr-review F5 on c2aa71df):
# its raise site says so with that comparison, given here as its source text.
EXPECTED = {
    "antigravity_cli": (ProviderType.ANTIGRAVITY_CLI, "init_timeout >= default_ready_timeout"),
    "claude_code": (ProviderType.CLAUDE_CODE, True),
    "codex": (ProviderType.CODEX, True),
    "copilot_cli": (ProviderType.COPILOT_CLI, False),  # a 60 s loop
    "cursor_cli": (ProviderType.CURSOR_CLI, True),
    "grok_cli": (ProviderType.GROK_CLI, True),
    "hermes": (ProviderType.HERMES, False),  # 120 s
    "kimi_cli": (ProviderType.KIMI_CLI, "init_timeout >= READY_TIMEOUT_FLOOR_S"),
    "kiro_cli": (ProviderType.KIRO_CLI, True),
    "minimax_code": (ProviderType.MINIMAX_CODE, "init_timeout >= READY_TIMEOUT_FLOOR_S"),
    "mock_cli": (ProviderType.MOCK_CLI, False),  # 15 s
    "omp": (ProviderType.OMP, True),
    "opencode_cli": (ProviderType.OPENCODE_CLI, False),  # INIT_TIMEOUT_S
    "qwen_cli": (ProviderType.QWEN_CLI, "init_timeout >= READY_TIMEOUT_S"),
    "vibe_cli": (ProviderType.VIBE, True),
}

# The providers whose wait follows the setting but read only the server's provider_init_timeout,
# never a profile's override (``init_allowance.resolve_init_timeout`` lists them): their raise
# sites say ``init_timeout_setting="server"`` (pr-review F4 on c2aa71df). Every other provider
# whose wait follows the setting reads it through ``get_init_timeout(profile)``.
SERVER_ONLY = {"cursor_cli", "kiro_cli", "omp"}


def _source(module: str) -> str:
    return (PROVIDERS / f"{module}.py").read_text(encoding="utf-8")


def _call_nodes(module: str, name: str):
    for node in ast.walk(ast.parse(_source(module))):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == name:
            yield node


def _calls(module: str, name: str):
    """Each call's keywords: a literal's value, else the expression's source text."""
    for node in _call_nodes(module, name):
        out = {}
        for kw in node.keywords:
            try:
                out[kw.arg] = ast.literal_eval(kw.value)
            except ValueError:
                out[kw.arg] = ast.unparse(kw.value)
        yield out


def test_every_provider_with_a_start_wait_is_listed():
    """A new provider that waits for its CLI must declare its timeouts (and be listed here)."""
    declaring = {
        p.stem
        for p in PROVIDERS.glob("*.py")
        if "provider_not_ready_error(" in p.read_text(encoding="utf-8")
    }
    assert declaring == set(EXPECTED)
    assert {t for t, _ in EXPECTED.values()} == set(ProviderType)


@pytest.mark.parametrize("module", sorted(EXPECTED))
def test_each_raise_site_names_its_own_provider(module):
    provider, follows = EXPECTED[module]
    inits = list(_calls(module, "provider_not_ready_error"))
    shells = list(_calls(module, "shell_not_ready_error"))
    assert inits and shells
    for call in inits:
        assert call["provider"] == provider.value
        assert call["follows_init_timeout"] == follows
    assert all(c == {"provider": provider.value} for c in shells)


@pytest.mark.parametrize("module", sorted(m for m, (_, f) in EXPECTED.items() if f is not False))
def test_a_wait_that_follows_the_setting_names_the_value_and_the_setting(module):
    """pr-review F4 on c2aa71df: a client names the setting to raise from these, so each raise
    site says the value its wait read and where from. A provider that reads only the server's
    value says ``server``; one that reads ``get_init_timeout(profile)`` says which it got."""
    reads_profile = "get_init_timeout(" in _source(module)
    assert reads_profile is (module not in SERVER_ONLY)
    for node in _call_nodes(module, "provider_not_ready_error"):
        kws = {kw.arg: kw.value for kw in node.keywords}
        assert {"init_timeout", "init_timeout_setting"} <= set(kws), ast.unparse(node)
        setting = kws["init_timeout_setting"]
        if reads_profile:
            assert not isinstance(setting, ast.Constant), ast.unparse(node)
        else:
            assert isinstance(setting, ast.Constant) and setting.value == "server"


@pytest.mark.parametrize("module", sorted(EXPECTED))
def test_no_start_failure_is_a_bare_timeout_error(module):
    """A bare ``TimeoutError`` would be ``unknown`` to a client, whatever its text (Copilot
    5116296663 and 5116296680: Codex's dialog timeouts and Vibe's MCP wait were). A provider
    raises ``provider_not_ready_error`` or ``shell_not_ready_error`` instead, or ``declare``s
    its own reason."""
    for node in ast.walk(ast.parse(_source(module))):
        if isinstance(node, ast.Call):
            name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            assert name != "TimeoutError", ast.unparse(node)


@pytest.mark.parametrize("module", sorted(EXPECTED))
def test_a_cli_that_exited_during_startup_names_its_provider(module):
    """``ProviderExitedError`` is ``provider_failed``: each raise names its own provider."""
    provider, _ = EXPECTED[module]
    for node in _call_nodes(module, "ProviderExitedError"):
        kws = {kw.arg: ast.literal_eval(kw.value) for kw in node.keywords}
        assert kws == {"provider": provider.value}, ast.unparse(node)


def test_a_cli_that_exited_is_provider_failed():
    exc = ProviderExitedError("gone", provider="codex")
    assert type(exc) is ProviderExitedError and str(exc) == "gone"
    assert start_failure_of(exc).as_headers() == {
        "X-CAO-Start-Reason": "provider_failed",
        "X-CAO-Start-Provider": "codex",
    }


def _settings(timeout: int):
    return {"provider_init_timeout": timeout}


async def _init(provider, module: str, shell_ready: bool = True):
    waits = []

    async def wait_until_status(_tid, _statuses, timeout, **_kw):
        waits.append(timeout)
        return False

    with (
        patch(f"{module}.wait_for_shell", AsyncMock(return_value=shell_ready)),
        patch(f"{module}.wait_until_status", wait_until_status),
        patch(f"{module}.get_backend", return_value=MagicMock()),
    ):
        with pytest.raises(TimeoutError) as raised:
            await provider.initialize()
    return raised.value, waits


@pytest.mark.asyncio
async def test_a_wait_that_follows_the_setting_says_so():
    provider = OmpProvider("t1", "cao-s", "w")
    module = "cli_agent_orchestrator.providers.omp"
    with (
        patch(f"{module}.get_server_settings", return_value=_settings(77)),
        patch.object(OmpProvider, "_build_omp_command", return_value="omp"),
    ):
        exc, waits = await _init(provider, module)
    assert waits == [77.0]
    assert type(exc) is TimeoutError
    assert start_failure_of(exc).as_fields() == {
        "reason": "provider_not_ready",
        "provider": "omp",
        "init_timeout_follows_setting": True,
        "init_timeout_seconds": 77,
        "init_timeout_setting": "server",
    }
    assert str(exc) == "OMP initialization timed out after 77s"  # the text is unchanged


async def _minimax_init(setting: int, profile_timeout=None):
    """MiniMax Code's readiness wait, timed out, at server setting ``setting``."""
    provider = MiniMaxCodeProvider("t1", "cao-s", "w")
    profile = None if profile_timeout is None else MagicMock(provider_init_timeout=profile_timeout)
    waits = []

    async def bootstrap(_self, timeout):
        waits.append(timeout)
        return False

    module = "cli_agent_orchestrator.providers.minimax_code"
    with (
        patch(f"{module}.wait_for_shell", AsyncMock(return_value=True)),
        patch(f"{module}.get_backend", return_value=MagicMock()),
        patch.object(MiniMaxCodeProvider, "_try_load_profile", return_value=profile),
        patch.object(MiniMaxCodeProvider, "_build_command", return_value="mcode"),
        patch.object(MiniMaxCodeProvider, "_wait_for_bootstrap_ready", bootstrap),
        patch.object(MiniMaxCodeProvider, "cleanup"),
        patch(
            "cli_agent_orchestrator.services.settings_service.get_server_settings",
            return_value=_settings(setting),
        ),
    ):
        with pytest.raises(TimeoutError) as raised:
            await provider.initialize()
    return start_failure_of(raised.value), waits


@pytest.mark.asyncio
async def test_a_floor_wait_follows_the_setting_only_from_the_floor_up():
    """pr-review F5 on c2aa71df: MiniMax waits max(120, T). At the default T=60 the wait is the
    120 s floor, which a raise below 120 does not change: not ``follows``, and no number."""
    failure, waits = await _minimax_init(60)
    assert waits == [120.0]
    assert failure.as_fields() == {
        "reason": "provider_not_ready",
        "provider": "mcode",
        "init_timeout_follows_setting": False,
    }
    failure, waits = await _minimax_init(200)
    assert waits == [200.0]
    assert failure.as_headers() == {
        "X-CAO-Start-Reason": "provider_not_ready",
        "X-CAO-Start-Provider": "mcode",
        "X-CAO-Start-Init-Timeout-Follows-Setting": "true",
        "X-CAO-Start-Init-Timeout-Seconds": "200",
        "X-CAO-Start-Init-Timeout-Setting": "server",
    }


@pytest.mark.asyncio
async def test_a_wait_that_read_the_profile_override_says_profile():
    """pr-review F4 on c2aa71df: the override, not the server's value, set this wait."""
    failure, waits = await _minimax_init(60, profile_timeout=300)
    assert waits == [300.0]
    assert (failure.init_timeout_seconds, failure.init_timeout_setting) == (300, "profile")


@pytest.mark.parametrize(
    "cls, module, builder, fixed",
    [
        (HermesProvider, "hermes", "_build_hermes_command", 120.0),
        (MockCliProvider, "mock_cli", None, 15.0),
    ],
    ids=["hermes", "mock_cli"],
)
@pytest.mark.asyncio
async def test_a_fixed_wait_says_the_setting_does_not_change_it(cls, module, builder, fixed):
    provider = cls("t1", "cao-s", "w")
    path = f"cli_agent_orchestrator.providers.{module}"
    patches = [patch(f"{path}.get_server_settings", return_value=_settings(999), create=True)]
    if builder:
        patches.append(patch.object(cls, builder, return_value="cli"))
    for p in patches:
        p.start()
    try:
        exc, waits = await _init(provider, path)
    finally:
        for p in patches:
            p.stop()
    assert waits == [fixed], "the wait did not follow the 999 s setting"
    assert start_failure_of(exc).init_timeout_follows_setting is False


@pytest.mark.asyncio
async def test_a_shell_that_never_came_up_is_shell_not_ready():
    provider = OmpProvider("t1", "cao-s", "w")
    module = "cli_agent_orchestrator.providers.omp"
    with patch(f"{module}.get_server_settings", return_value=_settings(5)):
        exc, waits = await _init(provider, module, shell_ready=False)
    assert waits == []
    assert type(exc) is TimeoutError
    assert start_failure_of(exc).reason is StartReason.SHELL_NOT_READY
    assert start_failure_of(exc).provider == "omp"
