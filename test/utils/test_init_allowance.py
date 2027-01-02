"""Issue #710: client-side allowances for server-side provider init.

The defect these guard: a client deadline sized from
``server.mcp_request_timeout`` (an ordinary-request budget) while the server is
waiting out ``provider.initialize()`` (a ``provider_init_timeout`` budget).
Every allowance has to move when ``provider_init_timeout`` moves, which is only
true if it is DERIVED from it rather than written down a second time.
"""

import inspect
import math
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from cli_agent_orchestrator.utils.init_allowance import (
    _CONNECT_TIMEOUT_S,
    init_allowance,
    resolve_init_timeout,
    synchronous_create_timeout,
)

_SETTINGS = {"provider_init_timeout": 60, "mcp_request_timeout": 30}


def test_resolve_init_timeout_uses_server_setting_without_a_profile():
    assert resolve_init_timeout(None, _SETTINGS) == 60


def test_resolve_init_timeout_prefers_the_profile_override():
    """Mirrors ``BaseProvider.get_init_timeout``: the profile wins.

    A containerized profile declaring a several-hundred-second init is the case
    the issue called out as "strictly worse for the slower providers" -- the
    client budget has to follow the profile, not the server default.
    """
    from cli_agent_orchestrator.utils.agent_profiles import ProfileSource

    profile = SimpleNamespace(provider_init_timeout=300)
    with patch(
        "cli_agent_orchestrator.utils.agent_profiles.load_launch_profile",
        return_value=(profile, ProfileSource.INSTALLED),
    ):
        assert resolve_init_timeout("slow-agent", _SETTINGS) == 300


def test_resolve_init_timeout_does_not_let_a_lower_override_shorten_the_wait():
    """Review on PR #1002, P3-1 (setup 2). ``BaseProvider.get_init_timeout``
    prefers the override, but six providers (``copilot_cli``, ``cursor_cli``,
    ``hermes``, ``kiro_cli``, ``omp``, ``opencode_cli``) read the global value
    directly and never see it. A client that trusted an override of 30 against
    a global 300 would give up at 430s on a Kiro init the server still allowed
    600s for. The larger of the two covers both kinds of provider."""
    from cli_agent_orchestrator.utils.agent_profiles import ProfileSource

    profile = SimpleNamespace(provider_init_timeout=30)
    with patch(
        "cli_agent_orchestrator.utils.agent_profiles.load_launch_profile",
        return_value=(profile, ProfileSource.INSTALLED),
    ):
        assert resolve_init_timeout("fast-agent", dict(_SETTINGS, provider_init_timeout=300)) == 300


def test_resolve_init_timeout_falls_back_when_the_profile_cannot_be_loaded():
    """Sizing a wait must never be the thing that fails the call.

    The server resolves the real profile itself; a load failure here only means
    this process cannot see it.
    """
    with patch(
        "cli_agent_orchestrator.utils.agent_profiles.load_launch_profile",
        side_effect=FileNotFoundError("no such profile"),
    ):
        assert resolve_init_timeout("missing", _SETTINGS) == 60


def test_resolve_init_timeout_skips_reserved_ephemeral_profile_override():
    """Generated profiles have no override; MCP sizing must not load their registry."""
    with patch(
        "cli_agent_orchestrator.utils.agent_profiles.load_launch_profile",
        side_effect=AssertionError("MCP sizing must not load an ephemeral profile"),
    ) as load:
        assert resolve_init_timeout("Agent-fixup-1a2b", _SETTINGS) == 60
        load.assert_not_called()


def test_resolve_init_timeout_falls_back_when_ephemeral_profile_unavailable():
    from cli_agent_orchestrator.utils.agent_profiles import EphemeralProfileUnavailable

    with patch(
        "cli_agent_orchestrator.utils.agent_profiles.load_launch_profile",
        side_effect=EphemeralProfileUnavailable("gone"),
    ):
        assert resolve_init_timeout("Agent-fixup-1a2b", _SETTINGS) == 60


