"""#1083 (provisional): provider declarations for applying a reasoning effort.

Only providers that map an effort from the launch profile declare ``honors_effort``; every
other provider keeps the conservative ``False`` default. Each declaration is checked against
the provider's own command builder.
"""

import inspect
import shlex
from unittest.mock import Mock, patch

import pytest

from cli_agent_orchestrator.models.agent_profile import AgentProfile
from cli_agent_orchestrator.models.kiro_engine import KiroEngine
from cli_agent_orchestrator.models.provider import ProviderType
from cli_agent_orchestrator.providers.base import BaseProvider
from cli_agent_orchestrator.providers.claude_code import ClaudeCodeProvider
from cli_agent_orchestrator.providers.codex import CodexProvider
from cli_agent_orchestrator.providers.kiro_capabilities import build_kiro_command
from cli_agent_orchestrator.providers.kiro_cli import KiroCliProvider
from cli_agent_orchestrator.providers.kiro_launch_home import KiroLaunch
from cli_agent_orchestrator.providers.manager import ProviderManager

DECLARED = {
    ProviderType.CLAUDE_CODE.value,
    ProviderType.CODEX.value,
    ProviderType.KIRO_CLI.value,
    ProviderType.VIBE.value,
}
# Kiro declares it for an ephemeral helper only, so an installed "worker" is never one.
HONORED_FOR_AN_INSTALLED_PROFILE = DECLARED - {ProviderType.KIRO_CLI.value}
# A reserved ephemeral name, as create gives a helper.
HELPER = "Ramones-log_triage-3f9a"


def _profile(**fields) -> AgentProfile:
    return AgentProfile(name="worker", description="Test worker", **fields)


def test_only_providers_that_map_an_effort_declare_it():
    declared = {
        provider.value
        for provider in ProviderType
        if "honors_effort" in ProviderManager.provider_class(provider.value).__dict__
    }
    assert declared == DECLARED


@pytest.mark.parametrize("provider", list(ProviderType), ids=lambda provider: provider.value)
def test_an_undeclared_provider_does_not_honor_effort(provider):
    honored = ProviderManager.provider_class(provider.value).honors_effort("worker", _profile())
    assert honored is (provider.value in HONORED_FOR_AN_INSTALLED_PROFILE)


def test_the_base_default_is_false():
    assert BaseProvider.honors_effort("worker", _profile()) is False
    assert BaseProvider.honors_effort(None, None) is False


def _claude_args(profile: AgentProfile, effort=None) -> list[str]:
    with patch(
        "cli_agent_orchestrator.providers.claude_code.agent_profiles.load_agent_profile",
        return_value=profile,
    ):
        command = ClaudeCodeProvider(
            "tid", "sess", "win", "worker", effort=effort
        )._build_claude_command()
    return shlex.split(command.split("; ")[-1])


def _codex_args(profile: AgentProfile, effort=None) -> list[str]:
    with patch(
        "cli_agent_orchestrator.providers.codex.agent_profiles.load_agent_profile",
        return_value=profile,
    ):
        command = CodexProvider(
            "tid", "sess", "win", "worker", effort=effort
        )._build_codex_command()
    return shlex.split(command.split("; ")[-1])


@pytest.mark.parametrize("native_agent", [None, "native-worker"])
def test_claude_code_honors_effort_exactly_when_its_command_carries_it(native_agent):
    profile = _profile(native_agent=native_agent, claudeConfig={"effort": "high"})
    args = _claude_args(profile)
    carried = "--effort" in args and args[args.index("--effort") + 1] == "high"
    assert ClaudeCodeProvider.honors_effort("worker", profile) is carried
    # The --agent branch drops claudeConfig: only the full profile carries the effort.
    assert carried is (native_agent is None)


def test_codex_honors_effort_and_its_command_carries_it():
    profile = _profile(codexConfig={"model_reasoning_effort": "high"})
    args = _codex_args(profile)
    item = 'model_reasoning_effort="high"'
    assert args.count(item) == 1 and args[args.index(item) - 1] == "-c"
    assert CodexProvider.honors_effort("worker", profile) is True


