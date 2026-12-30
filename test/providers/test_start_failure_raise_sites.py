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
from cli_agent_orchestrator.providers.hermes import HermesProvider
from cli_agent_orchestrator.providers.mock_cli import MockCliProvider
from cli_agent_orchestrator.providers.omp import OmpProvider
from cli_agent_orchestrator.utils.start_failure import (
    StartReason,
    start_failure_of,
)

PROVIDERS = Path(__file__).resolve().parents[2] / "src" / "cli_agent_orchestrator" / "providers"

# module -> (provider type, whether its readiness wait follows provider_init_timeout)
EXPECTED = {
    "antigravity_cli": (ProviderType.ANTIGRAVITY_CLI, True),  # max(floor, T)
    "claude_code": (ProviderType.CLAUDE_CODE, True),
    "codex": (ProviderType.CODEX, True),
    "copilot_cli": (ProviderType.COPILOT_CLI, False),  # a 60 s loop
    "cursor_cli": (ProviderType.CURSOR_CLI, True),
    "grok_cli": (ProviderType.GROK_CLI, True),
    "hermes": (ProviderType.HERMES, False),  # 120 s
    "kimi_cli": (ProviderType.KIMI_CLI, True),  # max(floor, T)
    "kiro_cli": (ProviderType.KIRO_CLI, True),
    "minimax_code": (ProviderType.MINIMAX_CODE, True),  # max(120, T)
    "mock_cli": (ProviderType.MOCK_CLI, False),  # 15 s
    "omp": (ProviderType.OMP, True),
    "opencode_cli": (ProviderType.OPENCODE_CLI, False),  # INIT_TIMEOUT_S
    "qwen_cli": (ProviderType.QWEN_CLI, True),  # max(floor, T)
    "vibe_cli": (ProviderType.VIBE, True),
}


def _calls(module: str, name: str):
    tree = ast.parse((PROVIDERS / f"{module}.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == name:
            yield {kw.arg: ast.literal_eval(kw.value) for kw in node.keywords}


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
    assert all(c == {"provider": provider.value, "follows_init_timeout": follows} for c in inits)
    assert all(c == {"provider": provider.value} for c in shells)


@pytest.mark.parametrize("module", sorted(EXPECTED))
def test_no_start_timeout_is_a_bare_timeout_error(module):
    """A bare ``TimeoutError`` with a start-timeout text would be ``unknown`` to a client."""
    tree = ast.parse((PROVIDERS / f"{module}.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "TimeoutError":
            text = ast.unparse(node)
            assert "initialization timed out" not in text, text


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
    }
    assert str(exc) == "OMP initialization timed out after 77s"  # the text is unchanged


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