def test_init_allowance_covers_more_than_one_init_phase():
    """A successful init legitimately spans several ``provider_init_timeout``
    waits (Claude's shell wait + startup-prompt handler + readiness wait is 3T;
    Kiro's is 2T), so an allowance of exactly T is short for a path that still
    succeeds. At the stock T=60, the Antigravity-shaped fixed floor
    (10 + 2*180 = 370) exceeds the linear 4T (240), so it is the one that sets
    the budget."""
    from cli_agent_orchestrator.providers import antigravity_cli

    assert init_allowance(None, _SETTINGS) > 60
    assert (
        init_allowance(None, _SETTINGS)
        == antigravity_cli.SHELL_WAIT_TIMEOUT_S + 2 * antigravity_cli.READY_TIMEOUT_FLOOR_S + 60
    )


def test_init_allowance_linear_bound_is_three_phases_plus_margin():
    """Review on PR #1002, P3-3: the stated basis of the linear bound. The
    longest T-scaling successful path is about 3T (Claude; Kimi once T >= 120),
    and Kiro's is 2T -- the 4T ``--legacy-ui`` retry an earlier comment cited
    was removed in #691. The bound must still cover 3T with margin, and once T
    is past every fixed floor it must be exactly linear in T."""
    from cli_agent_orchestrator.utils.init_allowance import _INIT_PHASES

    assert _INIT_PHASES >= 3 + 1
    big = dict(_SETTINGS, provider_init_timeout=1000)
    assert init_allowance(None, big) == _INIT_PHASES * 1000 + 60


def test_init_allowance_scales_with_provider_init_timeout():
    """The property that makes this a derivation and not a literal.

    Once T is large enough that the linear ``_INIT_PHASES * T`` bound exceeds
    Antigravity's fixed-floor shape, the allowance scales linearly with T."""
    settings_300 = dict(_SETTINGS, provider_init_timeout=300)
    settings_600 = dict(_SETTINGS, provider_init_timeout=600)
    assert init_allowance(None, settings_600) == 2 * init_allowance(None, settings_300) - 60


@pytest.mark.parametrize("t", [1, 60, 120, 179, 180, 181, 300, 600])
def test_init_allowance_covers_antigravity_cli_successful_init(t):
    """``antigravity_cli.initialize`` is a fixed shell wait, then a startup-dialog
    phase capped at ``max(floor, T)``, then a readiness phase capped at
    ``max(floor, T)`` -- and the handler returns rather than raising at its outer
    cap, so hitting all three caps is still a SUCCESSFUL init. The allowance
    must cover that path at every T or a successful init is reported as a
    client-side failure. The floors are the provider's own constants (review on
    PR #1002, P3-3), so raising one there fails this test until the allowance
    follows."""
    from cli_agent_orchestrator.providers import antigravity_cli

    settings = dict(_SETTINGS, provider_init_timeout=t)
    antigravity_init_cost = antigravity_cli.SHELL_WAIT_TIMEOUT_S + 2 * max(
        antigravity_cli.READY_TIMEOUT_FLOOR_S, t
    )
    assert init_allowance(None, settings) >= antigravity_init_cost


@pytest.mark.parametrize("t", [1, 60, 119, 120, 121, 300, 600])
def test_init_allowance_covers_kimi_cli_successful_init(t):
    """``kimi_cli.initialize`` is a shell wait up to T, then a startup-dialog
    phase and a readiness phase each capped at ``max(floor, T)``. The allowance
    must cover that path at every T; the floor is the provider's own constant."""
    from cli_agent_orchestrator.providers import kimi_cli

    settings = dict(_SETTINGS, provider_init_timeout=t)
    kimi_init_cost = t + 2 * max(kimi_cli.READY_TIMEOUT_FLOOR_S, t)
    assert init_allowance(None, settings) >= kimi_init_cost