def test_vibe_honors_effort_and_its_command_carries_it(tmp_path, monkeypatch):
    """Vibe declares effort, and its launch command passes it to ``--thinking``."""
    from cli_agent_orchestrator.providers import vibe_cli

    monkeypatch.setattr(vibe_cli, "CAO_HOME_DIR", tmp_path)
    monkeypatch.setattr(vibe_cli.shutil, "which", lambda _name: "/usr/bin/vibe")
    provider = vibe_cli.VibeCliProvider("tid", "sess", "win", None, effort="high")
    args = shlex.split(provider._build_command())
    assert args[args.index("--thinking") + 1] == "high"
    assert vibe_cli.VibeCliProvider.honors_effort("worker", _profile()) is True


def test_kiro_honors_effort_for_a_helper_whose_v3_command_carries_it():
    """A Kiro helper runs on v3 only, and its launch object carries a decided effort to
    --effort ahead of the stored kiroConfig.effort, so effort.route is asked for it. The
    decision engine reads no profile for an ephemeral target, hence ``None``."""
    from cli_agent_orchestrator.utils.ephemeral_capabilities import capability_for

    assert capability_for("kiro_cli").effort_config == ("kiroConfig", "effort")
    assert KiroCliProvider.honors_effort(HELPER, None) is True
    args = _kiro_helper_args(_profile(kiroConfig={"effort": "medium"}), effort="high")
    assert args[args.index("--agent-engine") + 1] == "v3"
    assert args.count("--effort") == 1 and args[args.index("--effort") + 1] == "high"


@pytest.mark.parametrize("engine", [None, KiroEngine.V2, KiroEngine.V3])
def test_an_installed_kiro_agent_is_unchanged_and_never_asked(engine):
    """An installed agent can't apply a decided effort: v2 passes none, and v3 reads
    kiroConfig.effort from its own profile, since the provider takes no effort of its own."""
    profile = _profile(engine=engine, kiroConfig={"effort": "high"})
    assert KiroCliProvider.honors_effort("worker", profile) is False
    assert KiroCliProvider.honors_effort("worker", None) is False
    assert KiroCliProvider.honors_effort(None, None) is False
    # The provider has no effort argument, so nothing could carry a decided one to an
    # installed agent; test_kiro_cli_v3_launch pins v3's --effort and v2's none.
    assert "effort" not in inspect.signature(KiroCliProvider).parameters


def test_a_launch_without_a_profile_file_is_judged_like_honors_model():
    # As with honors_model, no profile means no native agent to drop claudeConfig.
    assert ClaudeCodeProvider.honors_effort(None, None) is True
    assert ClaudeCodeProvider.honors_model(None, None, None) is True


def _kiro_helper_args(profile: AgentProfile, effort=None) -> list[str]:
    """A Kiro helper's v3 argv: its effort is the launch object's, never the profile's."""
    launch = KiroLaunch(
        home=Mock(),
        kiro_cli=Mock(),
        grant=("@cao-mcp-server",),
        working_directory="/w",
        effort=effort,
    )
    with patch(
        "cli_agent_orchestrator.providers.kiro_cli.load_agent_profile", return_value=profile
    ):
        provider = KiroCliProvider(
            "tid", "sess", "win", "worker", engine=KiroEngine.V3, launch=launch
        )
        return build_kiro_command(
            KiroEngine.V3, "worker", yolo=True, effort=provider._get_profile_effort()
        )


# A structural guard (#201a §2.2, §5.2): a capability row can't declare effort_config
# without a per-launch path, since every ephemeral-capable provider is checked here.

_ARGS_BY_PROVIDER = {
    ProviderType.CLAUDE_CODE.value: _claude_args,
    ProviderType.CODEX.value: _codex_args,
    ProviderType.KIRO_CLI.value: _kiro_helper_args,
}


def test_every_ephemeral_provider_with_an_effort_config_launches_a_decided_effort():
    from cli_agent_orchestrator.utils.ephemeral_capabilities import (
        capability_for,
        ephemeral_providers,
    )

    checked = []
    for provider in ephemeral_providers():
        capability = capability_for(provider)
        if capability.effort_config is None:
            continue
        section, key = capability.effort_config
        profile = _profile(**{section: {key: "medium"}})
        args = _ARGS_BY_PROVIDER[provider](profile, effort="high")
        if key == "effort":
            assert "--effort" in args and args[args.index("--effort") + 1] == "high"
        else:
            assert f'{key}="high"' in args and f'{key}="medium"' not in args
        checked.append(provider)
    # Every provider this table declares effort_config for was actually exercised above.
    assert checked == [p for p in ephemeral_providers() if capability_for(p).effort_config]
