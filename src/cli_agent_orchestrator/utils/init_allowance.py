"""Client-side allowance for a request the server answers only after init.

Issue #710. A handful of client call sites POST a create and then wait for
cao-server to finish ``provider.initialize()`` before it answers. The budget
such a call needs is a function of the value the server waits out --
``server.provider_init_timeout``, or the profile's own override of it
(``BaseProvider.get_init_timeout`` prefers the profile) -- not of
``server.mcp_request_timeout``, which sizes ordinary reads and sends. Pairing
them by hand is how a perfectly successful init came to be reported as a
failure: the client gave up at 30s while the server went on to create the
worker, so the caller retried against a worker that already existed.

Every client-side allowance for server-side init resolves through here, so
raising ``provider_init_timeout`` (or a profile's override) moves all of them
at once instead of leaving each site's literal behind.

Which process's value? This module runs in the CLIENT (``cao launch``, the MCP
server, ``cao-ops``) and reads the client's own ``settings.json`` and
``CAO_PROVIDER_INIT_TIMEOUT``. It matches the server exactly when both see the
same configuration, which is the case for the local single-host install. An
operator who sets ``CAO_PROVIDER_INIT_TIMEOUT`` only in cao-server's
environment, or points a client at another host through ``CAO_API_HOST``, has
to set the same value where the client runs; ``GET /health`` reports the
server's value so the two can be compared. See ``docs/configuration.md``.

The server reports its own allowance too, for a client that is not a Python
process of this package (the CAO Shelf): ``GET /health`` gives
``start_allowance_seconds`` for a create without a profile, and
``GET /agents/profiles/{name}/start-allowance`` gives it for one profile
(:func:`profile_start_allowance`). Both are computed here, in the server.
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from cli_agent_orchestrator.utils.ephemeral_names import routes_to_ephemeral_store

# Provider init is not one wait of ``provider_init_timeout`` (T). A successful
# path legitimately spans several T-bounded phases. The longest that scales
# with T is about 3T: Claude's shell wait + startup-prompt handler outer cap +
# readiness wait (``claude_code.initialize``), and Kimi's shell wait + two
# phases of ``max(120, T)`` once T >= 120 (``kimi_cli.initialize``). Kiro's v1/v2
# path is 2T (``kiro_cli.initialize``; the 4T ``--legacy-ui`` retry that an
# earlier version of this comment cited was removed in #691), but Kiro's v3
# path adds the ``/mcp`` reopen loop and a final prompt wait, each bounded by
# T, plus about 17s of fixed waits (the success close after the last ``/mcp``
# check, the ``/tools`` read and the identity reads) -- so up to about 4T+17s
# (#1167). A ``/tools`` list too long for the pane adds about 2.5s more: it is
# read screen by screen within the T of that final prompt wait, which keeps
# only one render wait (2.5s) as a floor, so the read, the prompt check after
# it and the wait end at most about 7.5s past that T (one screen's render
# wait, the prompt check and the floor), where a list that fits took 5s. So a
# successful v3 init can spend up to about 4T+19.5s in its waits and sleeps.
# Those 19.5s count sleeps only. About 60 backend calls (pane reads, keys and
# status polls, each a tmux or herdr command) also fall outside the T-bounded
# waits: the 5 identity reads, about 31 in the ``/mcp`` loop's last open and its
# closes, about 18 after the last ``/tools`` Down, and a few between phases.
# One such call is several processes, not one: on tmux a read runs four
# (``list-sessions``, ``list-windows``, ``list-panes``, ``capture-pane``) and a
# key five; on herdr every call runs three. A call takes about 0.1s on an idle
# machine (estimated: four processes at 15-25ms each) and, measured through
# ``TmuxBackend`` at a load average of 15, about 0.2s under load (median about
# 0.18s, p90 about 0.25s). Priced at 0.25s per
# call, the calls add about 15s, so a worst-case successful v3 init is about
# 4T+34.5s. The fourth T is therefore no longer pure margin: v3 uses it, and the
# fixed overshoot has to fit in the delivery-confirmation headroom added below,
# not in this linear term. It fits only up to T of about 90s (see there and
# ``test_init_allowance_kiro_v3_covered_up_to_its_boundary``).
_INIT_PHASES = 4

# Worst case of the server's confirm-and-resubmit loop after a send
# (``_DEFERRED_SUBMIT_CONFIRM_TIMEOUT`` x (1 + ``_DEFERRED_SUBMIT_MAX_RESUBMITS``)
# = 32s) with headroom for the pre-dispatch work (memory injection) and polling.
# This headroom also has to absorb Kiro v3's overshoot beyond 4T: about 19.5s
# of waits plus about 15s of backend calls at 0.25s each, 34.5s in all (see
# ``_INIT_PHASES``). While Antigravity's 370s floor sets the budget (T up to
# 92.5s) the client waits 398s after the 32s loop, which covers a worst-case
# v3 init while 4T+34.5 <= 398, that is T up to about 90s; the default T=60s
# leaves about two minutes spare. Once ``_INIT_PHASES * T`` sets the budget,
# 60 - 32 leaves only 28s, so above T of about 90s a worst-case successful v3
# init on a heavily loaded machine can outlast the client's wait (#710). That
# gap is documented, not closed (#1167 follow-up): closing it means raising
# this, which every provider's client waits on, or cutting the processes per
# call during the attestation. Lowering this, adding a fixed wait or more pane
# reads to the Kiro v3 init path, or a slower backend, moves that boundary.
_DELIVERY_CONFIRM_ALLOWANCE = 60

# Connect budget for a synchronous create. Kept small and SEPARATE from the read
# budget: ``timeout=`` as a single scalar covers both, so widening the wait for
# init would also mean a dead server took minutes to report (the objection
# recorded in ``test_launch_create_call_keeps_mcp_request_timeout``). cao-server
# is localhost, so a slow connect means something is wrong, not far away --
# the same reasoning as ``ops_mcp_server.server._HTTP_TIMEOUT``.
_CONNECT_TIMEOUT_S = 5.0


def resolve_init_timeout(
    agent_profile: Optional[str] = None,
    settings: Optional[Dict[str, Any]] = None,
) -> int:
    """Return the ``provider_init_timeout`` (seconds) to size a client wait from.

    The global value comes from this process's server settings (``settings``
    when given, else ``get_server_settings()``). A profile override is resolved
    through ``load_launch_profile`` for installed profiles. Reserved ephemeral
    names use the global value without loading: generated profiles have no init
    override, and their server-owned loader verifies the state registry. MCP
    clients must not open that registry merely to size a wait. The server loads
    and verifies the real profile itself. An installed profile that cannot be
    loaded here also falls back to the global value rather than failing the call.

    The result is ``max(global, override)``, not the override alone.
    ``BaseProvider.get_init_timeout`` prefers the override, but six providers
    (``copilot_cli``, ``cursor_cli``, ``hermes``, ``kiro_cli``, ``omp``,
    ``opencode_cli``) read the global value directly and never see it. A
    client that trusted an override BELOW the global value would therefore
    give up on a successful init those providers were still allowed. Taking
    the larger value covers both kinds of provider; the only cost is that a
    hung create under a lowered override reports at the global budget.

    This is the client's view of the value. It equals the server's only when
    both processes read the same configuration; see the module docstring.
    """

    return _resolve_init_timeout(agent_profile, settings, strict=False)


def _resolve_init_timeout(
    agent_profile: Optional[str], settings: Optional[Dict[str, Any]], *, strict: bool
) -> int:
    """:func:`resolve_init_timeout`. With ``strict``, a profile that exists but cannot be
    loaded raises instead of giving the global value. A profile that is not installed
    gives the global value either way: ``terminal_service.create_terminal`` starts such
    a create with no profile, so no override applies to it."""

    from cli_agent_orchestrator.services.settings_service import get_server_settings

    if settings is None:
        settings = get_server_settings()
    base = int(settings["provider_init_timeout"])

    if not agent_profile or routes_to_ephemeral_store(agent_profile):
        return base

    from cli_agent_orchestrator.utils.agent_profiles import load_launch_profile

    try:
        profile, _source = load_launch_profile(agent_profile)
    except FileNotFoundError:
        return base
    except Exception:  # noqa: BLE001 -- sizing a wait must never fail the call
        if strict:
            raise
        return base
    override = getattr(profile, "provider_init_timeout", None)
    return max(base, int(override)) if override is not None else base


def _antigravity_successful_init_s(timeout: int) -> float:
    """Longest SUCCESSFUL ``antigravity_cli.initialize`` at init timeout ``timeout``.

    A fixed shell wait, then a startup-dialog phase and a readiness phase each
    capped at ``max(floor, T)`` -- and the dialog handler returns rather than
    raising at its cap, so hitting all three caps is still a successful init.
    At the stock T=60 this is 10 + 2*180 = 370s, LONGER than the linear
    ``_INIT_PHASES * T`` (240s); a plain linear allowance would make a
    successful Antigravity init look like a failure. The floors are read from
    the provider module so a change there moves this bound with it.
    """

    from cli_agent_orchestrator.providers import antigravity_cli

    return antigravity_cli.SHELL_WAIT_TIMEOUT_S + 2 * max(
        antigravity_cli.READY_TIMEOUT_FLOOR_S, timeout
    )


def _kimi_successful_init_s(timeout: int) -> float:
    """Longest SUCCESSFUL ``kimi_cli.initialize`` at init timeout ``timeout``.

    A shell wait of up to T, then a startup-dialog phase and a readiness phase
    each capped at ``max(floor, T)``. At the stock T=60 this is 60 + 2*120 =
    300s. The floor is read from the provider module.
    """

    from cli_agent_orchestrator.providers import kimi_cli

    return timeout + 2 * max(kimi_cli.READY_TIMEOUT_FLOOR_S, timeout)


def init_allowance(
    agent_profile: Optional[str] = None,
    settings: Optional[Dict[str, Any]] = None,
) -> int:
    """Seconds a client should allow for server-side init plus delivery confirmation.

    Takes the largest of the linear ``_INIT_PHASES * T`` bound and the two
    fixed-floor provider shapes (Antigravity, Kimi) so a successful init on any
    known shape of provider stays inside the budget, then adds the delivery
    confirmation headroom.
    """

    return _allowance_for(resolve_init_timeout(agent_profile, settings))


def _allowance_for(timeout: int) -> int:
    bound = max(
        _INIT_PHASES * timeout,
        _antigravity_successful_init_s(timeout),
        _kimi_successful_init_s(timeout),
    )
    return int(bound) + _DELIVERY_CONFIRM_ALLOWANCE


def profile_start_allowance(
    agent_profile: str, settings: Optional[Dict[str, Any]] = None
) -> Dict[str, int]:
    """The body of ``GET /agents/profiles/{name}/start-allowance``.

    ``provider_init_timeout`` is T as :func:`resolve_init_timeout` resolves it, and
    ``start_allowance_seconds`` is :func:`init_allowance` at that T: how long a
    client should wait for ``POST /sessions`` of ``agent_profile``. Unlike the
    client-side sizing, a profile that exists but cannot be loaded raises
    (``load_launch_profile``'s error), so a caller never gets the global value for
    a profile whose own override could not be read. A profile that is not installed
    gives the global value, because the create then runs with no profile.
    """

    timeout = _resolve_init_timeout(agent_profile, settings, strict=True)
    return {"provider_init_timeout": timeout, "start_allowance_seconds": _allowance_for(timeout)}


def synchronous_create_timeout(
    agent_profile: Optional[str] = None,
    settings: Optional[Dict[str, Any]] = None,
) -> Tuple[float, float]:
    """``requests`` ``(connect, read)`` timeout for a create the server answers after init.

    The read half is :func:`init_allowance`; the connect half stays at
    ``_CONNECT_TIMEOUT_S`` so an unreachable cao-server still reports promptly.
    Use this -- never ``mcp_request_timeout`` -- for any POST that provokes a
    synchronous ``provider.initialize()`` (``POST /sessions`` without
    ``initial_message``, ``POST /sessions/{name}/terminals`` without
    ``defer_init``).
    """

    return (_CONNECT_TIMEOUT_S, float(init_allowance(agent_profile, settings)))