#: What one backend call on the Kiro v3 init path (a pane read, a key or a status
#: poll) is priced at. One call is several processes: 4 tmux processes for a read
#: (``list-sessions``, ``list-windows``, ``list-panes``, ``capture-pane``), 5 for a
#: key, 3 herdr processes for any call. About 0.1s idle (estimated: 4 processes at
#: 15-25ms each); measured through ``TmuxBackend`` under load (load average 15),
#: about 0.2s (median 0.18s, p90 0.25s).
_BACKEND_CALL_S = 0.25

#: The largest ``provider_init_timeout`` (whole seconds) at which the client's wait
#: still covers a worst-case successful Kiro v3 init at ``_BACKEND_CALL_S`` per
#: call: while Antigravity's 370s floor sets the budget, 4T + 34.5 <= 398 holds
#: up to T = 90.875s. Above it the gap is documented (``docs/kiro-cli.md``, Kiro
#: v3's known limitations) and left to a follow-up. Any change to the allowance,
#: the Kiro v3 waits or their call count moves this, and the boundary test fails.
_KIRO_V3_COVERED_T_MAX_S = 90


def _kiro_v3_worst_successful_init_s(t: int) -> float:
    """A worst-case successful Kiro v3 ``initialize`` at ``provider_init_timeout`` t.

    The shell, startup, ``/mcp`` and final prompt waits (T each), plus the fixed
    waits beyond them: the identity reads, the ``/mcp`` loop's last open and its
    close after T, and the ``/tools`` read, which shares the final prompt wait's
    T but can end one screen, the prompt check and that wait's floor past it
    (``_INIT_PHASES``'s comment). Plus the backend calls outside those waits, at
    ``_BACKEND_CALL_S`` each. The waits and read counts are the provider's own
    constants, so a longer one there moves this.
    """
    from cli_agent_orchestrator.providers import kiro_cli
    from cli_agent_orchestrator.utils.terminal import wait_until_status

    render = kiro_cli.V3_ATTEST_RENDER_WAIT_S
    identity = (kiro_cli.IDENTITY_HEADER_READS - 1) * kiro_cli.IDENTITY_HEADER_READ_INTERVAL_S
    mcp_past_t = 4 * render  # the last open's close, palette and panel, then its close
    tools_past_t = 3 * render  # the last screen, the prompt check, the final wait's floor
    fixed = identity + mcp_past_t + tools_past_t
    assert fixed == 19.5

    reads = kiro_cli.V3_ATTEST_READS
    poll = inspect.signature(wait_until_status).parameters["polling_interval"].default
    calls = (
        kiro_cli.IDENTITY_HEADER_READS
        # /mcp after its last deadline check: the previous close (Escape and its
        # prompt reads), the next open (its keys, palette reads, Enter, panel
        # reads), then that open's close.
        + (1 + reads)
        + (len("/mcp") + reads + 1 + reads)
        + (1 + reads)
        # /tools after its last Down check: the Down, its screen's reads, the
        # close's read and Escape, the prompt reads, the final wait's polls.
        + 1
        + reads
        + 2
        + reads
        + math.ceil(render / poll)
        # Between phases: the shell and startup waits' last polls, the shell
        # command name, the launch command, the cwd re-check, the header read.
        + 2
        + 4
    )
    assert calls == 60
    return 4 * t + fixed + calls * _BACKEND_CALL_S


def _client_init_wait_s(t: int) -> float:
    """What the client waits for init at T, after the server's confirm-and-resubmit loop."""
    from cli_agent_orchestrator.services import terminal_service

    confirm = terminal_service._DEFERRED_SUBMIT_CONFIRM_TIMEOUT * (
        1 + terminal_service._DEFERRED_SUBMIT_MAX_RESUBMITS
    )
    return init_allowance(None, dict(_SETTINGS, provider_init_timeout=t)) - confirm


@pytest.mark.parametrize("t", [1, 5, 30, 60, 76, 77, 89, _KIRO_V3_COVERED_T_MAX_S])
def test_init_allowance_covers_kiro_v3_successful_init(t):
    """Up to ``_KIRO_V3_COVERED_T_MAX_S``, the client is still waiting when a
    worst-case successful Kiro v3 init ends, on a loaded machine."""
    assert _client_init_wait_s(t) >= _kiro_v3_worst_successful_init_s(t)


def test_init_allowance_kiro_v3_covered_up_to_its_boundary():
    """The documented gap, pinned: covered at the boundary, not one second above
    it. The default T=60s has about two minutes spare."""
    t = _KIRO_V3_COVERED_T_MAX_S
    assert _client_init_wait_s(t) >= _kiro_v3_worst_successful_init_s(t)
    assert _client_init_wait_s(t + 1) < _kiro_v3_worst_successful_init_s(t + 1)
    spare_at_default = _client_init_wait_s(60) - _kiro_v3_worst_successful_init_s(60)
    assert 110 <= spare_at_default <= 130


@pytest.mark.parametrize("t", [_KIRO_V3_COVERED_T_MAX_S + 1, 92, 93, 120, 300, 600])
def test_init_allowance_kiro_v3_gap_above_the_boundary_is_real(t):
    """Above the boundary, a worst-case successful Kiro v3 init on a loaded
    machine outlasts the client's wait: the documented gap, not a claim of
    coverage. Closing it (a larger allowance, or fewer processes per call) is a
    follow-up; when that lands, these fail and the boundary moves."""
    assert _client_init_wait_s(t) < _kiro_v3_worst_successful_init_s(t)


def test_init_allowance_floors_are_the_provider_modules_constants():
    """Review on PR #1002, P3-3: the allowance must not carry its own copy of a
    provider floor. The provider constants are the ones ``initialize`` spends,
    so a change there must change the allowance here without a second edit."""
    from cli_agent_orchestrator.providers import antigravity_cli, kimi_cli

    with (
        patch.object(antigravity_cli, "READY_TIMEOUT_FLOOR_S", 1000.0),
        patch.object(antigravity_cli, "SHELL_WAIT_TIMEOUT_S", 7.0),
    ):
        assert init_allowance(None, _SETTINGS) == int(7.0 + 2 * 1000.0) + 60

    with patch.object(kimi_cli, "READY_TIMEOUT_FLOOR_S", 2000.0):
        assert init_allowance(None, _SETTINGS) == int(60 + 2 * 2000.0) + 60


def test_synchronous_create_timeout_widens_only_the_read_half():
    """``timeout=`` as a scalar covers connect AND read, so a widened scalar
    makes an unreachable cao-server take minutes to report -- the objection
    recorded in ``test_launch_create_call_keeps_mcp_request_timeout``. A
    ``(connect, read)`` tuple widens only the wait that needs it."""
    connect, read = synchronous_create_timeout(None, _SETTINGS)
    assert connect == _CONNECT_TIMEOUT_S
    assert read == float(init_allowance(None, _SETTINGS))


def test_synchronous_create_timeout_reads_settings_when_none_passed():
    with patch(
        "cli_agent_orchestrator.services.settings_service.get_server_settings",
        return_value=_SETTINGS,
    ):
        assert synchronous_create_timeout() == (_CONNECT_TIMEOUT_S, 430.0)


@pytest.mark.parametrize("set_cao_home", [True, False])
def test_mcp_ephemeral_init_allowance_never_connects_registry(tmp_path, set_cao_home):
    """Exercise the three MCP caller aliases in a fresh process with a live profile."""
    import json
    import os
    import subprocess
    import sys

    home = tmp_path / "home"
    home.mkdir()
    cao = tmp_path / "cao" if set_cao_home else home / ".aws" / "cli-agent-orchestrator"
    live = cao / "ephemeral" / "live"
    live.mkdir(parents=True)
    (live / "ACDC-reviewer-1a2b.md").write_text(
        "---\nname: ACDC-reviewer-1a2b\ndescription: test\nprovider: claude_code\n"
        "provider_init_timeout: 999\n---\nBody.\n"
    )
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("CAO_", "HERDR_", "TMUX"))
    }
    env.update(HOME=str(home), TMUX_TMPDIR=str(tmp_path / "tmux"), CAO_API_PORT="9")
    if set_cao_home:
        env["CAO_HOME_DIR"] = str(cao)
    script = """
import json
from sqlalchemy.engine import Engine
seen = []
original = Engine.connect
def spy(self, *args, **kwargs):
    seen.append(str(self.url))
    return original(self, *args, **kwargs)
Engine.connect = spy
from cli_agent_orchestrator.mcp_server import server, app_tools
from cli_agent_orchestrator.ops_mcp_server import server as ops
from cli_agent_orchestrator.utils import orchestration
from cli_agent_orchestrator.constants import DATABASE_FILE
settings = {'provider_init_timeout': 60, 'mcp_request_timeout': 30}
results = [caller.synchronous_create_timeout('ACDC-reviewer-1a2b', settings)
           for caller in (orchestration, app_tools, ops)]
print(json.dumps({'engine_connects': seen, 'db_file_created': DATABASE_FILE.exists(),
                  'timeouts': results}))
"""
    child = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True)
    assert child.returncode == 0, child.stdout + child.stderr
    result = json.loads(child.stdout)
    assert result["engine_connects"] == [], result
    assert result["db_file_created"] is False, result
    assert result["timeouts"] == [[5.0, 430.0]] * 3, result


# ``GET /agents/profiles/{name}/start-allowance`` and ``/health``'s
# ``start_allowance_seconds`` (PR #2048): the server reports the allowance its own
# clients wait, so a client outside this package never copies the formula.


def test_profile_start_allowance_is_init_allowance_at_the_profiles_timeout():
    from cli_agent_orchestrator.utils.agent_profiles import ProfileSource
    from cli_agent_orchestrator.utils.init_allowance import profile_start_allowance

    profile = SimpleNamespace(provider_init_timeout=300)
    with patch(
        "cli_agent_orchestrator.utils.agent_profiles.load_launch_profile",
        return_value=(profile, ProfileSource.INSTALLED),
    ):
        assert profile_start_allowance("slow-agent", _SETTINGS) == {
            "provider_init_timeout": 300,
            "start_allowance_seconds": init_allowance("slow-agent", _SETTINGS),
        }
        assert init_allowance("slow-agent", _SETTINGS) == 4 * 300 + 60


def test_profile_start_allowance_of_a_profile_that_is_not_installed_is_the_servers():
    """The create then runs with no profile (``terminal_service.create_terminal``),
    so no override applies."""
    from cli_agent_orchestrator.utils.init_allowance import profile_start_allowance

    with patch(
        "cli_agent_orchestrator.utils.agent_profiles.load_launch_profile",
        side_effect=FileNotFoundError("no such profile"),
    ):
        assert profile_start_allowance("missing", _SETTINGS) == {
            "provider_init_timeout": 60,
            "start_allowance_seconds": init_allowance(None, _SETTINGS),
        }


def test_profile_start_allowance_never_reports_the_server_bound_for_an_unreadable_profile():
    """A profile that exists but cannot be loaded might set a longer override, so
    its allowance is an error, not the server-only bound (review on PR #2048)."""
    from cli_agent_orchestrator.utils.init_allowance import profile_start_allowance

    with patch(
        "cli_agent_orchestrator.utils.agent_profiles.load_launch_profile",
        side_effect=ValueError("bad frontmatter"),
    ):
        with pytest.raises(ValueError):
            profile_start_allowance("broken", _SETTINGS)
        # the client-side sizing keeps its rule: it never fails the call
        assert resolve_init_timeout("broken", _SETTINGS) == 60
