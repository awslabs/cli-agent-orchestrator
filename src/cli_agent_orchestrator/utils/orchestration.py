"""Shared implementation for CAO's in-session orchestration primitives.

This module is the SINGLE seam behind both entry points that let one agent
orchestrate another: the ``assign``/``handoff``/``send_message``/
``delete_terminal`` tools registered on ``cao-mcp-server``
(``mcp_server/server.py``) and the ``cao agent ...`` CLI commands
(``cli/commands/agent.py``, issue #616). Both are thin wrappers that call the
functions here and render the result for their own transport (an MCP tool
return value vs. stdout/exit-code) -- neither entry point re-implements this
logic, so behavior can never drift between "orchestrate via MCP" and
"orchestrate via the CLI escape hatch" (e.g. when a terminal's MCP child
process has died but its shell is still alive).

HTTP-only: like ``mcp_server/``, every function here reaches Backplane state
exclusively through cao-server's FastAPI surface over ``API_BASE_URL`` -- or,
for a cross-node placement, over the target node's own base URL resolved by
``_resolve_target_base_url`` (``requests``) -- never through ``clients.tmux`` /
``clients.database``.
This module lives under ``utils/`` (not ``mcp_server/``) specifically so the
CLI can import it without pulling in ``mcp_server/server.py``'s module-level
FastMCP server construction and tool registration (a side-effecting, heavier
import a short-lived CLI process has no reason to pay for).
"""

import asyncio
import logging
import os
import re
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Dict, NamedTuple, Optional, Tuple, Union, cast
from urllib.parse import quote

import requests

from cli_agent_orchestrator.constants import (
    ADVERTISED_URL_ENV,
    API_BASE_URL,
    CALLBACK_TERMINAL_ID_ENV,
    CALLBACK_URL_ENV,
    DECISION_RESPONSE_HEADER,
    DEFAULT_PROVIDER,
    DISCOVERY_TOOL_MARKER,
    INBOX_DELIVERY_OUTCOME_WAIT,
)
from cli_agent_orchestrator.mcp_server.models import HandoffResult
from cli_agent_orchestrator.models.inbox import OrchestrationType
from cli_agent_orchestrator.models.provider import ProviderType
from cli_agent_orchestrator.security.auth import get_local_bearer
from cli_agent_orchestrator.services.elastic_worker_gateway import (
    elastic_worker_gateway_headers,
)
from cli_agent_orchestrator.services.settings_service import get_server_settings
from cli_agent_orchestrator.utils.agent_profiles import resolve_provider
from cli_agent_orchestrator.utils.delegation import (
    REMOTE_FEATURE,
    DelegationCeilingError,
    ceiling_from_row,
    describe_rejection,
    tools_exceeding,
)
from cli_agent_orchestrator.utils.description import normalize_description
from cli_agent_orchestrator.utils.display_name import normalize_display_name
from cli_agent_orchestrator.utils.init_allowance import synchronous_create_timeout
from cli_agent_orchestrator.utils.terminal import (
    generate_session_name,
    generate_session_name_for_key,
)

logger = logging.getLogger(__name__)


def _mcp_timeout() -> float:
    """Get MCP request timeout from server settings."""
    return float(get_server_settings()["mcp_request_timeout"])


def _inbox_post_timeout() -> float:
    """HTTP timeout for an inbox POST that sends ``wait_for_outcome``.

    Such a POST can hold for INBOX_DELIVERY_OUTCOME_WAIT before it answers
    (reply-delivery-failure D5), so the client must wait longer than that, or
    a message that may still arrive would read to the sender as an error.
    """
    return max(_mcp_timeout(), INBOX_DELIVERY_OUTCOME_WAIT + 10)


def _auth_headers() -> Dict[str, str]:
    """Return the ``Authorization`` header for the internal client->API hop, if any.

    Same behaviour as ``mcp_server.utils._auth_headers`` / ``mcp_server.app_tools._auth_headers``;
    the copies are per module, and what they share is the decision that matters,
    ``_is_local_api`` (see ``_auth_headers_for``). ``test/test_bearer_scope_boundary.py``
    holds every ``requests`` call in ``src/`` to the rule that an unscoped helper may
    only be paired with a URL built on ``API_BASE_URL``. This helper
    attaches the operator-provisioned ``CAO_AUTH_LOCAL_TOKEN`` when the auth layer is
    enabled, and returns an empty mapping default-off so the no-auth posture stays
    byte-for-byte unchanged. Every ``requests`` call in this module passes
    ``headers=_auth_headers() or None`` -- without this, an auth-enabled deployment's
    cao-server rejects every one of these calls with a 401 and the CLI/MCP orchestration
    surface (assign, handoff, send_message, status, result, cancel, delete_terminal)
    cannot be used at all. Calls whose base URL may be another node go through
    ``_auth_headers_for(base_url)`` so the token never leaves this node.
    """
    token = get_local_bearer()
    return {"Authorization": f"Bearer {token}"} if token else {}


def _is_local_api(base_url: str) -> bool:
    """True when ``base_url`` is this node's own cao-server (``API_BASE_URL``).

    An exact string compare after trailing-slash normalisation, deliberately: it
    is not this module's job to decide that ``localhost`` or ``::1`` names the
    same listener as ``CAO_API_HOST``. The normal local path passes the
    ``API_BASE_URL`` constant itself, and a differently spelled self-reference
    fails closed (no bearer, 401) rather than leaking the token on a guess.
    ``mcp_server.utils._auth_headers_for`` shares this predicate.
    """
    return base_url.rstrip("/") == API_BASE_URL.rstrip("/")


def _auth_headers_for(base_url: str) -> Dict[str, str]:
    """``_auth_headers()`` for the local API only; empty for any other host.

    ``CAO_AUTH_LOCAL_TOKEN`` authenticates the client->API hop on THIS node.
    Requests whose base URL came from a ``target_host`` argument or a
    ``CAO_CALLBACK_URL`` env var go to some other host, and sending the token
    there is a disclosure: whoever answers at that URL receives the operator's
    bearer. Every caller here that may address another node uses this instead
    of ``_auth_headers()``; ``get_handoff_result`` in ``mcp_server.server`` uses
    the ``mcp_server.utils`` twin. These hops carry no credential for a remote node's own
    auth layer; a deployment that provisioned the same token to every node was
    authenticating cross-node calls by accident, and those calls now arrive
    without a bearer.
    """
    return _auth_headers() if _is_local_api(base_url) else {}


# Environment variable to enable/disable automatic sender terminal ID injection.
# Defaults to enabled (issue #284): callback routing must not depend on the
# supervisor LLM remembering to hand-write its terminal ID into the message.
ENABLE_SENDER_ID_INJECTION = os.getenv("CAO_ENABLE_SENDER_ID_INJECTION", "true").lower() == "true"

# The two sender-ID suffixes. They are composed ONLY through
# ``append_sender_suffix`` so the structured-prompt guard below applies to
# every call site (test_sender_suffix_structured_prompt.py enforces this).
ASSIGN_SUFFIX_TEMPLATE = (
    "[Assigned by terminal {terminal_id}. "
    "When done, send results back to terminal {terminal_id} using send_message]"
)
MESSAGE_SUFFIX_TEMPLATE = (
    "[Message from terminal {terminal_id}. Use send_message MCP tool for any follow-up work.]"
)

# Providers whose CLI dispatches an input whose first character is ``@`` as a
# structured prompt invocation rather than prose. This is a property of the
# RECEIVING terminal's CLI, not of the text: Claude Code, Codex, Gemini,
# Copilot CLI and OpenCode read a leading ``@path`` as a file mention inside
# ordinary prose and need the callback suffix exactly as much as any other
# task (review on PR #1028). Only kiro-cli has the no-terminator grammar
# described in ``is_structured_prompt_invocation``.
STRUCTURED_PROMPT_PROVIDERS = frozenset({ProviderType.KIRO_CLI.value})

# A deferred provider lookup. The receiver's provider often costs an HTTP GET
# (the worker row, the remote profile store); passing a resolver instead of a
# string lets ``append_sender_suffix`` pay that only for ``@``-leading
# messages, which is the only case where the answer changes anything.
ProviderResolver = Callable[[], Optional[str]]


def _leads_with_at(message: str) -> bool:
    """True when the first non-blank character of ``message`` is ``@``."""
    return message.lstrip().startswith("@")


def is_structured_prompt_invocation(message: str, provider: Optional[str]) -> bool:
    """True when ``provider``'s CLI will read ``message`` as ``@<prompt> [args]``.

    kiro-cli dispatches any input whose first character is ``@`` as an MCP
    prompt call (e.g. ``@agent-sop:code-analysis query="..."``): it strips the
    ``@``, shlex-splits the ENTIRE remaining input (newlines included), takes
    the first token as the prompt name and zips every further token
    positionally onto the prompt's declared arguments. The grammar has no
    terminator, so text appended anywhere after the invocation is read as
    parameter values -- a trailing sender-ID suffix landed in the SOP's
    optional ``thoroughness`` parameter as ``[Assigned`` (issue #70).

    Two conditions, both required:

    * ``provider`` is in ``STRUCTURED_PROMPT_PROVIDERS``. Every other provider
      treats a leading ``@path`` as a file mention in prose, where the suffix
      is both safe and needed. An unknown provider (``None``) is treated as
      prose so the worker keeps its callback instruction, which is what every
      provider received before issue #70 was fixed.
    * the first non-blank character of ``message`` is ``@``. An ``@``-mention
      inside prose (``Review @src/main.py``) is never an invocation.
    """
    return provider in STRUCTURED_PROMPT_PROVIDERS and _leads_with_at(message)


def append_sender_suffix(
    message: str,
    template: str,
    terminal_id: str,
    *,
    provider: Optional[Union[str, ProviderResolver]],
) -> str:
    """Append the sender-ID suffix as its own paragraph, unless the RECEIVING
    provider would absorb it as a prompt parameter.

    ``provider`` is the provider of the terminal that will read the message:
    a string when the caller already knows it, or a zero-argument resolver
    that is called only when ``message`` leads with ``@`` (ordinary prose
    never pays for the lookup). ``None`` means unknown and keeps the suffix.
    The argument is keyword-only and has no default so a new call site cannot
    forget to say which provider it is sending to.

    Suppressing the suffix loses only the in-message reminder: callback
    routing is structural since issue #284 (``caller_id`` on the worker row,
    ``send_message`` without ``receiver_id`` routes to the recorded caller).
    """
    if _leads_with_at(message):
        resolved = provider() if callable(provider) else provider
        if is_structured_prompt_invocation(message, resolved):
            return message
    return message + "\n\n" + template.format(terminal_id=terminal_id)


# Terminal count threshold for cleanup nudge
TERMINAL_CLEANUP_NUDGE_THRESHOLD = 10

# How many times handoff's synchronous create is sent, all under the SAME
# idempotency key and each with the full ``synchronous_create_timeout`` budget
# (review on PR #773). That budget is the client's view of the server's init
# allowance (issue #710); it can still be outrun, for example when the server
# reads a larger ``provider_init_timeout`` than the client does. The client
# never guesses from the exception type whether its timed-out attempt reached
# the server: if it did, the retry is an idempotent replay, which cao-server
# holds until the original provider.initialize() settles and then returns the
# READY terminal (or the original failure); if it did not (e.g. a
# ConnectTimeout), the retry is a fresh create that gets the same full budget
# as a first attempt.
_HANDOFF_CREATE_ATTEMPTS = 3
_TERMINAL_ID_PATTERN = re.compile(r"^[a-f0-9]{8}$")


def _current_terminal_id() -> Optional[str]:
    """Return a valid CAO terminal ID from the calling process's environment, if configured.

    The canonical resolver for "who is calling" -- shared by the MCP tools
    (via ``CAO_TERMINAL_ID`` in the MCP subprocess's env) and the ``cao
    agent`` CLI commands (via the same env var in the invoking shell). Same
    validation either way: an unset var means "no caller identity available"
    (``None``), a malformed one is a hard error, never silently ignored.
    """
    terminal_id = os.environ.get("CAO_TERMINAL_ID")
    if not terminal_id:
        return None
    if not _TERMINAL_ID_PATTERN.fullmatch(terminal_id):
        raise ValueError(
            "Invalid CAO_TERMINAL_ID: expected an 8-character lowercase hexadecimal terminal ID"
        )
    return terminal_id


def _get_cleanup_nudge() -> str:
    """Return a cleanup nudge string if the session has too many terminals, else empty string."""
    try:
        current_terminal_id = _current_terminal_id()
        if not current_terminal_id:
            return ""
        resp = requests.get(
            f"{API_BASE_URL}/terminals/{current_terminal_id}",
            headers=_auth_headers() or None,
            timeout=_mcp_timeout(),
        )
        if resp.status_code != 200:
            return ""
        session_name = resp.json().get("session_name")
        if not session_name:
            return ""
        resp = requests.get(
            f"{API_BASE_URL}/sessions/{session_name}/terminals",
            headers=_auth_headers() or None,
            timeout=_mcp_timeout(),
        )
        if resp.status_code != 200:
            return ""
        count = len(resp.json())
        if count >= TERMINAL_CLEANUP_NUDGE_THRESHOLD:
            return (
                f" NOTE: This session has {count} terminals. "
                f"Consider calling delete_terminal on terminals you no longer need."
            )
    except Exception:
        pass
    return ""


def _teardown_sentence(terminal_id: Optional[str], torn_down: bool) -> str:
    """State only whether the worker terminal was torn down (issue #1203).

    No instruction and no liveness claim. Empty when no terminal is known, since
    there is then no terminal to name.
    """
    if not terminal_id:
        return ""
    state = "was torn down" if torn_down else "was not torn down"
    return f". Worker terminal {terminal_id} {state}."


# --- Cross-node placement + callback routing (one-agent-per-pod topology) ---
# A supervisor may delegate to a REMOTE CAO node by passing ``target_host`` to
# assign/handoff. The worker terminal is then created on that node via its REST
# API instead of the caller's local cao-server. For replies to route back
# cross-node, two env vars are involved:
#
#   CAO_ADVERTISED_URL        set on the SUPERVISOR's node: the base URL at
#                             which peers (worker pods) can reach THIS node's
#                             cao-server (e.g. http://cao-supervisor:9889).
#                             Required for remote assign — without it the
#                             remote worker would have no reachable address to
#                             send results back to.
#   CAO_ELASTIC_CALLBACK_URL  optional narrow broker gateway used only by
#                             assign_elastic workers, so they never receive the
#                             supervisor control API URL.
#   CAO_CALLBACK_URL /        injected by the supervisor into the REMOTE worker
#   CAO_CALLBACK_TERMINAL_ID  terminal's environment at creation time: the
#                             supervisor cao-server's advertised URL and the
#                             supervisor's terminal ID. send_message on the
#                             worker uses them to deliver replies to the
#                             supervisor's node (its own local DB has no row
#                             for the supervisor's terminal).
#
# All three unset = single-node behavior, byte-for-byte unchanged. The env-var
# NAMES live in constants.py (imported above) because terminal_service also
# reads them server-side to notify a cross-node supervisor of deferred-init
# failures.

# Default port assumed for a bare ``target_host`` DNS name (every CAO node in
# the k8s manifests listens on 9889; override by passing host:port or a URL).
DEFAULT_TARGET_PORT = 9889

# Connect-leg timeout (seconds) for HTTP calls to a REMOTE node. Remote calls
# use a (connect, read) tuple so a black-holed/unreachable node fails in
# seconds instead of consuming the full read budget (which for handoff is
# timeout+180s).
REMOTE_CONNECT_TIMEOUT = 10.0


def _callback_route() -> Tuple[Optional[str], Optional[str]]:
    """Return ``(callback_base_url, callback_terminal_id)`` for a remote worker.

    Both come from the env vars the supervisor injected at remote-creation time
    (see the CALLBACK_* constants above). ``(None, None)``-ish values mean this
    terminal was created locally — callers must leave behavior unchanged then.
    """
    url = os.environ.get(CALLBACK_URL_ENV)
    terminal_id = os.environ.get(CALLBACK_TERMINAL_ID_ENV)
    return (url.rstrip("/") if url else None, terminal_id or None)


def has_discovery_grant(allowed_tools: Optional[Any]) -> bool:
    """Whether a terminal's resolved ``allowed_tools`` carries the ``discovery`` grant.

    One definition shared by ``_require_discovery_marker`` (the gate on
    ``list_siblings`` / ``update_metadata``) and the ``send_message`` sibling
    allowance below, so the two can never disagree about who holds the grant.
    ``None`` (no role/allowedTools resolved at all) and ``"*"`` both mean
    unrestricted, matching ``resolve_allowed_tools``' own semantics.
    """
    if allowed_tools is None:
        return True
    return "*" in allowed_tools or DISCOVERY_TOOL_MARKER in allowed_tools


def _target_binding_denial(
    target_id: str,
    *,
    base_url: Optional[str] = None,
    target_meta: Optional[Dict[str, Any]] = None,
    allow_parent: bool = False,
    allow_discovered_sibling: bool = False,
) -> Optional[str]:
    """Return a refusal message if the calling terminal may not act on ``target_id``.

    Binds the terminal-targeting MCP tools (``delete_terminal``,
    ``answer_user_prompt``, ``send_message`` with an explicit receiver) to the
    caller's own place in the assign/handoff tree. ``None`` means allowed.

    * No ``CAO_TERMINAL_ID`` (operator shell, external MCP client, ``cao`` CLI
      outside a CAO pane): unchanged, there is no caller to bind to.
    * The caller's own terminal: allowed.
    * A terminal the caller created via assign/handoff (the target's recorded
      ``caller_id`` is the caller): allowed. This is what lets an in-terminal
      supervisor answer or delete its own workers, including a remote worker
      addressed by ``target_host``, whose row on that node records the
      supervisor as ``caller_id``.
    * A target on a REMOTE node (``base_url`` differs from the local server)
      whose row reports this caller as ``callback_terminal_id``: allowed. A
      remote node never records the supervisor as ``caller_id`` (it has no row
      for the supervisor); it does keep the ``CAO_CALLBACK_TERMINAL_ID`` the
      supervisor injected, and ``GET /terminals/{id}`` publishes it in that
      field. A remote node too old to return the field refuses, fail closed.
    * With ``allow_parent``: the caller's own creator, found through the
      caller's ``caller_id`` row or ``CAO_CALLBACK_TERMINAL_ID`` for a remote
      worker: allowed. Only ``send_message`` wants this (a worker replying up).
      Checked before the target is looked up, because it does not need the
      target's row: a reply still goes up when that row cannot be read.
    * With ``allow_discovered_sibling``: when the caller holds the
      ``discovery`` grant (same test as ``_require_discovery_marker``), a
      target that ``GET /terminals/{own}/siblings`` returns (widest scope the
      caller may see: full own group, ``cross_session=true``): allowed. This
      keeps the documented peer flow of issue #432, "find siblings with
      list_siblings, then message them with send_message", with exact
      membership. Only ``send_message`` wants this.
    * Anything else (a sibling without the grant, another supervisor's worker,
      an unrelated session): refused before any state-changing HTTP call is
      made.

    A target the server does not know (404) is NOT refused here, so the tool's
    own request still produces its usual not-found result. Any other failure of
    the target's lookup refuses, fail closed, with the detail attached. A failed
    lookup of the caller's own row refuses only when the target's row does not
    already prove the relation.

    This runs in the MCP server process next to the agent. It stops a confused
    or prompt-injected agent from steering a tool at another terminal through
    the tool interface. It is not server-side identity: the HTTP API still
    authorises by scope only.
    """
    own_id = _current_terminal_id()
    if not own_id or target_id == own_id:
        return None

    base = (base_url or API_BASE_URL).rstrip("/")
    is_remote = base != API_BASE_URL.rstrip("/")
    timeout = (REMOTE_CONNECT_TIMEOUT, _mcp_timeout()) if is_remote else _mcp_timeout()

    if allow_parent:
        _, callback_terminal_id = _callback_route()
        if callback_terminal_id and target_id == callback_terminal_id:
            return None

    own_meta: Optional[Dict[str, Any]] = None
    own_error: Optional[Exception] = None
    if (allow_parent or allow_discovered_sibling) and not is_remote:
        try:
            own_response = requests.get(
                f"{API_BASE_URL}/terminals/{own_id}",
                headers=_auth_headers() or None,
                timeout=_mcp_timeout(),
            )
            own_response.raise_for_status()
            own_meta = own_response.json()
        except (requests.RequestException, ValueError) as exc:
            # Not a refusal yet: the target's row may still name this caller.
            own_error = exc
        # The caller's row alone proves this one, so it is settled before the
        # target is read: a supervisor whose row has damaged JSON still gets
        # replies by id. One with a bad ``last_active`` or non-UTF-8 TEXT does
        # not: this check passes, but the inbox route then fails to read the row.
        if allow_parent and own_meta is not None and own_meta.get("caller_id") == target_id:
            return None

    if target_meta is None:
        try:
            response = requests.get(
                f"{base}/terminals/{target_id}",
                headers=_auth_headers_for(base) or None,
                timeout=timeout,
            )
            if response.status_code == 404:
                return None
            response.raise_for_status()
            target_meta = response.json()
        except (requests.RequestException, ValueError) as exc:
            # ValueError covers a 200 with a non-JSON body: fail closed, not loud.
            return (
                f"Could not verify that terminal {own_id} may act on terminal "
                f"{target_id} ({exc}); refusing."
            )

    if target_meta.get("caller_id") == own_id:
        return None

    # Only a REMOTE row is read this way: a local row's callback_terminal_id
    # names a supervisor on some other node, which this caller cannot be.
    if is_remote and target_meta.get("callback_terminal_id") == own_id:
        return None

    if (allow_parent or allow_discovered_sibling) and not is_remote:
        try:
            if own_meta is None:
                raise own_error or ValueError(f"terminal {own_id} answered no record")
            if allow_discovered_sibling and has_discovery_grant(own_meta.get("allowed_tools")):
                # The server compares against the caller's OWN persisted group
                # and clamps depth to it, so this is exactly what list_siblings
                # could ever return; cross_session=true is that tool's widest
                # explicit opt-in. A group-less caller gets [] and is refused.
                siblings_response = requests.get(
                    f"{API_BASE_URL}/terminals/{own_id}/siblings",
                    params={"cross_session": "true"},
                    headers=_auth_headers() or None,
                    timeout=_mcp_timeout(),
                )
                siblings_response.raise_for_status()
                siblings = siblings_response.json()
                if not isinstance(siblings, list):
                    raise ValueError("siblings response is not a list")
                if any(isinstance(s, dict) and s.get("id") == target_id for s in siblings):
                    return None
        except (requests.RequestException, ValueError) as exc:
            # ValueError covers a 200 with a non-JSON body: fail closed, not loud.
            return (
                f"Could not verify that terminal {own_id} may act on terminal "
                f"{target_id} ({exc}); refusing."
            )

    relation = "itself or terminals it created via assign or handoff"
    if allow_parent:
        relation += ", or the terminal that created it"
    if allow_discovered_sibling:
        relation += ", or a sibling it can discover with list_siblings"
    return (
        f"Terminal {own_id} may only act on {relation}. " f"Terminal {target_id} is none of those."
    )


def _resolve_target_base_url(target_host: str) -> str:
    """Normalize a ``target_host`` value into a cao-server base URL.

    Accepts a full URL (``http://host:port``), a ``host:port`` pair, or a bare
    DNS name / hostname (port defaults to DEFAULT_TARGET_PORT, the port every
    CAO node in the k8s manifests listens on).

    Note: a BARE IPv6 literal (e.g. ``::1`` or ``fd00::2``) contains ``:`` and
    would be misparsed by the host:port branch below — pass IPv6 targets as a
    full bracketed URL instead (``http://[fd00::2]:9889``), which the ``://``
    branch handles verbatim.
    """
    host = target_host.strip()
    if not host:
        raise ValueError("target_host must not be empty")
    if "://" in host:
        return host.rstrip("/")
    if ":" in host:
        return f"http://{host}"
    return f"http://{host}:{DEFAULT_TARGET_PORT}"


def _wait_remote_ready(base_url: str, timeout: float) -> None:
    """Poll a remote node's ``/health`` until it answers, or raise.

    Exists because "the pod is Ready" and "the Service in front of the pod is
    routable" are different claims, and only the second one is what a caller
    needs. A broker that leases a worker the moment its workload and Service objects
    exist is handing back an address that becomes usable shortly afterwards -
    endpoint published, kube-proxy rules programmed on this node - and the
    difference is a second or two that no readiness probe on the pod can observe.
    Waiting here, on the address actually about to be used, is the only check
    that covers both.

    Polls rather than retrying the real request, and polls a GET, because that is
    what makes this safe: ``POST /sessions`` is not idempotent, so retrying it
    through a connection error risks two terminals on a node that allows one.
    ``GET /health`` can be retried as often as we like.

    A short per-attempt connect timeout on purpose: the expected failure while a
    Service converges is a fast refusal or a DNS miss, and spending 10s on each
    would turn a 2s wait into one attempt.

    Raises:
        ValueError: the node did not answer within ``timeout``.
    """
    deadline = time.monotonic() + timeout
    attempt = 0
    last_error = "no attempt made"
    while True:
        attempt += 1
        try:
            response = requests.get(
                f"{base_url}/health",
                headers=_auth_headers_for(base_url) or None,
                timeout=(2.0, 5.0),
            )
            if response.status_code < 400:
                if attempt > 1:
                    logger.info("Remote node %s answered /health on attempt %d", base_url, attempt)
                return
            last_error = f"HTTP {response.status_code}"
        except requests.RequestException as exc:
            last_error = str(exc)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError(
                f"remote CAO node at {base_url} did not become reachable within "
                f"{timeout:.0f}s ({attempt} attempts, last error: {last_error}); "
                f"check the pod's status, CoreDNS, and any NetworkPolicy on "
                f"worker ingress"
            )
        time.sleep(min(0.5, remaining))


def _resolve_remote_provider(base_url: str, agent_profile: str) -> str:
    """Resolve a worker's provider from the REMOTE node's own profile store.

    Mirrors ``utils.agent_profiles.resolve_provider`` but over HTTP: profiles
    are installed per node, so the caller's local store is the wrong place to
    look for a profile that will run remotely (the supervisor node typically
    only installs supervisor profiles). Falls back to DEFAULT_PROVIDER only when
    the remote profile is missing (404) or a successful response does not pin a
    provider — the remote node's provider init will surface a clear error if that
    guess is wrong. Other HTTP failures are raised rather than silently changing
    providers.

    A CONNECTION-level failure raises instead of falling back: it doubles as
    the reachability probe for the whole remote call, and guessing a provider
    only to post the real work to the same dead node would waste the caller's
    full timeout budget on a node we already know is unreachable.

    Raises:
        ValueError: the remote node could not be reached at all, or returned an
            unexpected non-error status.
        requests.HTTPError: the profile lookup returned an HTTP error other than
            404.
    """
    try:
        response = requests.get(
            f"{base_url}/agents/profiles/{agent_profile}",
            headers=_auth_headers_for(base_url) or None,
            timeout=(REMOTE_CONNECT_TIMEOUT, _mcp_timeout()),
        )
    except requests.RequestException as exc:
        raise ValueError(
            f"cannot reach remote CAO node at {base_url} ({exc}); check "
            f"target_host and that the node's cao-server is up"
        )
    if response.status_code == 404:
        return DEFAULT_PROVIDER
    if response.status_code != 200:
        response.raise_for_status()
        raise ValueError(
            f"remote profile lookup at {base_url} returned unexpected "
            f"HTTP {response.status_code}"
        )
    provider = response.json().get("provider")
    if provider:
        return str(provider)
    return DEFAULT_PROVIDER


def _cleanup_remote_terminal(base_url: str, terminal_id: str) -> bool:
    """Best-effort DELETE of a terminal on a REMOTE node.

    Used when a remote handoff step fails/times out: ``run_agent_step`` only
    tears the worker terminal down on SUCCESS, and on a CAO_MAX_TERMINALS=1
    worker pod a leftover terminal occupies the pod's only slot — permanently,
    since the supervisor's local delete cannot reach it. A 404 counts as
    cleaned (already gone). Never raises; returns False so the caller can put
    the manual cleanup route in its failure message.
    """
    try:
        response = requests.delete(
            f"{base_url}/terminals/{terminal_id}",
            headers=_auth_headers_for(base_url) or None,
            timeout=(REMOTE_CONNECT_TIMEOUT, _mcp_timeout()),
        )
        if response.status_code == 404:
            return True
        return response.status_code < 400
    except requests.RequestException as exc:
        logger.warning("Cleanup of remote terminal %s at %s failed: %s", terminal_id, base_url, exc)
        return False


def _is_unreadable_store_error(exc: BaseException) -> bool:
    """True for ``load_agent_profile``'s RuntimeError wrapping an OS-level read error.

    ``load_agent_profile`` wraps without ``from``, so the OSError is on __context__.
    """
    return isinstance(exc, RuntimeError) and isinstance(exc.__context__, OSError)


def _fetch_profile_from_server(profile_name: str) -> Any:
    """Fetch a parsed agent profile from cao-server's ``GET /agents/profiles/{name}``."""
    from cli_agent_orchestrator.models.agent_profile import AgentProfile

    response = requests.get(
        f"{API_BASE_URL}/agents/profiles/{quote(profile_name, safe='')}",
        headers=_auth_headers() or None,
        timeout=_mcp_timeout(),
    )
    response.raise_for_status()
    return AgentProfile.model_validate(response.json())


def _load_child_profile(child_profile_name: str) -> Any:
    """Load a child's agent profile, asking cao-server when this process can't read it.

    This runs in the caller's process -- for ``assign``/``handoff`` that is
    cao-mcp-server, a child of the supervisor's CLI. A sandboxing CLI can hide the
    agent store from it: kiro-cli with ``"sandbox": true`` gives its MCP children a
    synthetic ``~/.aws``, so every read failed with ``Permission denied`` and every
    ``assign`` failed. cao-server reads the same store unsandboxed, so on an OS-level
    read error fetch the parsed profile from it instead. The intersection below then
    runs on the same profile it would have read locally. FileNotFoundError and parse
    errors still propagate unchanged.
    """
    from cli_agent_orchestrator.utils.agent_profiles import load_agent_profile

    try:
        return load_agent_profile(child_profile_name)
    except RuntimeError as exc:
        if not _is_unreadable_store_error(exc):
            raise
        try:
            return _fetch_profile_from_server(child_profile_name)
        except Exception as fallback_exc:
            logger.warning(
                "Profile '%s' unreadable locally (%s) and cao-server fallback failed: %s",
                child_profile_name,
                exc.__context__,
                fallback_exc,
            )
        # Bare raise outside the inner handler: re-raises the original error with its
        # OSError context intact (raising it inside would chain fallback_exc instead).
        raise


def _resolve_child_provider(agent_profile: str, fallback_provider: str) -> str:
    """``resolve_provider`` that survives a sandboxed agent store.

    ``resolve_provider`` treats any load failure as "no provider pinned" and
    returns the fallback (the supervisor's provider), which the client then sends
    as an explicit ``provider=`` the server honours. Under the same sandbox as
    ``_load_child_profile``, a child pinned to another CLI would silently launch
    on the supervisor's. When the local read fails only because the store is
    unreadable, read the pin from cao-server's copy instead; every other outcome
    is exactly ``resolve_provider``'s, which re-reads the profile. Reserved
    ephemeral names never fall back: they fail with FileNotFoundError or
    EphemeralProfileUnavailable, not an unreadable-store error.
    """
    from cli_agent_orchestrator.utils.agent_profiles import (
        load_launch_profile,
        provider_from_profile,
    )

    try:
        load_launch_profile(agent_profile)
    except RuntimeError as exc:
        if _is_unreadable_store_error(exc):
            try:
                profile = _fetch_profile_from_server(agent_profile)
            except Exception as fallback_exc:
                logger.warning(
                    "Profile '%s' unreadable locally (%s) and cao-server fallback failed: "
                    "%s; using provider '%s'",
                    agent_profile,
                    exc.__context__,
                    fallback_exc,
                    fallback_provider,
                )
                return fallback_provider
            return provider_from_profile(profile, agent_profile, fallback_provider)
    except Exception:  # noqa: BLE001 - every other outcome is resolve_provider's to judge
        pass
    return resolve_provider(agent_profile, fallback_provider=fallback_provider)


def _resolve_child_allowed_tools(
    parent_allowed_tools: Optional[list],
    child_profile_name: str,
    parent_ceiling: Optional[list] = None,
    parent_id: Optional[str] = None,
    parent_profile: Optional[str] = None,
) -> Optional[str]:
    """Resolve the child's allowed_tools and precheck them against the parent's ceiling.

    The child's list is its OWN profile resolution (role default or
    ``allowedTools``), never widened; a child with no profile inherits the
    parent's list. It is then checked against ``parent_ceiling`` -- the
    parent's RECORDED ``delegate_tools``, or for a pre-migration row its own
    allowlist -- and a child whose list exceeds that ceiling raises
    ``DelegationCeilingError`` with the same text the server produces, so the
    agent sees the refusal before the HTTP round trip. The server re-checks
    against the stored row and stays authoritative (``utils/delegation.py``).
    A parent with no identity and no recorded list (``None``) is the operator,
    whose ceiling is ``*``; an identified parent recording neither is refused.

    Returns:
        Comma-separated string of the child's allowed tools, or None for an
        unrestricted child under an unrestricted parent.
    """
    from cli_agent_orchestrator.agent_plugins.mcp_delivery import grantable_server_names
    from cli_agent_orchestrator.utils.tool_mapping import resolve_allowed_tools

    try:
        child_profile = _load_child_profile(child_profile_name)
        mcp_server_names = grantable_server_names(child_profile)
        child_allowed = resolve_allowed_tools(
            child_profile.allowedTools, child_profile.role, mcp_server_names
        )
    except FileNotFoundError:
        child_allowed = None

    # The ceiling the child must fit inside: the parent's RECORDED
    # delegate_tools, or, for a row written before that column existed, the
    # parent's own allowlist (the strict reading; see
    # utils/delegation.ceiling_from_row). None = an unrestricted parent.
    ceiling = parent_ceiling if parent_ceiling is not None else parent_allowed_tools
    if ceiling is None:
        if parent_id is not None:
            # An identified parent whose row records neither a ceiling nor an
            # allowlist (pre-migration, launched with no resolvable profile) has
            # no immutable authority to delegate from; the server refuses the
            # same way (utils/delegation.ceiling_from_row). Never fall back to
            # the profile on disk, which can be edited after the fact.
            raise DelegationCeilingError(
                f"Delegation refused: terminal {parent_id}"
                + (f" (profile '{parent_profile}')" if parent_profile else "")
                + f" records neither a delegation ceiling nor an allowlist, so it cannot "
                f"launch '{child_profile_name}'. Relaunch it so its ceiling is recorded.",
                parent_id=parent_id,
                child_profile=child_profile_name,
            )
        ceiling = ["*"]

    # A child with no profile of its own inherits the parent's restrictions,
    # which by construction fit inside the ceiling.
    if child_allowed is None:
        if "*" in ceiling and parent_allowed_tools is None:
            return None
        return ",".join(parent_allowed_tools if parent_allowed_tools is not None else ceiling)

    # Precheck (the server is authoritative; this gives the early error). An
    # explicit child ["*"] is honoured only within the parent's ceiling (#141
    # as bounded here): under a supervisor it stays unrestricted, under a
    # restricted parent it is refused with the tools named.
    excess = tools_exceeding(child_allowed, ceiling)
    if excess:
        raise DelegationCeilingError(
            describe_rejection(
                parent_id=parent_id,
                parent_profile=parent_profile,
                child_profile=child_profile_name,
                excess=excess,
                ceiling=ceiling,
            ),
            excess=excess,
            parent_id=parent_id,
            child_profile=child_profile_name,
        )
    if "*" in child_allowed:
        return None
    return ",".join(child_allowed)


def _remote_ephemeral_refusal(name: str, target_host: Optional[str]) -> Optional[str]:
    """Refuse before contacting another node; the name belongs to its creator node."""
    from cli_agent_orchestrator.utils import agent_profiles

    if target_host and agent_profiles.routes_to_ephemeral_store(name):
        from cli_agent_orchestrator.services.ephemeral_service import log_refusal

        log_refusal(
            "remote_placement_not_allowed",
            os.environ.get("CAO_TERMINAL_ID"),
            name,
            "omit target_host",
        )
        return f"remote_placement_not_allowed: ephemeral agent '{name}' can only launch on the node that created it; omit target_host"
    return None


def _require_remote_delegation_ceiling(base_url: str, target_host: str) -> None:
    """Refuse a remote placement unless the target node evaluates delegation ceilings.

    The ceiling travels as ``caller_ceiling`` in the request body. A node from
    before that field existed accepts the body and IGNORES the field, so the
    worker would launch unbounded with no error anywhere -- the version-skew
    case this probe exists to close. ``/health`` advertises
    ``features: ["delegation_ceiling"]`` once a node enforces it.

    Raises:
        ValueError: the node is unreachable, or does not advertise the feature.
    """
    try:
        # Same form as the remote-health wait above: ``_auth_headers_for`` is
        # empty for any host but this one, so no bearer reaches the remote node,
        # and the bearer census (#991) can see the call is routed through it.
        response = requests.get(
            f"{base_url}/health",
            headers=_auth_headers_for(base_url) or None,
            timeout=(REMOTE_CONNECT_TIMEOUT, 5.0),
        )
        features = response.json().get("features") if response.status_code == 200 else None
    except (requests.RequestException, ValueError) as exc:
        raise ValueError(
            f"cannot verify that remote CAO node {target_host} enforces delegation "
            f"ceilings ({exc}); refusing to place work there"
        )
    if not isinstance(features, list) or REMOTE_FEATURE not in features:
        raise ValueError(
            f"remote CAO node {target_host} does not enforce delegation ceilings "
            f"(its /health lacks the '{REMOTE_FEATURE}' feature, so it would launch the "
            f"worker unbounded by this terminal's allowlist). Upgrade cao on that node, "
            f"or omit target_host."
        )


def _own_delegation_ceiling() -> list:
    """The calling terminal's recorded delegation ceiling, read from its own row.

    For remote placement, where the target has no row for this terminal. Uses
    the stored ``delegate_tools`` and falls back to the terminal's own effective
    allowlist for a row written before that column existed (the same strict
    reading the server applies, ``utils/delegation.ceiling_from_row``).

    Raises:
        ValueError: no ``CAO_TERMINAL_ID``, or the row/ceiling cannot be read.
    """
    current_terminal_id = _current_terminal_id()
    if not current_terminal_id:
        raise ValueError(
            "remote placement needs CAO_TERMINAL_ID so this terminal's delegation "
            "ceiling can be sent to the target node"
        )
    try:
        response = requests.get(
            f"{API_BASE_URL}/terminals/{current_terminal_id}",
            headers=_auth_headers() or None,
            timeout=_mcp_timeout(),
        )
        response.raise_for_status()
        row = response.json()
        ceiling = ceiling_from_row(row)
    except Exception as exc:  # noqa: BLE001  (an unknown ceiling must not place work)
        raise ValueError(
            f"the delegation ceiling of terminal {current_terminal_id} could not be "
            f"read ({exc}); refusing remote placement"
        )
    if ceiling is None:
        raise ValueError(
            f"the delegation ceiling of terminal {current_terminal_id} could not be "
            f"resolved; relaunch it so the ceiling is recorded"
        )
    return ceiling


class EphemeralClaim(NamedTuple):
    """Recorded launch authority, or an existing terminal returned by a keyed retry."""

    provider: str
    effective_tools: list[str]
    claim_id: Optional[str] = None
    terminal_id: Optional[str] = None
    # #1099 (provisional): the stored spec declared provider "auto", so the launch may run
    # another CLI than ``provider``; text shaped before the launch is provider-neutral.
    provider_auto: bool = False


class _ClaimRefused(ValueError):
    """Carry only the policy relay's public rule and message to the handler."""

    def __init__(
        self,
        rule: str,
        message: str,
        status_code: Optional[int] = None,
        terminal_id: Optional[str] = None,
    ):
        super().__init__(message)
        self.rule = rule
        # The HTTP status behind a generic refusal, so handoff can tell a failed
        # original (424) from an unknown outcome (review on PR #773).
        self.status_code = status_code
        # The failed original's retained terminal, named by a 424 (issue #943).
        self.terminal_id = terminal_id


def _local_claim_refusal(rule: str, detail: str = "") -> _ClaimRefused:
    from cli_agent_orchestrator.services.ephemeral_service import log_refusal

    log_refusal(rule, os.environ.get("CAO_TERMINAL_ID"), None, detail)
    return _ClaimRefused(rule, f"ephemeral policy: {rule}" + (f" {detail}" if detail else ""))


def _claim_ephemeral(
    name: str, model: Optional[str], idempotency_key: Optional[str] = None
) -> Optional[EphemeralClaim]:
    """Claim reserved names before resolution; installed targets keep their old path."""
    from cli_agent_orchestrator.utils import agent_profiles

    if not agent_profiles.routes_to_ephemeral_store(name):
        return None
    if model is not None:
        raise _local_claim_refusal("model_override_not_allowed", "set model_tier in the spec")
    caller_id = _current_terminal_id()
    if not caller_id:
        raise _local_claim_refusal("not_owner")
    try:
        response = requests.post(
            f"{API_BASE_URL}/ephemeral-agents/{name}/claim",
            params={"caller_id": caller_id},
            json={"idempotency_key": idempotency_key} if idempotency_key is not None else {},
            headers=_auth_headers() or None,
            timeout=_mcp_timeout(),
        )
        data = response.json()
        if response.status_code != 200:
            error = data.get("detail") if isinstance(data, dict) else None
            if isinstance(error, dict):
                raise _ClaimRefused(
                    error.get("rule", "unexpected_failure"),
                    error.get("message", "ephemeral policy: unexpected_failure"),
                )
            raise ValueError()
        if data.get("replayed") is True:
            terminal_id = data["terminal_id"]
            # The replay response deliberately contains only the terminal id.
            # Recover its recorded launch settings, never resolve the profile again.
            response = requests.get(
                f"{API_BASE_URL}/terminals/{terminal_id}",
                headers=_auth_headers() or None,
                timeout=_mcp_timeout(),
            )
            response.raise_for_status()
            metadata = response.json()
            return EphemeralClaim(
                metadata["provider"], metadata["allowed_tools"], terminal_id=terminal_id
            )
        return EphemeralClaim(
            data["provider"],
            data["effective_tools"],
            data["claim_id"],
            provider_auto=data.get("provider_auto") is True,
        )
    except _ClaimRefused:
        raise
    except requests.exceptions.JSONDecodeError:
        raise _local_claim_refusal("unexpected_failure") from None
    except requests.HTTPError:
        raise _local_claim_refusal("unexpected_failure") from None
    except requests.RequestException:
        raise _local_claim_refusal(
            "creator_unresolved", "cao-server could not be reached"
        ) from None
    except (ValueError, KeyError, TypeError, AttributeError):
        raise _local_claim_refusal("unexpected_failure") from None


def _require_claim(name: str, claim: Optional[EphemeralClaim]) -> None:
    """Low-level helpers never launch a reserved target without a claim."""
    from cli_agent_orchestrator.utils import agent_profiles

    if claim is None and agent_profiles.routes_to_ephemeral_store(name):
        raise ValueError("Ephemeral targets cannot be launched without a claim.")


def _decision_response_sink(notes: list[str]) -> Callable[[requests.Response], None]:
    def capture(response: requests.Response) -> None:
        try:
            value = response.headers.get(DECISION_RESPONSE_HEADER)
            if isinstance(value, str) and value:
                notes.append(value)
        except Exception:
            logger.warning("Decision response header could not be read")

    return capture


def _append_decision_note(message: str, notes: list[str]) -> str:
    return message + "; " + notes[-1] if notes else message


def _create_terminal(
    agent_profile: str,
    working_directory: Optional[str] = None,
    engine: Optional[str] = None,
    defer_init: bool = False,
    initial_message: Optional[str] = None,
    initial_message_orchestration_type: Optional[OrchestrationType] = None,
    memory_pack: Optional[Dict[str, Any]] = None,
    model: Optional[str] = None,
    use_worktree: bool = False,
    create_timeout: Optional[Union[float, Tuple[float, float]]] = None,
    idempotency_key: Optional[str] = None,
    lookup_only: bool = False,
    claim: Optional[EphemeralClaim] = None,
    description: Optional[str] = None,
    display_name: Optional[str] = None,
    task_id: Optional[str] = None,
    *,
    delegation_message: Optional[str] = None,
    delegation_kind: Optional[str] = None,
    response_sink: Optional[Callable[[requests.Response], None]] = None,
    expect_callback: bool = False,
) -> Tuple[str, str]:
    """Create a new terminal with the specified agent profile.

    Args:
        agent_profile: Agent profile for the terminal
        working_directory: Optional working directory for the terminal
        claim: Optional ephemeral launch claim for binding the child terminal
        description: Optional description persisted on the child terminal
        lookup_only: Review on PR #773. Ask cao-server only to RESOLVE
            ``idempotency_key`` to the terminal a prior call committed: it
            returns at once (without waiting for that terminal's provider
            initialization), never allocates, and answers 404 when nothing is
            committed. The result identifies a worker for inspection and
            cleanup; it is not permission to send it input.
        idempotency_key: Review on PR #634, issue #616. Forwarded as a query
            param to whichever endpoint this call hits (existing-session or
            new-session); the server returns the terminal a PRIOR call with
            the SAME key already created instead of creating a new one --
            safe to pass again after a lost response. See
            ``terminal_service.create_terminal``'s docstring for the
            mechanics. ``None`` (default): today's behavior, unprotected.
        create_timeout: Client-side timeout for the create POST only (the
            metadata/working-directory GETs above it keep using
            ``_mcp_timeout()`` regardless -- they're fast reads either way).
            ``None`` (default) keeps today's behavior (``_mcp_timeout()``,
            30s), which is fine for ``defer_init=True`` (assign's path:
            returns in <2s by design) but too short for a SYNCHRONOUS create
            that waits out ``provider.initialize()`` -- pass
            ``synchronous_create_timeout(agent_profile)`` from
            ``utils.init_allowance`` for that case (issue #710), as handoff
            does. A ``(connect, read)`` tuple is accepted as ``requests`` takes
            it, so only the read half is widened.
            A client-side timeout on this call is not fatal to the caller:
            retrying with the same ``idempotency_key`` either replays the
            original create (and waits for its initialization) or performs it
            if it never arrived (see ``_HANDOFF_CREATE_ATTEMPTS``).
        defer_init: If True, tell
            cao-server to skip the ``provider.initialize()`` wait and return
            as soon as the tmux window and DB record exist. Provider init
            (and, when ``initial_message`` is set, delivery of that message)
            runs as a background task on cao-server. The tool-call round-trip
            drops from tens of seconds to <2s, keeping it well under
            kiro-cli 2.11's ~60s per-tool client timeout.
        initial_message: This message is delivered to the newly created worker
            once its provider finishes initializing. For a new session, the
            message selects deferred initialization automatically; for an
            existing session, ``defer_init=True`` is required.
        initial_message_orchestration_type: Passed through to send_input for
            plugin event emission (assign/handoff).
        engine: Explicit Kiro engine for the child terminal.
        model: Explicit per-call model override for the new terminal, applied
            ahead of the agent profile's own static model field (where the
            resolved provider supports it). Honored by both the existing-
            session and new-session branches.
        use_worktree: If True, the created terminal gets an isolated git
            worktree (issue #100 Phase 1) instead of sharing
            ``working_directory`` as given. Honored by both the existing-
            session (assign/handoff) branch and the new-session branch --
            the latter previously dropped it silently (review on PR #634:
            a fresh-session ``cao agent handoff --use-worktree`` reported
            success while quietly not isolating the checkout) until
            ``POST /sessions`` grew the same parameter its
            ``/sessions/{name}/terminals`` sibling already had.

    Returns:
        Tuple of (terminal_id, provider)

    Raises:
        Exception: If terminal creation fails
    """
    _require_claim(agent_profile, claim)

    if claim is not None and claim.terminal_id is not None:
        return claim.terminal_id, claim.provider

    provider = DEFAULT_PROVIDER
    parent_allowed_tools = None

    # Get current terminal ID from environment
    current_terminal_id = _current_terminal_id()
    if current_terminal_id:
        # Get terminal metadata via API
        response = requests.get(
            f"{API_BASE_URL}/terminals/{current_terminal_id}",
            headers=_auth_headers() or None,
            timeout=_mcp_timeout(),
        )
        response.raise_for_status()
        terminal_metadata = response.json()

        # Treat the supervisor provider as a fallback, not an explicit override.
        provider = (
            claim.provider
            if claim is not None
            else _resolve_child_provider(
                agent_profile, fallback_provider=terminal_metadata["provider"]
            )
        )
        session_name = terminal_metadata["session_name"]
        parent_allowed_tools = terminal_metadata.get("allowed_tools")

        # If no working_directory specified, get conductor's current directory
        if working_directory is None:
            try:
                response = requests.get(
                    f"{API_BASE_URL}/terminals/{current_terminal_id}/working-directory",
                    headers=_auth_headers() or None,
                    timeout=_mcp_timeout(),
                )
                if response.status_code == 200:
                    working_directory = response.json().get("working_directory")
                    logger.info(f"Inherited working directory from conductor: {working_directory}")
                else:
                    logger.warning(
                        f"Failed to get conductor's working directory (status {response.status_code}), "
                        "will use server default"
                    )
            except Exception as e:
                logger.warning(
                    f"Error fetching conductor's working directory: {e}, will use server default"
                )

        # Resolve the child's allowed_tools and precheck them against the
        # caller's recorded delegation ceiling (the server re-checks from the
        # caller's row and is authoritative; this surfaces the error early). A
        # claimed ephemeral target already carries its policy-bounded tools.
        child_allowed_tools = (
            ",".join(claim.effective_tools)
            if claim is not None
            else _resolve_child_allowed_tools(
                parent_allowed_tools,
                agent_profile,
                parent_ceiling=terminal_metadata.get("delegate_tools"),
                parent_id=current_terminal_id,
                parent_profile=terminal_metadata.get("agent_profile"),
            )
        )

        # Create new terminal in existing session - always pass working_directory
        params = {"provider": provider, "agent_profile": agent_profile}
        # Record the creating terminal so send_message can route callbacks
        # structurally instead of parsing IDs out of message text (issue #284).
        params["caller_id"] = current_terminal_id
        if expect_callback:
            params["expect_callback"] = "true"
        if claim is not None and claim.claim_id is not None:
            params["claim_id"] = claim.claim_id
        if working_directory:
            params["working_directory"] = working_directory
        if child_allowed_tools:
            params["allowed_tools"] = child_allowed_tools
        if provider == ProviderType.KIRO_CLI.value and engine is not None:
            params["engine"] = engine
        if model and model.strip():
            params["model"] = model
        if use_worktree:
            params["use_worktree"] = "true"
        if idempotency_key:
            params["idempotency_key"] = idempotency_key
        if lookup_only:
            params["lookup_only"] = "true"
        normalized_display_name = normalize_display_name(display_name, truncate=True)
        if normalized_display_name is not None:
            params["display_name"] = normalized_display_name
        # The message payload goes in the JSON body, not the query string, so
        # prompt content isn't exposed in HTTP access logs and isn't subject to
        # URL-length limits. Only routing flags stay in params.
        json_body: Dict[str, Any] = {
            "description": normalize_description(description, truncate=True)
        }
        if task_id is not None:
            json_body["task_id"] = task_id
        if memory_pack is not None:
            json_body["memory_pack"] = memory_pack
        if defer_init:
            params["defer_init"] = "true"
            if initial_message is not None:
                json_body["initial_message"] = initial_message
            if initial_message_orchestration_type is not None:
                json_body["initial_message_orchestration_type"] = (
                    initial_message_orchestration_type.value
                    if isinstance(initial_message_orchestration_type, OrchestrationType)
                    else str(initial_message_orchestration_type)
                )

        if delegation_message:
            json_body = json_body or {}
            json_body["delegation_message"] = delegation_message
            if delegation_kind is not None:
                json_body["delegation_kind"] = delegation_kind

        response = requests.post(
            f"{API_BASE_URL}/sessions/{session_name}/terminals",
            params=params,
            json=json_body,
            headers=_auth_headers() or None,
            timeout=create_timeout if create_timeout is not None else _mcp_timeout(),
        )
        if claim is not None and response.status_code >= 400:
            kind, message, _, rule = _parse_run_step_error(response)
            if kind == "ephemeral_policy":
                raise _ClaimRefused(
                    rule or "unexpected_failure",
                    _bounded_launch_message(
                        message, f"ephemeral launch failed ({response.status_code})"
                    ),
                )
            raise _ClaimRefused(
                "unexpected_failure",
                _claim_launch_error_message(response),
                status_code=response.status_code,
                terminal_id=(
                    _retained_terminal_id(response) if response.status_code == 424 else None
                ),
            )
        response.raise_for_status()
        terminal = response.json()
    else:
        # Create new session with terminal.
        # POST /sessions automatically uses deferred init when an initial
        # message is present. A bare defer_init flag still cannot be represented
        # on that endpoint, so reject that narrower shape rather than silently
        # changing it to synchronous initialization.
        if defer_init and initial_message is None:
            raise ValueError(
                "defer_init requires initial_message when creating a new session "
                "(no current CAO_TERMINAL_ID)"
            )
        # A KEYED request derives its session name FROM the key instead of a
        # fresh uuid4, and without this a keyed retry on this branch could never
        # match (review on PR #634, issue #616). The server fingerprints
        # session_name, and this branch mints a new one per invocation, so two
        # keyed retries from outside a CAO terminal produced different
        # fingerprints for the same logical request: the retry missed its own
        # first attempt instead of reattaching to it. Deriving the name makes
        # the request byte-identical across attempts, which is the precondition
        # the fingerprint check has always assumed.
        #
        # sha256 of the key, truncated to the same 8 hex chars
        # `generate_session_name` uses, so the result is indistinguishable in
        # shape from a generated name and satisfies the same tmux-name rules.
        # Two DIFFERENT requests sharing a key collide on this name. Since issue
        # #944 the server scopes the key by request fingerprint, so the second
        # request is no longer refused with 409; it attempts its own create of
        # the SAME session name and fails there, because that session exists.
        # Use distinct keys for distinct requests.
        session_name = (
            generate_session_name_for_key(idempotency_key)
            if idempotency_key
            else generate_session_name()
        )
        provider = _resolve_child_provider(agent_profile, fallback_provider=provider)
        params = {
            "provider": provider,
            "agent_profile": agent_profile,
            "session_name": session_name,
        }
        if working_directory:
            params["working_directory"] = working_directory
        if provider == ProviderType.KIRO_CLI.value and engine is not None:
            params["engine"] = engine
        if model and model.strip():
            params["model"] = model
        if use_worktree:
            params["use_worktree"] = "true"
        if idempotency_key:
            params["idempotency_key"] = idempotency_key
        if lookup_only:
            params["lookup_only"] = "true"
        normalized_display_name = normalize_display_name(display_name, truncate=True)
        if normalized_display_name is not None:
            params["display_name"] = normalized_display_name

        json_body = {"description": normalize_description(description, truncate=True)}
        if memory_pack is not None:
            json_body["memory_pack"] = memory_pack
        if initial_message is not None:
            json_body["initial_message"] = initial_message
            if initial_message_orchestration_type is not None:
                json_body["initial_message_orchestration_type"] = (
                    initial_message_orchestration_type.value
                    if isinstance(initial_message_orchestration_type, OrchestrationType)
                    else str(initial_message_orchestration_type)
                )

        if delegation_message:
            json_body = json_body or {}
            json_body["delegation_message"] = delegation_message
            if delegation_kind is not None:
                json_body["delegation_kind"] = delegation_kind

        response = requests.post(
            f"{API_BASE_URL}/sessions",
            params=params,
            json=json_body,
            headers=_auth_headers() or None,
            timeout=create_timeout if create_timeout is not None else _mcp_timeout(),
        )
        response.raise_for_status()
        terminal = response.json()

    if response_sink is not None:
        response_sink(response)
    # The created terminal's own provider: a routed ephemeral launch runs another CLI than
    # the request named (#1099), and every later step reuses or shapes for this one.
    return terminal["id"], terminal.get("provider") or provider


def _send_direct_input(
    terminal_id: str, message: str, orchestration_type: OrchestrationType
) -> None:
    """Send input directly to a terminal (bypasses inbox).

    Args:
        terminal_id: Terminal ID
        message: Message to send
        orchestration_type: Orchestration mode for plugin event emission

    Raises:
        Exception: If sending fails
    """
    response = requests.post(
        f"{API_BASE_URL}/terminals/{terminal_id}/input",
        params={
            "message": message,
            # "supervisor" fallback is safe here: sender_id is a display label
            # for plugin event emission, never a routable callback address
            # (unlike the hard-error paths added for issue #284).
            "sender_id": os.environ.get("CAO_TERMINAL_ID", "supervisor"),
            "orchestration_type": orchestration_type,
        },
        headers=_auth_headers() or None,
        timeout=_mcp_timeout(),
    )
    response.raise_for_status()


def _shape_handoff_message(provider: str, message: str) -> str:
    """Return the handoff prompt, prepending the codex [CAO Handoff] banner.

    Codex needs to be told this is a blocking handoff so it outputs results
    directly rather than calling send_message back to the supervisor. The
    banner embeds this caller's CAO_TERMINAL_ID -- which is why prompt
    shaping stays caller-side (the cao-server process does not have it).
    Other providers get the message unchanged.

    Raises:
        ValueError: codex provider with no CAO_TERMINAL_ID — never tell a worker
            its supervisor is terminal 'unknown' (issue #284).
    """
    if provider != "codex":
        return message

    supervisor_id = _current_terminal_id()
    if not supervisor_id:
        raise ValueError(
            "CAO_TERMINAL_ID not set - cannot identify the supervisor terminal "
            "for the handoff context. Run handoff from inside a CAO terminal."
        )
    return (
        f"[CAO Handoff] Supervisor terminal ID: {supervisor_id}. "
        "This is a blocking handoff — the orchestrator will automatically "
        "capture your response when you finish. Complete the task and output "
        "your results directly. Do NOT use send_message to notify the supervisor "
        "unless explicitly needed — just do the work and present your deliverables.\n\n"
        f"{message}"
    )


def _send_direct_input_handoff(terminal_id: str, provider: str, message: str) -> None:
    """Send handoff payload to an agent, prepending orchestrator instructions if needed.

    Retained for the assign path and any direct callers; the codex banner logic
    lives in ``_shape_handoff_message`` so the single-seam handoff path and this
    direct path produce byte-identical shaped prompts.
    """
    handoff_message = _shape_handoff_message(provider, message)
    _send_direct_input(terminal_id, handoff_message, OrchestrationType.HANDOFF)


class HandoffContext(NamedTuple):
    """Supervisor-derived context for a handoff, resolved WITHOUT creating a terminal.

    The worker terminal must be created in the SAME tmux session as the
    supervisor, inherit the supervisor's allowed-tools, and record the
    supervisor as its caller (issue #284). These are resolved caller-side from
    the supervisor metadata so the single combined run-step call carries them.
    """

    provider: str
    session_name: Optional[str]
    caller_id: Optional[str]
    allowed_tools: Optional[list]
    claim_id: Optional[str] = None
    # Remote placement only: the supervisor's recorded delegation ceiling,
    # asserted to the target node (which has no row for the supervisor) so the
    # worker it creates is bounded by it. None on every local path, where the
    # server reads the ceiling from the caller_id row itself.
    caller_ceiling: Optional[list] = None


def _resolve_handoff_provider(
    agent_profile: str, claim: Optional[EphemeralClaim] = None
) -> HandoffContext:
    """Resolve the handoff context for a worker WITHOUT creating a terminal.

    Mirrors the resolution branch of the former ``_create_terminal``: a worker
    inherits the supervisor's provider as a FALLBACK (not an override), is placed
    in the supervisor's session, records the supervisor as ``caller_id`` (#284),
    and inherits the supervisor's allowed-tools intersected with the child
    profile. When NOT run inside a CAO terminal there is no supervisor: a fresh
    session is auto-created (``session_name=None``) and no caller is recorded.

    This lets the codex fast-fail and codex prompt-shaping run caller-side before
    the single combined run-step call, while preserving the same-session /
    caller_id / allowed_tools behavior the old six-call path had.
    """
    _require_claim(agent_profile, claim)

    current_terminal_id = _current_terminal_id()
    if not current_terminal_id:
        return HandoffContext(
            provider=_resolve_child_provider(agent_profile, fallback_provider=DEFAULT_PROVIDER),
            session_name=None,
            caller_id=None,
            allowed_tools=None,
        )

    response = requests.get(
        f"{API_BASE_URL}/terminals/{current_terminal_id}",
        headers=_auth_headers() or None,
        timeout=_mcp_timeout(),
    )
    response.raise_for_status()
    terminal_metadata = response.json()

    if claim is not None:
        return HandoffContext(
            claim.provider,
            terminal_metadata["session_name"],
            current_terminal_id,
            claim.effective_tools,
            claim.claim_id,
        )
    provider = _resolve_child_provider(
        agent_profile, fallback_provider=terminal_metadata["provider"]
    )
    # Resolve the child's allowed-tools via the same inheritance the old path
    # used; _resolve_child_allowed_tools returns a comma-separated string (or
    # None for unrestricted), which we split into the list the payload expects.
    parent_allowed_tools = terminal_metadata.get("allowed_tools")
    child_allowed_tools = _resolve_child_allowed_tools(
        parent_allowed_tools,
        agent_profile,
        parent_ceiling=terminal_metadata.get("delegate_tools"),
        parent_id=current_terminal_id,
        parent_profile=terminal_metadata.get("agent_profile"),
    )
    allowed_tools_list = child_allowed_tools.split(",") if child_allowed_tools else None
    return HandoffContext(
        provider=provider,
        session_name=terminal_metadata["session_name"],
        caller_id=current_terminal_id,
        allowed_tools=allowed_tools_list,
    )


def _terminal_id_from_detail(detail: str) -> Optional[str]:
    """Best-effort extraction of an 8-hex terminal id from an error detail.

    Fallback for an older server that returns a plain-string ``detail`` instead
    of the structured object. The current run-step endpoint returns terminal_id
    as a structured field (see ``_parse_run_step_error``); this regex is only
    used when that field is absent, and never for a 5xx (issue #1261).
    """
    match = re.search(r"terminal ([a-f0-9]{8})\b", detail)
    return match.group(1) if match else None


def _parse_run_step_error(
    response: requests.Response,
    *,
    scrape_terminal_id: bool = True,
) -> tuple[Optional[str], str, Optional[str], Optional[str]]:
    """Parse a run-step error into ``(kind, message, terminal_id, policy_rule)``.

    The run-step endpoint returns a STRUCTURED detail object
    ``{"message", "kind", "terminal_id"}`` so callers read the failure kind and
    the live terminal as fields. Falls back to the legacy plain-string detail
    (+ regex terminal-id scrape) when the structured shape is absent, so a
    newer client still works against an older server. Callers can disable the
    scrape for untrusted launch text without discarding structured worker ids.
    A 5xx is never scraped: the server names a 5xx's worker as a field, so
    ``terminal <id>`` text in a plain-string 5xx (the catch-all 500, a proxy)
    does not name the step's worker (issue #1261).
    """
    scrape_terminal_id = scrape_terminal_id and response.status_code < 500
    try:
        payload = response.json()
    except ValueError:
        fallback = f"status {response.status_code}"
        return None, fallback, None, None

    detail = payload.get("detail") if isinstance(payload, dict) else None
    if isinstance(detail, dict):
        message = detail.get("message") or f"status {response.status_code}"
        kind = detail.get("kind")
        rule = detail.get("rule", "unexpected_failure") if kind == "ephemeral_policy" else None
        field_tid = detail.get("terminal_id")
        if response.status_code >= 500 and not (
            isinstance(field_tid, str) and _TERMINAL_ID_PATTERN.fullmatch(field_tid)
        ):
            # A 5xx names its worker only through this field (issue #1261), and the
            # caller may DELETE that id on a remote node: accept only a well-formed id.
            field_tid = None
        return kind, message, field_tid, rule
    if isinstance(detail, str) and detail:
        tid = _terminal_id_from_detail(detail) if scrape_terminal_id else None
        return None, detail, tid, None
    fallback = f"status {response.status_code}"
    return None, fallback, None, None


def _bounded_launch_message(message: object, fallback: str) -> str:
    """Bound decoded launch text before relaying and normalise whitespace."""
    if not isinstance(message, str):
        return fallback
    cleaned = " ".join(
        "".join(
            " " if ch.isspace() else ch for ch in message[:4096] if ch.isspace() or ch.isprintable()
        ).split()
    )
    return cleaned or fallback


def _claim_launch_error_message(response: requests.Response) -> str:
    """Hide non-policy launch errors after a claim, including paths and git stderr."""
    return f"ephemeral launch failed ({response.status_code})"


def _receiver_provider(receiver_id: str) -> Optional[str]:
    """Provider of the terminal a ``send_message`` payload is addressed to.

    Reads the receiver's row from the node ``_send_to_inbox`` will post to:
    the callback node when the receiver is the recorded cross-node supervisor,
    otherwise this node, with the same one-shot retry against the callback
    node for an ID this node does not know. Returns ``None`` when no row can
    be read: the sender suffix is then kept, which is what every provider
    received before issue #70 was fixed, and the inbox POST that follows
    reports the real delivery error itself. The lookup is advisory and never
    turns a deliverable message into a failure.
    """
    callback_url, callback_terminal_id = _callback_route()
    if callback_url and receiver_id == callback_terminal_id:
        bases = [callback_url]
    elif callback_url:
        bases = [API_BASE_URL, callback_url]
    else:
        bases = [API_BASE_URL]

    for base in bases:
        try:
            response = requests.get(
                f"{base}/terminals/{receiver_id}",
                headers={**_auth_headers_for(base), **elastic_worker_gateway_headers()} or None,
                timeout=_mcp_timeout(),
            )
            if response.status_code == 404:
                continue
            response.raise_for_status()
            row = response.json()
        except (requests.RequestException, ValueError) as exc:
            logger.debug("Receiver provider lookup for %s failed: %s", receiver_id, exc)
            return None
        provider = row.get("provider") if isinstance(row, dict) else None
        return str(provider) if provider else None
    return None


def _send_to_inbox(receiver_id: str, message: str, expect_reply: bool = False) -> Dict[str, Any]:
    """Send message to another terminal's inbox (queued delivery when IDLE).

    Cross-node routing (one-agent-per-pod topology): when this terminal was
    created remotely, the supervisor's terminal lives on ANOTHER node — its row
    does not exist in this node's DB, so a local POST would 404. If the
    receiver is the recorded cross-node supervisor (CAO_CALLBACK_TERMINAL_ID),
    deliver through CAO_CALLBACK_URL. For ordinary remote workers that is the
    supervisor's cao-server; elastic workers use the authenticated broker
    gateway. A local 404 for any other receiver is also retried against the
    callback URL once, so an explicitly quoted supervisor ID still routes.
    Single-node behavior (no callback env) is unchanged.

    Args:
        receiver_id: Target terminal ID
        message: Message content

    Returns:
        The POST's answer: message details plus ``success``, ``delivery`` and
        ``error`` (see ``create_inbox_message_endpoint``).

    Raises:
        ValueError: If CAO_TERMINAL_ID not set
        Exception: If API call fails
    """
    sender_id = _current_terminal_id()
    if not sender_id:
        raise ValueError("CAO_TERMINAL_ID not set - cannot determine sender")

    callback_url, callback_terminal_id = _callback_route()
    base_url = API_BASE_URL
    if callback_url and receiver_id == callback_terminal_id:
        base_url = callback_url

    # The long wait is asked for here, together with the timeout that covers
    # it (_inbox_post_timeout): the route's default is the short wait.
    params = {"sender_id": sender_id, "message": message, "wait_for_outcome": "true"}
    if expect_reply:
        params["expect_reply"] = "true"

    def _inbox_headers(target_base_url: str) -> Optional[Dict[str, str]]:
        # BOTH header sets, and the union is not a compromise between two merge
        # sides -- they are disjoint and independently load-bearing.
        # `_auth_headers_for()` carries the local `Authorization: Bearer` an
        # auth-enabled cao-server rejects every call without (haofeif's P2 on
        # PR #634) -- for the LOCAL node only, since the token is this node's
        # and must not be sent to a callback host; `elastic_worker_gateway_headers()`
        # carries the broker's worker-id/release-token pair an elastic worker's
        # callback hop needs. They share no key, so neither can shadow the
        # other, and an auth-enabled elastic deployment genuinely needs both on
        # the same request. Each is empty when its own feature is off, so the
        # default-off posture is still byte-for-byte `None`.
        return {**_auth_headers_for(target_base_url), **elastic_worker_gateway_headers()} or None

    response = requests.post(
        f"{base_url}/terminals/{receiver_id}/inbox/messages",
        params=params,
        headers=_inbox_headers(base_url),
        timeout=_inbox_post_timeout(),
    )
    if response.status_code == 404 and callback_url and base_url != callback_url:
        # Receiver unknown on this node but a cross-node supervisor is
        # recorded — the caller likely quoted a terminal ID that lives on the
        # supervisor's node. One retry against that node before failing.
        response = requests.post(
            f"{callback_url}/terminals/{receiver_id}/inbox/messages",
            params=params,
            headers=_inbox_headers(callback_url),
            timeout=_inbox_post_timeout(),
        )
    response.raise_for_status()
    data: Dict[str, Any] = response.json()
    return data


def _render_lint_findings(findings: Any) -> str:
    """Render lint findings with severity, rule, source line, and message."""
    if not isinstance(findings, list):
        return ""
    lines = []
    for finding in findings:
        if not isinstance(finding, dict):
            continue
        lines.append(
            f"{finding.get('severity', '?')} {finding.get('rule_id', '?')} "
            f"at line {finding.get('line', '?')}: {finding.get('message', '')}"
        )
    return "; ".join(lines)


def _extract_error_detail(response: requests.Response, fallback: str) -> str:
    """Extract a human-readable error detail from an API response.

    Valid JSON is not necessarily a JSON *object*: a gateway or proxy between the
    agent and cao-server can answer a 502 with ``[]`` or a bare string, both of
    which parse fine and have no ``.get``. Assuming a mapping here turned that
    into an ``AttributeError`` raised out of the error path — so a transport
    fault surfaced as a crash instead of the typed ``success: False`` envelope
    every caller is written against. Check the type before subscripting.

    Structured details carry an approval-refusal message or lint findings.
    Keep accepting string details for callers talking to older servers.
    """
    try:
        payload = response.json()
    except ValueError:
        return fallback

    if not isinstance(payload, dict):
        return fallback

    detail = payload.get("detail")
    if isinstance(detail, dict):
        message = detail.get("message")
        if isinstance(message, str) and message:
            return message
        rendered = _render_lint_findings(detail.get("findings"))
        return rendered or fallback
    if isinstance(detail, str) and detail:
        return detail
    return fallback


# Server-side ready-wait (up to 120s) plus slack, added to the caller's step
# timeout to get the HTTP read budget. Named rather than inlined because the
# resulting budget (timeout + this) is what decides whether the pending/job_id
# branch is reachable at all under a given provider's tools/call deadline -- see
# the Timeout branch in _run_step_and_build_result_sync. No message quotes 180.
_CLIENT_TIMEOUT_HEADROOM = 180


def _run_step_and_build_result_sync(
    payload: Dict[str, Any],
    agent_profile: str,
    provider: Optional[str],
    timeout: int,
    start_time: float,
    base_url: str = API_BASE_URL,
    target_host: Optional[str] = None,
    *,
    response_sink: Optional[Callable[[requests.Response], None]] = None,
    caller_deletes_terminal: bool = False,
) -> HandoffResult:
    """POST ``payload`` to ``/terminals/run-step`` and map the response to a HandoffResult.

    Shared by both of ``_handoff_impl_sync``'s call shapes: the default single-call
    path (``payload`` carries a fresh ``session_name``/``caller_id``/
    ``allowed_tools`` for the server to create the worker with) and the
    early-terminal-id path (``payload`` carries ``reuse_terminal_id`` instead,
    for a terminal ``_handoff_impl_sync`` already created and reported). Response
    interpretation -- timeout vs worker-error vs malformed-200 vs success -- is
    identical either way, so it lives here once rather than twice.

    When ``payload`` carries ``reuse_terminal_id``, an error response's
    ``terminal_id`` falls back to that value: the caller already knows this
    terminal exists, so there is no reason to lose track of it even if a
    legacy plain-string ``detail`` happens not to name it. For the fresh-create
    path ``reuse_terminal_id`` is absent, so this reduces to exactly the prior
    behavior (surface ``tid`` from the error detail, or ``None``).

    ``base_url``/``target_host`` carry ``_handoff_impl_sync``'s cross-node placement
    down to the one POST that this helper owns. They default to the local node,
    so the two callers that never place remotely pass neither and behave exactly
    as before. ``target_host`` is needed here in ADDITION to ``base_url``
    because it is not merely a URL: it selects the connect-timeout shape and it
    is the name quoted back to the operator in the remote-cleanup hints below.

    ``caller_deletes_terminal``: the caller deletes the terminal itself after this
    returns (the early-terminal-id path). The success message then leaves out the
    cleanup nudge, and the caller adds it back if its own delete fails.
    """
    known_terminal_id: Optional[str] = payload.get("reuse_terminal_id")
    # Read off the payload for the same reason ``reuse_terminal_id`` is: the
    # caller owns it, and this helper only needs it to describe what it just
    # POSTed. Present only on the default single-call path (issue #447) --
    # absent on the early-terminal-id path, which already reported a real
    # terminal_id to the caller and so needs no separate discovery key.
    job_id: Optional[str] = payload.get("job_id")
    # Allow the full step time plus the server-side ready-wait (up to 120s)
    # plus headroom; the server enforces the per-step timeout internally.
    #
    # Remote calls use a (connect, read) tuple: without it, a black-holed
    # node would consume the FULL read budget (~timeout+180s) just failing
    # to connect. Local calls keep the plain timeout (localhost connect
    # cannot black-hole meaningfully) so their behavior is unchanged.
    client_timeout = float(timeout) + _CLIENT_TIMEOUT_HEADROOM
    request_timeout: Any = (
        (REMOTE_CONNECT_TIMEOUT, client_timeout) if target_host else client_timeout
    )
    try:
        response = requests.post(
            f"{base_url}/terminals/run-step",
            json=payload,
            headers=_auth_headers_for(base_url) or None,
            timeout=request_timeout,
        )
    except requests.Timeout:
        timeout_msg = f"Handoff timed out after {timeout} seconds"
        if job_id:
            # The transport died, but the step may still be running (or have
            # already finished) server-side. The server persists the result in
            # handoff_results under this job_id BEFORE the terminal is torn
            # down, so it is retrievable (issue #447 / PR #453 review finding 3 --
            # naming the tool, not a bare "GET /handoff-results/{job_id}",
            # because the supervisor LLM has no base URL and no token to build
            # that request itself).
            #
            # THIS BRANCH IS NOT FULL COVERAGE, and the row outliving the
            # transport is not the same as this message reaching anyone. The HTTP
            # read budget set above is timeout + _CLIENT_TIMEOUT_HEADROOM (default
            # 600 + 180 = 780s), while several providers cap a single
            # tools/call at ~600s (Codex, Kimi, MiniMax). For an MCP-supervisor
            # caller on those providers the PROVIDER deadline usually fires
            # first, so ``requests.Timeout`` is never raised here and this
            # pending/job_id result is never returned -- the supervisor sees its
            # own tool-call timeout with no job_id in hand. Closing that gap
            # (surfacing the job_id before the call can be pre-empted) is
            # tracked separately in #715; it is NOT fixed here.
            # ``target_host`` is quoted here when set because the row lives in
            # THAT node's database (PR #453 review, haofeif): the retrieval tool
            # defaults to the supervisor's own node, so a remote job retrieved
            # without it answers a false not-found.
            retrieval_args = f"job_id={job_id}"
            if target_host:
                retrieval_args += f", target_host='{target_host}'"
            timeout_msg += (
                f". The job may still be running server-side; retrieve the "
                f"result with the get_handoff_result tool, {retrieval_args}"
            )
        if target_host and not known_terminal_id:
            # Client-side timeout on a fresh remote create: the step may still
            # be running and its terminal id is unknown here, so it cannot be
            # auto-cleaned. On a CAO_MAX_TERMINALS=1 worker that terminal
            # occupies the pod's only slot — hand the operator the manual route.
            timeout_msg += (
                f". A worker terminal may remain on {target_host}; inspect "
                f"GET {base_url}/sessions and free the slot with "
                f"delete_terminal(<id>, target_host='{target_host}')."
            )
        return HandoffResult(
            success=False,
            pending=True if job_id else None,
            job_id=job_id,
            message=timeout_msg,
            output=None,
            terminal_id=known_terminal_id,
        )

    if response.status_code != 200:
        # Map the boundary's HTTPException back into a HandoffResult. The
        # run-step endpoint returns a STRUCTURED detail object
        # ({message, kind, terminal_id}) so we read terminal_id and the
        # failure kind as fields rather than scraping the message.
        kind, structured_detail, tid, rule = _parse_run_step_error(
            response,
            scrape_terminal_id=not (
                payload.get("claim_id") is not None and 400 <= response.status_code < 500
            ),
        )
        # worker RAN LONG (timeout) vs CRASHED (terminal reached ERROR) must
        # be reported distinctly so a 5s crash is not mislabeled as an
        # N-second timeout. The structured `kind` is authoritative; the
        # status code is only the fallback when an older server omits it
        # (504 -> timeout, 502 -> error).
        # Only a worker that errored or ran long is named with its job and its
        # teardown outcome. Every other failure path either tears the worker down
        # server-side or has no worker, so this branch makes no claim about it.
        worker_outcome = False
        if kind == "ephemeral_policy":
            msg = _bounded_launch_message(
                structured_detail, f"ephemeral launch failed ({response.status_code})"
            )
        # Generic text is only for failures before any worker is known; a launched
        # worker's timeout, error or extraction failure keeps its handoff result.
        elif (
            payload.get("claim_id") is not None
            and kind not in ("error", "timeout")
            and response.status_code not in (502, 504)
            and (tid is None or 400 <= response.status_code < 500)
        ):
            msg = _claim_launch_error_message(response)
            rule = "unexpected_failure"
            # Structured worker ids survive on every status; only scraped 4xx
            # ids (e.g. an unallocated git worktree terminal) are dropped above.
            # A retained 424 can also name its worker at the top level.
            if response.status_code == 424:
                tid = tid or _retained_terminal_id(response)
        elif kind == "error" or (kind is None and response.status_code == 502):
            msg = f"Handoff failed: worker errored ({structured_detail})"
            worker_outcome = True
        elif kind == "timeout" or (kind is None and response.status_code == 504):
            msg = f"Handoff timed out after {timeout} seconds"
            worker_outcome = True
        else:
            msg = f"Handoff failed: {structured_detail}"
        resolved_tid = tid or known_terminal_id
        remote_cleaned = False
        if target_host and resolved_tid:
            # A failed/timed-out step leaves its terminal ALIVE server-side
            # (run_agent_step only tears down on success). Locally the
            # supervisor can delete_terminal it; remotely that terminal
            # occupies a max=1 worker pod's ONLY slot and the local delete
            # cannot reach it — so clean it up here, best-effort. Done before the
            # message is built, because a successful cleanup means the worker WAS
            # torn down, and the teardown sentence must say so.
            remote_cleaned = _cleanup_remote_terminal(base_url, resolved_tid)
        job_id_for_result: Optional[str] = None
        if worker_outcome:
            job_id_for_result = job_id
            job_suffix = f" (job {job_id})" if job_id else ""
            msg += job_suffix + _teardown_sentence(resolved_tid, torn_down=remote_cleaned)
        if target_host and resolved_tid:
            if remote_cleaned:
                msg += f" (remote terminal {resolved_tid} on {target_host} cleaned up)"
            else:
                # After the teardown sentence the period is already there; without it,
                # the note starts with ". " as it always did.
                lead = " " if worker_outcome else ". "
                msg += (
                    f"{lead}Cleanup of remote terminal {resolved_tid} failed — it still "
                    f"occupies a slot on {target_host}; terminal {resolved_tid} lives "
                    f"on {target_host}; DELETE {base_url}/terminals/{resolved_tid} "
                    f"(or delete_terminal('{resolved_tid}', target_host='{target_host}'))."
                )
        return HandoffResult(
            success=False,
            message=msg,
            rule=rule,
            output=None,
            terminal_id=resolved_tid,
            job_id=job_id_for_result,
            pending=None,
        )

    if response_sink is not None:
        response_sink(response)
    data = response.json()
    terminal_id = data.get("terminal_id", known_terminal_id)
    # A 200 must carry last_message; surface a malformed body as a failure
    # rather than silently returning success-with-None.
    if "last_message" not in data:
        return HandoffResult(
            success=False,
            message="Handoff failed: malformed run-step response (no last_message)",
            output=None,
            terminal_id=terminal_id,
        )
    output = data["last_message"]

    execution_time = time.time() - start_time
    placement = f" on node {target_host}" if target_host else ""
    # A missing field (an older server) reads as not torn down: the conservative wording.
    torn_down = data.get("torn_down") is True
    # Suppressed when the worker was torn down. The early-terminal-id caller deletes its
    # own terminal after this returns, so it adds the nudge itself if that delete fails.
    nudge = "" if (torn_down or caller_deletes_terminal) else _get_cleanup_nudge()
    return HandoffResult(
        success=True,
        # None for a provider "auto" claim: the provider that ran is in GET /terminals/<id>.
        message=f"Successfully handed off to {agent_profile}"
        + (f" ({provider})" if provider else "")
        + f"{placement} in {execution_time:.2f}s"
        + _teardown_or_keep_sentence(terminal_id, data, torn_down)
        + nudge,
        output=output,
        memory_briefing=data.get("memory_briefing"),
        memory_written=data.get("memory_written"),
        memory_receipt_error=data.get("memory_receipt_error"),
        terminal_id=terminal_id,
    )


async def _run_step_and_build_result(
    payload: Dict[str, Any],
    agent_profile: str,
    provider: Optional[str],
    timeout: int,
    start_time: float,
    base_url: str = API_BASE_URL,
    target_host: Optional[str] = None,
    *,
    response_sink: Optional[Callable[[requests.Response], None]] = None,
    caller_deletes_terminal: bool = False,
) -> HandoffResult:
    """``_run_step_and_build_result_sync`` off the event loop (issue #1898).

    Retained for the handoff durability/equivalence tests, which drive this
    wrapper to pin the ``requests.Timeout`` to ``job_id`` behaviour unchanged;
    production callers use ``_run_step_and_build_result_sync`` directly (the
    MCP handoff tool hops the whole ``_handoff_impl_sync`` body on the
    long-call pool, the CLI calls it on the main thread).

    The sync body holds the ``requests.post`` to ``/terminals/run-step`` for up
    to ``timeout + _CLIENT_TIMEOUT_HEADROOM`` (780 s by default), plus the
    remote-cleanup DELETE on its failure paths. Running the whole body in one
    thread hop keeps every ``except`` branch and returned ``HandoffResult`` --
    including the ``requests.Timeout`` to ``job_id`` recovery path -- exactly
    as the sync code builds it, while the loop stays free to serve other tool
    calls from the same agent.
    """
    return await asyncio.to_thread(
        _run_step_and_build_result_sync,
        payload,
        agent_profile,
        provider,
        timeout,
        start_time,
        base_url=base_url,
        target_host=target_host,
        response_sink=response_sink,
        caller_deletes_terminal=caller_deletes_terminal,
    )


def _format_kept_until(value: Any) -> str:
    """A keep-window end from the API (ISO 8601) as ``YYYY-MM-DD HH:MM UTC``."""
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return str(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _kept_sentence(terminal_id: Optional[str], kept_until: Any, note: Any) -> str:
    """The sentence a KEPT worker gets in place of the #1203 teardown sentence (#1225)."""
    sentence = f". Worker terminal {terminal_id} was kept until {_format_kept_until(kept_until)}."
    if isinstance(note, str) and note:
        sentence += f" {note}"
    return sentence + (
        f" Read its last answer with `cao agent result {terminal_id}`, "
        "or open its pane to see what it did."
    )


def _teardown_or_keep_sentence(
    terminal_id: Optional[str], data: Dict[str, Any], torn_down: bool
) -> str:
    """What happened to a handoff's worker: torn down, not torn down, or kept (#1225).

    The #1203 teardown sentence, unchanged, on every path but one: a worker the
    server KEPT (``kept_until`` set) says "kept until ..." in its place. A keep can
    never hide a delete that happened -- ``torn_down`` wins if both were ever set.
    A worker the setting did not keep (the cap, a busy session) gets the teardown
    sentence and then the server's reason. With the setting off the server sends no
    keep fields, so this is exactly the #1203 sentence.
    """
    note = data.get("keep_note")
    note = note if isinstance(note, str) and note else ""
    if data.get("kept_until") and not torn_down:
        return _kept_sentence(terminal_id, data["kept_until"], note)
    sentence = _teardown_sentence(terminal_id, torn_down)
    if note:
        sentence += f" {note}" if sentence else f". {note}"
    return sentence


# Implementation functions


class _HandoffCreateUnresolved(Exception):
    """The create ended without telling the caller whether a worker exists.

    Raised when the bounded attempts all time out, or when an attempt that
    follows a timeout gets an HTTP error or claim refusal other than a failed
    original create (424). Other transport errors propagate unchanged.
    In both cases an earlier attempt may have committed a worker under the same
    key, so the caller looks its identity up before reporting the failure. The
    original error is the ``__cause__``.
    """


class _HandoffCreateFailed(RuntimeError):
    """A replay found the original create failed (HTTP 424), with its cause.

    ``terminal_id`` names the failed terminal when cao-server retained its row
    for a deferred provider cleanup, so the caller can report it for deletion
    (issue #943).
    """

    def __init__(self, message: str, terminal_id: Optional[str] = None):
        super().__init__(message)
        self.terminal_id = terminal_id


def _retained_terminal_id(response: Optional[requests.Response]) -> Optional[str]:
    """Return the ``terminal_id`` a 424 names for a retained failed terminal."""
    if response is None:
        return None
    try:
        terminal_id = response.json().get("terminal_id")
    except (AttributeError, ValueError):
        return None
    return terminal_id if isinstance(terminal_id, str) and terminal_id else None


def _http_error_detail(exc: requests.exceptions.HTTPError) -> str:
    """Return the ``detail`` cao-server sent with an error response, if any."""
    if exc.response is None:
        return str(exc)
    try:
        detail = exc.response.json().get("detail")
    except (AttributeError, ValueError):
        detail = None
    return detail if isinstance(detail, str) and detail else str(exc)


def _create_handoff_terminal(
    agent_profile: str,
    working_directory: Optional[str],
    *,
    engine: Optional[str],
    model: Optional[str],
    use_worktree: bool,
    idempotency_key: str,
    description: Optional[str] = None,
    display_name: Optional[str] = None,
    claim: Optional[EphemeralClaim] = None,
    delegation_message: Optional[str] = None,
    delegation_kind: Optional[str] = None,
    response_sink: Optional[Callable[[requests.Response], None]] = None,
    memory_pack: Optional[Dict[str, Any]] = None,
) -> Tuple[str, str]:
    """Synchronously create handoff's worker, retrying a client timeout.

    Every attempt carries the SAME idempotency key and the full
    ``synchronous_create_timeout`` budget (review on PR #773). Only a timeout is
    retried. Whether or not the timed-out attempt reached cao-server, the next
    one is safe: a replay is held server-side until the original
    provider.initialize() settles, and an attempt that never arrived is simply
    performed.

    A replay of a create whose initialization FAILED comes back as HTTP 424
    with the cause. That is the original failure, so it is raised with that
    cause and never retried: retrying would start a second worker for a key
    whose first one already failed. Any other HTTP error or claim refusal
    after a timeout is not retried either; it raises
    ``_HandoffCreateUnresolved`` so the caller can still look up a worker an
    earlier attempt may have committed.
    """
    claim_kwargs: Dict[str, Any] = {"claim": claim} if claim is not None else {}
    saw_timeout = False
    for attempt in range(1, _HANDOFF_CREATE_ATTEMPTS + 1):
        try:
            return _create_terminal(
                agent_profile,
                working_directory,
                engine=engine,
                model=model,
                use_worktree=use_worktree,
                create_timeout=synchronous_create_timeout(agent_profile),
                idempotency_key=idempotency_key,
                description=description,
                display_name=display_name,
                delegation_message=delegation_message,
                delegation_kind=delegation_kind,
                response_sink=response_sink,
                memory_pack=memory_pack,
                **claim_kwargs,
            )
        except requests.exceptions.Timeout as exc:
            saw_timeout = True
            if attempt == _HANDOFF_CREATE_ATTEMPTS:
                raise _HandoffCreateUnresolved(str(exc)) from exc
            logger.warning(
                "handoff: create attempt %d/%d timed out; retrying with the same "
                "idempotency key",
                attempt,
                _HANDOFF_CREATE_ATTEMPTS,
            )
        except requests.exceptions.HTTPError as exc:
            status_code = exc.response.status_code if exc.response is not None else None
            if status_code == 424:
                raise _HandoffCreateFailed(
                    _http_error_detail(exc), _retained_terminal_id(exc.response)
                ) from exc
            if saw_timeout:
                raise _HandoffCreateUnresolved(str(exc)) from exc
            raise
        except _ClaimRefused as exc:
            # With a claim, _create_terminal reports every 4xx/5xx as a refusal,
            # so the 424 and other-error branches above never see it (review on
            # PR #773). A 424 is the failed original, as without a claim: raise
            # it and do not look anything up. After a timeout, any other refusal
            # may hide a worker an earlier attempt committed: let the caller
            # look it up. With nothing committed the caller re-raises this
            # refusal, so its rule and message stay.
            if saw_timeout and exc.status_code != 424:
                raise _HandoffCreateUnresolved(str(exc)) from exc
            raise
    raise AssertionError("unreachable")  # the loop always returns or raises


def _lookup_committed_handoff_terminal(
    agent_profile: str,
    working_directory: Optional[str],
    *,
    engine: Optional[str],
    model: Optional[str],
    use_worktree: bool,
    idempotency_key: str,
    memory_pack: Optional[Dict[str, Any]] = None,
    description: Optional[str] = None,
    display_name: Optional[str] = None,
    claim: Optional[EphemeralClaim] = None,
) -> Optional[str]:
    """Return the terminal_id cao-server committed for this key, if any.

    Used only after ``_create_handoff_terminal`` has exhausted its bounded
    attempts (review on PR #773). Every one of those attempts may have been a
    replay held behind a provider initialization that simply outlasted them
    (a profile's ``provider_init_timeout`` is not capped by the retry
    ceiling), in which case the worker exists and will finish starting, but
    no response ever carried its id. This is the ``lookup_only`` form of the
    same keyed request: it does not wait and cannot allocate, so it recovers
    the identity of committed work without starting any. ``None`` means there
    is nothing to recover (or the lookup itself failed), and the caller
    reports the original timeout unchanged.
    """
    claim_kwargs: Dict[str, Any] = {"claim": claim} if claim is not None else {}
    try:
        terminal_id, _provider = _create_terminal(
            agent_profile,
            working_directory,
            engine=engine,
            model=model,
            use_worktree=use_worktree,
            # A lookup answers without waiting for init, but it is still a
            # create request to the server, so it carries the same derived
            # budget as every other one (issue #710).
            create_timeout=synchronous_create_timeout(agent_profile),
            idempotency_key=idempotency_key,
            lookup_only=True,
            memory_pack=memory_pack,
            description=description,
            display_name=display_name,
            **claim_kwargs,
        )
    except Exception as exc:  # noqa: BLE001 -- best-effort recovery of an id
        logger.info("handoff: no committed terminal recovered after create timeout: %s", exc)
        return None
    return terminal_id


def _notify_terminal_id(on_terminal_id: Optional[Callable[[str], None]], terminal_id: str) -> None:
    """Report a terminal_id to the caller's callback without letting it break the handoff."""
    if on_terminal_id is None:
        return
    try:
        on_terminal_id(terminal_id)
    except Exception as exc:  # noqa: BLE001 -- a UI callback must never break the handoff
        logger.warning(
            "handoff: on_terminal_id callback failed for terminal %s: %s", terminal_id, exc
        )


def _handoff_impl_sync(
    agent_profile: str,
    message: str,
    timeout: int = 600,
    working_directory: Optional[str] = None,
    engine: Optional[str] = None,
    model: Optional[str] = None,
    use_worktree: bool = False,
    on_terminal_id: Optional[Callable[[str], None]] = None,
    wait: bool = True,
    idempotency_key: Optional[str] = None,
    target_host: Optional[str] = None,
    description: Optional[str] = None,
    display_name: Optional[str] = None,
    memory: Optional[Dict[str, Any]] = None,
) -> HandoffResult:
    """Implementation of handoff logic.

    Single-seam refactor (issue #312, N0). This is an HTTP client; it MUST NOT
    import services/clients. Its former six granular round-trips (create ->
    poll-ready -> input -> poll-complete -> output -> exit/delete) are
    collapsed into ONE call to the combined server-side ``POST
    /terminals/run-step`` endpoint, whose handler runs the shared
    ``run_agent_step`` substrate. Observable behavior is preserved (BR-8): same
    HandoffResult shape + success/failure semantics, same codex CAO_TERMINAL_ID
    fast-fail, same timeout contract, terminal auto-torn-down on success.

    Codex prompt-shaping (the [CAO Handoff] banner) stays CALLER-SIDE here: it
    depends on the CALLING PROCESS's ``CAO_TERMINAL_ID`` env var (the MCP
    subprocess, or a ``cao agent handoff`` shell), which the cao-server process
    does not have. We shape the prompt before the single call and pass the
    already-shaped text to the substrate, which sends it verbatim. This is the
    one behavior-equivalence risk flagged in the plan; keeping the shaping
    caller-side is the choice that preserves the exact existing codex banner
    regardless of which entry point (MCP tool or CLI command) calls this.

    ``on_terminal_id`` / ``wait`` (review on PR #634, issue #616): the MCP
    ``handoff`` tool calls this with neither set, taking the single-call path
    below exactly as written above -- BEHAVIOR UNCHANGED, still BR-8.
    ``cao agent handoff`` passes ``on_terminal_id`` so an operator who kills a
    blocking handoff has a real terminal_id to recover with (``cao agent
    status``/``result``/``cancel``) instead of blind-retrying into a second
    worker, and ``wait=False`` (``--no-wait``) to return immediately after
    creation without waiting, extracting, or tearing down at all.

    ``idempotency_key``: NO CALLER PASSES THIS TODAY, deliberately. It is
    forwarded to ``_create_terminal``'s early-terminal-id create call, which
    forwards it to the server; the server persists
    ``(idempotency_key -> terminal_id)`` atomically with the terminal row (see
    ``terminal_service.create_terminal``'s docstring), so a caller supplying the
    SAME key on a retry gets back the terminal the first, already-committed
    attempt created rather than a second worker.

    That deduplicates terminal CREATION only. It does NOT deduplicate the
    submission: the message is delivered after the worker exists, and nothing
    records whether that delivery happened, so a retry can neither safely skip
    the send (which would silently drop the task) nor safely repeat it (which
    would run it twice). A ``cao agent handoff --idempotency-key`` flag briefly
    existed here and was REMOVED for exactly that reason (review on PR #634):
    a user-facing retry-safety contract that only half holds is worse than none,
    and #616's "killing the CLI process does not lose the job or its result"
    needs the durable run record, not this key alone.

    The parameter and its tests stay because #715 builds the run record on top
    of this substrate and will re-expose the key once a retry can resolve to an
    existing RUN. Unreachable, not dead -- do not delete it as unused.

    ``target_host`` (one-agent-per-pod topology): when set, the single
    run-step call goes to THAT node's cao-server instead of the local one, so
    the worker terminal (and its fresh session) is created on the remote node.
    The provider is resolved from the remote node's own profile store —
    failing FAST if the node is unreachable (never guess a provider and then
    post work to a dead node) — no ``session_name``/``caller_id`` is sent
    (the supervisor's session and terminal row exist only on the supervisor's
    node, and handoff is blocking — the result returns in this HTTP response,
    no callback needed), and ``working_directory`` is interpreted on the
    remote filesystem. ``use_worktree`` is rejected together with
    ``target_host`` (same rule as assign — see the target_host field
    description). A failed/timed-out remote step leaves its terminal alive
    server-side, which on a CAO_MAX_TERMINALS=1 worker pod occupies the pod's
    only slot — so remote failures trigger a best-effort DELETE of that
    terminal here, and the failure message carries the manual cleanup route
    when even that fails. Omitting ``target_host`` preserves local behavior
    byte-for-byte.

    ``target_host`` is ALSO rejected together with the three CLI-only inputs
    above (``on_terminal_id``, ``wait=False``, ``idempotency_key``), and that
    combination is refused rather than made to work because the two features
    were built against different code paths and silently mixing them targets
    the WRONG NODE. Those inputs route through ``_create_terminal`` and
    ``_send_direct_input_handoff``, both of which post to ``API_BASE_URL``
    unconditionally: a remote handoff carrying them would create the worker
    locally and then drive it remotely (or the reverse), which no caller could
    detect from a success return. Rejecting is the same call upstream already
    made for ``use_worktree`` for the same reason. Separately, the idempotency
    mapping is per-node local state (``idempotency_keys`` is a node-local
    table), so a keyed retry that lands on a different ``target_host`` could
    not dedupe even if the plumbing were threaded.
    """
    if memory is not None:
        from cli_agent_orchestrator.services.memory_briefing import check_memory_pack

        try:
            memory = check_memory_pack(memory, target_host=target_host)
        except ValueError as exc:
            return HandoffResult(success=False, message=str(exc), job_id=None, pending=None)
    refusal = _remote_ephemeral_refusal(agent_profile, target_host)
    if refusal:
        return HandoffResult(
            success=False,
            message=refusal,
            output=None,
            terminal_id=None,
            job_id=None,
            pending=False,
        )

    start_time = time.time()
    terminal_id: Optional[str] = None

    # Same rule as assign (kept symmetric on purpose): remote worktree
    # provisioning is not supported — the remote pod's default workspace is
    # not a git checkout, so use_worktree would only fail later and wedge the
    # worker's slot. Reject the combination up front.
    if target_host and use_worktree:
        return HandoffResult(
            success=False,
            message=(
                "Handoff failed: use_worktree is not supported together with "
                "target_host (remote nodes have no shared git checkout to "
                "provision a worktree from). Omit one of the two."
            ),
            output=None,
            terminal_id=None,
        )

    # See the docstring: these three drive the pre-create path, which is
    # API_BASE_URL-only. Refuse rather than half-honor the placement.
    #
    # `idempotency_key` is included even though no CLI flag reaches it today
    # (that flag was removed -- see the parameter's own docstring note): the
    # parameter is still live for #715 to re-expose, and the guard has to be
    # correct when it is, not retrofitted then.
    if target_host and (on_terminal_id is not None or not wait or idempotency_key):
        return HandoffResult(
            success=False,
            message=(
                "Handoff failed: target_host is not supported together with "
                "--no-wait or a request idempotency key (those paths create and "
                "drive the worker through this node's own API, so a remote "
                "placement would silently target the wrong node; the idempotency "
                "mapping is node-local too). Omit target_host, or drop the other "
                "option and use the default blocking handoff."
            ),
            output=None,
            terminal_id=None,
        )

    notes: list[str] = []
    claim: Optional[EphemeralClaim] = None
    try:
        claim = _claim_ephemeral(
            agent_profile,
            model,
            idempotency_key if on_terminal_id is not None or not wait else None,
        )
        if target_host:
            # Remote placement: the worker runs on target_host's node in a
            # fresh session there. The supervisor's session/caller_id/allowed
            # -tools context is local-node state and is deliberately NOT sent
            # (the remote DB has no row for the supervisor's terminal); the
            # provider comes from the remote node's own profile store.
            base_url = _resolve_target_base_url(target_host)
            # The one piece of supervisor state that DOES travel: its recorded
            # delegation ceiling, so the remote node bounds the worker by it.
            # Refuses (fail closed) when the target cannot evaluate it.
            _require_remote_delegation_ceiling(base_url, target_host)
            ctx = HandoffContext(
                provider=_resolve_remote_provider(base_url, agent_profile),
                session_name=None,
                caller_id=None,
                allowed_tools=None,
                caller_ceiling=_own_delegation_ceiling(),
            )
        else:
            # Resolve the supervisor context WITHOUT creating a terminal, so the
            # codex fast-fail (which needs CAO_TERMINAL_ID) can run before any
            # terminal exists, on every path below.
            base_url = API_BASE_URL
            ctx = (
                _resolve_handoff_provider(agent_profile, claim=claim)
                if claim is not None
                else _resolve_handoff_provider(agent_profile)
            )
        provider = ctx.provider

        # Fail fast for codex: its handoff banner requires CAO_TERMINAL_ID. We
        # check before any terminal is created (no terminal_id to surface yet).
        if provider == "codex" and not _current_terminal_id():
            return HandoffResult(
                success=False,
                message=(
                    "Handoff failed: CAO_TERMINAL_ID not set - cannot identify the "
                    "supervisor terminal for the handoff context. Run handoff from "
                    "inside a CAO terminal."
                ),
                output=None,
                terminal_id=None,
            )

        if on_terminal_id is None and wait:
            # Default path: ONE combined call -- create -> ready-wait -> input ->
            # complete-wait -> extract -> teardown, all server-side via
            # run_agent_step. session_name places the worker in the supervisor's
            # session; caller_id/allowed_tools preserve #284 callback routing
            # and tool inheritance. Byte-for-byte the original single-seam
            # behavior (BR-8) -- this is what the MCP tool always takes.
            # #1099 (provisional): a provider "auto" claim may run on any CLI in its set, so
            # it always gets the blocking-handoff banner, which is correct for any of them.
            auto = claim is not None and claim.provider_auto
            shaped_message = _shape_handoff_message(
                ProviderType.CODEX.value if auto else provider, message
            )
            # Minted HERE, before the POST, so the key exists on the client even
            # if the response never arrives (issue #447). The server records the
            # result under it; client-side generation is what makes it available
            # to the Timeout branch in ``_run_step_and_build_result_sync``. This does
            # NOT deduplicate execution -- a retry with the same job_id would
            # still run a second step. Only the default single-call path needs
            # it: the early-terminal-id path already hands back a real
            # terminal_id, which is its own discovery handle.
            job_id = uuid.uuid4().hex
            payload: Dict[str, Any] = {
                "provider": provider,
                "agent": agent_profile,
                "prompt": shaped_message,
                "teardown": True,
                "timeout": float(timeout),
                "use_worktree": use_worktree,
                "job_id": job_id,
                "description": normalize_description(description, truncate=True),
                "display_name": normalize_display_name(display_name, truncate=True),
            }
            if memory is not None:
                payload["memory_pack"] = memory
            if message:
                payload["orchestration_type"] = "handoff"
                payload["delegation_message"] = message
            if ctx.session_name:
                payload["session_name"] = ctx.session_name
            if ctx.caller_id:
                payload["caller_id"] = ctx.caller_id
            if ctx.claim_id is not None:
                payload["claim_id"] = ctx.claim_id
            if ctx.allowed_tools or ctx.claim_id is not None:
                payload["allowed_tools"] = ctx.allowed_tools
            if ctx.caller_ceiling is not None:
                payload["caller_ceiling"] = ctx.caller_ceiling
            if working_directory:
                payload["working_directory"] = working_directory
            if provider == ProviderType.KIRO_CLI.value and engine is not None:
                payload["engine"] = engine
            if model and model.strip():
                payload["model"] = model
            result = _run_step_and_build_result_sync(
                payload,
                agent_profile,
                None if auto else provider,
                timeout,
                start_time,
                base_url=base_url,
                target_host=target_host,
                response_sink=_decision_response_sink(notes),
            )
            if result.success:
                result.message = _append_decision_note(result.message, notes)
            return result

        # Early-terminal-id path: create SYNCHRONOUSLY first (waits out
        # provider-ready server-side, same wait the default path's own create
        # phase does) so terminal_id is REAL and ready by the time we report
        # it -- a terminal_id from a deferred (still-initializing) create would
        # race run_agent_step's reuse_terminal_id branch, which skips its
        # readiness wait entirely on the assumption the reused terminal is
        # already settled. _create_terminal resolves the same session/
        # caller_id/allowed_tools inheritance _resolve_handoff_provider already
        # computed into ``ctx`` (it does so independently via its own metadata
        # GET); reassigning ``provider`` to its return value uses whatever it
        # actually persisted on the terminal as the source of truth for the
        # reuse call below, rather than assuming the two resolutions agree.
        # This create is SYNCHRONOUS (no defer_init), so cao-server does not
        # answer until ``provider.initialize()`` returns; the client budget has
        # to be derived from the ``provider_init_timeout`` the server is itself
        # waiting out, not written down a second time (issue #710). It used to
        # be a flat 150s (#634), which was below a successful Claude init at
        # 3T=180s, let alone Kimi's 300s or Antigravity's 370s.
        claim_kwargs: Dict[str, Any] = {"claim": claim} if claim is not None else {}
        # A key is synthesized here even when the caller passed none (true of
        # every caller today -- see this function's idempotency_key docstring
        # note): it is used ONLY as this create call's own retry-safety net
        # below, never forwarded past this function, so it carries none of
        # the cross-call submission-dedup risk that note describes.
        create_key = idempotency_key or uuid.uuid4().hex
        try:
            terminal_id, provider = _create_handoff_terminal(
                agent_profile,
                working_directory,
                engine=engine,
                model=model,
                use_worktree=use_worktree,
                idempotency_key=create_key,
                description=description,
                display_name=display_name,
                delegation_message=message,
                delegation_kind="handoff",
                response_sink=_decision_response_sink(notes),
                memory_pack=memory,
                **claim_kwargs,
            )
        except _HandoffCreateUnresolved as unresolved:
            # The create ended without an answer. That says nothing about
            # whether a worker was committed, and readiness is a separate
            # question from identity: recover the id if there is one, report it,
            # and send NOTHING to a terminal that is not known to be ready.
            terminal_id = _lookup_committed_handoff_terminal(
                agent_profile,
                working_directory,
                engine=engine,
                model=model,
                use_worktree=use_worktree,
                idempotency_key=create_key,
                memory_pack=memory,
                description=description,
                display_name=display_name,
                **claim_kwargs,
            )
            if terminal_id is None:
                # Nothing is committed for this key: report the error that ended
                # the create (the last attempt's), as before this lookup.
                raise unresolved.__cause__ or unresolved
            _notify_terminal_id(on_terminal_id, terminal_id)
            return HandoffResult(
                success=False,
                message=(
                    f"Handoff failed: worker terminal {terminal_id} was created, but "
                    f"the create call did not complete ({unresolved}), so no task was "
                    "sent to it. It may still become ready; inspect or delete it using "
                    "this terminal_id."
                ),
                output=None,
                terminal_id=terminal_id,
                job_id=None,
                pending=None,
            )
        _notify_terminal_id(on_terminal_id, terminal_id)

        if not wait:
            # --no-wait: send the prompt and return immediately. The terminal
            # is left running (no teardown) -- the operator owns its lifecycle
            # from here via status/result/cancel, mirroring assign's contract.
            _send_direct_input_handoff(terminal_id, provider, message)
            return HandoffResult(
                success=True,
                message=_append_decision_note(
                    (
                        f"Handed off to {agent_profile} ({provider}); not waiting for completion "
                        f"(--no-wait). Check on it with `cao agent status {terminal_id}`, read its "
                        f"result with `cao agent result {terminal_id}`, or free it with "
                        f"`cao agent cancel --delete {terminal_id}`."
                    ),
                    notes,
                ),
                output=None,
                terminal_id=terminal_id,
            )

        # Waiting, but the terminal already exists (on_terminal_id was given):
        # drive it to completion via reuse_terminal_id instead of a fresh
        # create. working_directory/model/use_worktree/session_name/caller_id/
        # allowed_tools are all "ignored when reusing" per run_agent_step's own
        # contract (already applied at create time above); engine is NOT
        # ignored -- it is validated against what got persisted, so it is
        # still forwarded here to match. Forwarded under the same Kiro-only
        # guard as the create path below, for exactly that reason: engine is a
        # Kiro-only concept and the create path only ever persists it for
        # kiro_cli, so sending it for any other provider could only ever
        # mismatch what is stored.
        shaped_message = _shape_handoff_message(provider, message)
        payload = {
            "provider": provider,
            "agent": agent_profile,
            "prompt": shaped_message,
            "reuse_terminal_id": terminal_id,
            # False is the honest value here, not just the safe one:
            # run_agent_step's own teardown call is gated on
            # `teardown and created_here`, and created_here is False for ANY
            # reuse_terminal_id call -- the server literally cannot act on
            # this field once we're reusing, regardless of what we send.
            # Tearing down is therefore this function's own job on success,
            # below (review on commit 3952889 -- the prior version
            # sent True here and never tore anything down, leaking a
            # terminal on every successful wait=True handoff).
            "teardown": False,
            "timeout": float(timeout),
        }
        if provider == ProviderType.KIRO_CLI.value and engine is not None:
            payload["engine"] = engine
        result = _run_step_and_build_result_sync(
            payload,
            agent_profile,
            provider,
            timeout,
            start_time,
            caller_deletes_terminal=True,
        )
        if result.success:
            if memory is not None:
                try:
                    result.memory_briefing = _get_briefing_record(terminal_id)
                except Exception:
                    logger.warning("Handoff briefing read unavailable for terminal %s", terminal_id)
            # Best-effort, mirroring run_agent_step's own teardown philosophy
            # (services/agent_step.py: "never let cleanup mask" a settled
            # step): a cleanup failure must not turn this already-successful
            # handoff into a reported failure. Only on success -- a failed,
            # errored, or timed-out wait leaves the terminal alive on purpose,
            # so the operator can inspect/recover it via status/result/cancel,
            # which is the entire point of surfacing terminal_id early.
            # keep_if_enabled: under terminal.keep_finished (#1225) the server keeps
            # a child worker (one started from inside an agent's pane) instead of
            # deleting it; a worker started from an operator shell has no caller and
            # is deleted as before. A kept answer is a success that deleted nothing,
            # so it never counts as torn down.
            cleanup = _delete_terminal_impl(terminal_id, check_binding=False, keep_if_enabled=True)
            kept = cleanup.get("kept") is True
            torn_down = bool(cleanup.get("success")) and not kept
            if not cleanup.get("success"):
                logger.warning(
                    "handoff: post-success teardown of terminal %s failed: %s",
                    terminal_id,
                    cleanup.get("message"),
                )
            # The step result said "not torn down" because the server was told
            # teardown=False. Replace that with what this delete actually did: a
            # teardown, a keep (#1225, "kept until ..."), or neither.
            if kept:
                replacement = _kept_sentence(
                    terminal_id, cleanup.get("kept_until"), cleanup.get("keep_note")
                )
            else:
                replacement = _teardown_sentence(terminal_id, torn_down=torn_down)
                if cleanup.get("keep_note"):
                    replacement += f" {cleanup['keep_note']}"
            message = result.message.replace(
                _teardown_sentence(terminal_id, torn_down=False), replacement
            )
            if not torn_down:
                # The terminal is still there, so the cleanup nudge still applies.
                message += _get_cleanup_nudge()
            result.message = message
        if result.success:
            result.message = _append_decision_note(result.message, notes)
        return result

    except _ClaimRefused as exc:
        return HandoffResult(
            success=False,
            rule=exc.rule,
            message=str(exc),
            terminal_id=terminal_id or exc.terminal_id,
            output=None,
            job_id=None,
            pending=None,
        )

    except _HandoffCreateFailed as e:
        # The original create failed. Its terminal is named only when its row
        # was retained for a deferred provider cleanup (issue #943).
        return HandoffResult(
            success=False,
            message=f"Handoff failed: {str(e)}",
            output=None,
            terminal_id=e.terminal_id,
            job_id=None,
            pending=None,
        )

    except Exception as e:
        if claim is not None and terminal_id is None:
            logger.warning("ephemeral launch failed after claim: %s", type(e).__name__)
            return HandoffResult(
                success=False,
                rule="unexpected_failure",
                message="ephemeral launch failed",
                output=None,
                terminal_id=None,
                job_id=None,
                pending=None,
            )
        # Surface terminal_id when known. With the single-call design the server
        # owns the terminal lifecycle, so on a client-side failure (e.g. the
        # provider resolution) there is usually no terminal to surface.
        return HandoffResult(
            success=False, message=f"Handoff failed: {str(e)}", output=None, terminal_id=terminal_id
        )


async def _handoff_impl(
    agent_profile: str,
    message: str,
    timeout: int = 600,
    working_directory: Optional[str] = None,
    engine: Optional[str] = None,
    model: Optional[str] = None,
    use_worktree: bool = False,
    on_terminal_id: Optional[Callable[[str], None]] = None,
    wait: bool = True,
    idempotency_key: Optional[str] = None,
    target_host: Optional[str] = None,
    description: Optional[str] = None,
    display_name: Optional[str] = None,
    memory: Optional[Dict[str, Any]] = None,
) -> HandoffResult:
    """``_handoff_impl_sync`` off the event loop (issue #1898).

    The whole implementation is synchronous HTTP: the ephemeral claim, the
    provider/context resolution, the run-step POST (up to ``timeout +
    _CLIENT_TIMEOUT_HEADROOM``), and on the early-terminal-id path the create,
    briefing read and teardown delete. Threading only the run-step POST would
    leave those shorter calls on the MCP server's loop, so the body runs in
    one thread hop and the loop stays free for other tool calls from the same
    agent. ``on_terminal_id`` therefore fires on that worker thread. Results
    and error messages are the sync body's own, unchanged.

    Retained for tests and async callers; production paths call
    ``_handoff_impl_sync`` directly (MCP tool via the long-call pool, CLI on
    the main thread so Ctrl-C interrupts the POST).
    """
    return await asyncio.to_thread(
        _handoff_impl_sync,
        agent_profile,
        message,
        timeout,
        working_directory,
        engine=engine,
        model=model,
        use_worktree=use_worktree,
        on_terminal_id=on_terminal_id,
        wait=wait,
        idempotency_key=idempotency_key,
        target_host=target_host,
        description=description,
        display_name=display_name,
        memory=memory,
    )


def _assign_remote(
    *,
    agent_profile: str,
    worker_message: str,
    current_terminal_id: str,
    inject_sender_suffix: bool = False,
    target_host: str,
    working_directory: Optional[str],
    engine: Optional[str],
    model: Optional[str],
    use_worktree: bool,
    ready_wait_seconds: float = 0.0,
    callback_url: Optional[str] = None,
    remote_session_name: Optional[str] = None,
    description: Optional[str] = None,
    display_name: Optional[str] = None,
    delegation_message: Optional[str] = None,
) -> Dict[str, Any]:
    """Create an assign worker on a REMOTE CAO node (one-agent-per-pod topology).

    Uses the remote node's ``POST /sessions`` deferred-init path: a fresh
    session is created there (the supervisor's session exists only on this
    node) and the task is delivered once the remote provider initializes. The
    remote node resolves the provider from its OWN installed profile store
    (``provider`` is deliberately omitted from the request).

    ``inject_sender_suffix``: append the callback-instructions suffix to
    ``worker_message`` here rather than in the caller, because the receiving
    provider that decides whether the suffix is safe (issue #70) lives in the
    remote node's profile store and is read only after the ready wait below,
    and only for an ``@``-leading task. ``False`` (the default) delivers
    ``worker_message`` as given.

    Callback routing: assign is non-blocking, so results come back via the
    worker's ``send_message``. The worker's node has no DB row for this
    supervisor terminal, so we inject ``CAO_CALLBACK_URL`` and
    ``CAO_CALLBACK_TERMINAL_ID`` into the remote terminal's environment. Plain
    remote assign uses this node's ``CAO_ADVERTISED_URL``; elastic assign passes
    its authenticated broker gateway as ``callback_url`` so workers never learn
    the supervisor control API URL.

    Elastic assign also passes the broker-issued ``remote_session_name``. The
    broker binds memory authorization to that immutable session identity before
    the worker exists, avoiding a registration race with deferred initialization.

    ``ready_wait_seconds`` > 0 waits for the target's ``/health`` before posting
    (see ``_wait_remote_ready``). It defaults to 0, which keeps every existing
    caller byte-identical: a ``target_host`` naming a long-running pod is either
    up or genuinely broken, and a node that is down should still fail in seconds
    rather than after a wait. Only a caller that just CREATED the target - the
    elastic path - has reason to expect it to arrive shortly.
    """
    advertised_url = callback_url or os.environ.get(ADVERTISED_URL_ENV)
    if not advertised_url:
        return {
            "success": False,
            "terminal_id": None,
            "message": (
                f"Assignment failed: target_host={target_host!r} requires "
                f"{ADVERTISED_URL_ENV} to be set on this node (the base URL at "
                f"which the remote worker can reach this cao-server, e.g. "
                f"http://cao-supervisor:9889) — without it the worker's results "
                f"cannot route back."
            ),
        }
    if use_worktree:
        return {
            "success": False,
            "terminal_id": None,
            "message": (
                "Assignment failed: use_worktree is not supported together with "
                "target_host (the remote session-creation API has no worktree "
                "provisioning). Omit one of the two."
            ),
        }

    base_url = _resolve_target_base_url(target_host)
    if ready_wait_seconds > 0:
        _wait_remote_ready(base_url, ready_wait_seconds)
    # The supervisor's recorded delegation ceiling travels with the request so
    # the remote node bounds the worker by it; refuse (fail closed) when the
    # target does not advertise that it evaluates ceilings, because an older
    # node would silently ignore the field and launch the worker unbounded.
    try:
        _require_remote_delegation_ceiling(base_url, target_host)
        caller_ceiling = _own_delegation_ceiling()
    except ValueError as exc:
        return {
            "success": False,
            "terminal_id": None,
            "target_host": target_host,
            "message": f"Assignment failed: {exc}",
        }
    if inject_sender_suffix:
        worker_message = append_sender_suffix(
            worker_message,
            ASSIGN_SUFFIX_TEMPLATE,
            current_terminal_id,
            provider=lambda: _resolve_remote_provider(base_url, agent_profile),
        )
    params: Dict[str, Any] = {"agent_profile": agent_profile}
    if remote_session_name:
        params["session_name"] = remote_session_name
    if working_directory:
        # Interpreted on the REMOTE node's filesystem; the supervisor's own
        # cwd is deliberately NOT inherited cross-node (it is meaningless
        # on another pod's filesystem).
        params["working_directory"] = working_directory
    if engine is not None:
        params["engine"] = engine
    if model is not None:
        params["model"] = model
    normalized_display_name = normalize_display_name(display_name, truncate=True)
    if normalized_display_name is not None:
        params["display_name"] = normalized_display_name

    notes: list[str] = []
    payload: Dict[str, Any] = {
        "description": normalize_description(description, truncate=True),
        "initial_message": worker_message,
        "initial_message_orchestration_type": OrchestrationType.ASSIGN.value,
        "env_vars": {
            CALLBACK_URL_ENV: advertised_url.rstrip("/"),
            CALLBACK_TERMINAL_ID_ENV: current_terminal_id,
        },
        "caller_ceiling": caller_ceiling,
    }
    if delegation_message:
        payload["delegation_message"] = delegation_message

    response = requests.post(
        f"{base_url}/sessions",
        params=params,
        json=payload,
        headers=_auth_headers_for(base_url) or None,
        timeout=(REMOTE_CONNECT_TIMEOUT, _mcp_timeout()),
    )
    if response.status_code >= 400:
        # Surface the remote node's JSON detail (e.g. a 429 "Terminal limit
        # reached ... target a different node" from a full max=1 worker)
        # instead of a bare status line the supervisor cannot act on.
        detail = _extract_error_detail(response, f"status {response.status_code}")
        return {
            "success": False,
            "terminal_id": None,
            "target_host": target_host,
            "message": f"Assignment failed on node {target_host}: {detail}",
        }
    _decision_response_sink(notes)(response)
    data = response.json()
    terminal_id = data["id"]
    session_name = data.get("session_name")
    if remote_session_name and session_name != remote_session_name:
        return {
            "success": False,
            "terminal_id": terminal_id,
            "target_host": target_host,
            "message": (
                f"Assignment failed on node {target_host}: requested bound session "
                f"{remote_session_name!r}, but remote node returned {session_name!r}"
            ),
        }
    # Ready-made cleanup route. NOTE: DELETE /sessions/{name} requires the
    # admin scope (SCOPE_ADMIN) when the node's OAuth layer is enabled;
    # DELETE /terminals/{id} (write scope) is the lighter alternative.
    delete_url = f"{base_url}/sessions/{session_name}" if session_name else None

    message_text = (
        f"Task assigned to {agent_profile} on node {target_host} "
        f"(remote terminal: {terminal_id}"
        + (f", session: {session_name}" if session_name else "")
        + f"). The worker is initializing in the background; your task will "
        f"be delivered once it is ready and results will arrive via "
        f"send_message. Cleanup when finished: "
        f"delete_terminal('{terminal_id}', target_host='{target_host}')"
        + (
            f", or drop the whole remote session with DELETE {delete_url} "
            f"(requires admin scope when auth is enabled)."
            if delete_url
            else "."
        )
    )
    result = {
        "success": True,
        "terminal_id": terminal_id,
        "target_host": target_host,
        "message": _append_decision_note(message_text, notes),
    }
    from cli_agent_orchestrator.services.settings_service import is_memory_receipt_enabled

    if is_memory_receipt_enabled():
        result["memory_receipt_error"] = "memory_receipt_unavailable"
    if session_name:
        result["session_name"] = session_name
        result["delete_url"] = delete_url
    return result


# Implementation function for assign
def _assign_worker_provider(agent_profile: str, claim: Optional[EphemeralClaim]) -> str:
    """Provider the local assign worker will run, resolved BEFORE it exists.

    The same resolution ``_create_terminal`` applies a moment later: an
    ephemeral claim pins the provider; otherwise the profile's own provider,
    falling back to the supervisor's (``_resolve_handoff_provider``, one GET on
    the supervisor row). Only consulted to decide whether the sender suffix is
    safe for the worker's CLI, so ``append_sender_suffix`` calls it only for
    ``@``-leading tasks.
    """
    if claim is not None:
        # #1099 (provisional): a provider "auto" claim may run on the structured-prompt
        # provider, where the suffix would become a prompt parameter, so it is dropped.
        return ProviderType.KIRO_CLI.value if claim.provider_auto else claim.provider
    return _resolve_handoff_provider(agent_profile).provider


def _get_briefing_record(terminal_id: str) -> Optional[Dict[str, Any]]:
    response = requests.get(
        f"{API_BASE_URL}/terminals/{terminal_id}",
        headers=_auth_headers() or None,
        timeout=_mcp_timeout(),
    )
    response.raise_for_status()
    return cast(Optional[Dict[str, Any]], response.json().get("memory_briefing"))


def _assign_impl(
    agent_profile: str,
    message: str,
    working_directory: Optional[str] = None,
    engine: Optional[str] = None,
    model: Optional[str] = None,
    use_worktree: bool = False,
    target_host: Optional[str] = None,
    ready_wait_seconds: float = 0.0,
    callback_url: Optional[str] = None,
    remote_session_name: Optional[str] = None,
    description: Optional[str] = None,
    display_name: Optional[str] = None,
    *,
    delegation_message: Optional[str] = None,
    expect_callback: bool = True,
    memory: Optional[Dict[str, Any]] = None,
    task_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Implementation of assign logic.

    Uses the server-side deferred-init path: cao-server creates the tmux
    window and DB record synchronously (fast, <2s), then runs
    ``provider.initialize()`` and delivers the initial message as a
    background task. This keeps the assign() call's round-trip well
    under kiro-cli 2.11's ~60s per-tool client timeout, and lets multiple
    concurrent assigns from the same LLM turn run their init phases in
    parallel instead of blocking one behind the other.

    ``target_host`` (one-agent-per-pod topology): when set, the worker is
    created on THAT node via its ``POST /sessions`` deferred-init path (fresh
    session, provider resolved from the remote node's own profile store). For
    the worker's results to route back cross-node, this supervisor node must
    advertise a peer-reachable base URL in ``CAO_ADVERTISED_URL``; it is
    injected into the remote worker's env as ``CAO_CALLBACK_URL`` together
    with ``CAO_CALLBACK_TERMINAL_ID`` (this supervisor's terminal), which the
    worker-side ``send_message`` uses to deliver replies to this node.
    Omitting ``target_host`` preserves local behavior byte-for-byte.
    """
    if memory is not None:
        from cli_agent_orchestrator.services.memory_briefing import check_memory_pack

        try:
            memory = check_memory_pack(memory, target_host=target_host)
        except ValueError as exc:
            return {"success": False, "terminal_id": None, "message": str(exc)}
    if task_id is not None and target_host is not None:
        return {
            "success": False,
            "terminal_id": None,
            "message": "task_id is only supported for local assignments",
        }
    refusal = _remote_ephemeral_refusal(agent_profile, target_host)
    if refusal:
        return {"success": False, "terminal_id": None, "message": refusal}

    canonical_message = message if delegation_message is None else delegation_message
    notes: list[str] = []
    terminal_id: Optional[str] = None
    claim: Optional[EphemeralClaim] = None
    try:
        # Fail fast before creating the worker terminal when CAO_TERMINAL_ID is
        # unset — REGARDLESS of the sender-ID-injection flag. The deferred-init
        # path only forwards the initial message on the existing-session branch
        # of _create_terminal (an existing session requires a current terminal).
        # Without CAO_TERMINAL_ID, _create_terminal takes the new-session branch
        # which cannot honor defer_init/initial_message — assign would create a
        # worker, never deliver the task, and still return success. Guarding
        # here also avoids leaving an orphan window behind (issue #284).
        claim = _claim_ephemeral(agent_profile, model)
        current_terminal_id = _current_terminal_id()
        if not current_terminal_id:
            return {
                "success": False,
                "terminal_id": None,
                "message": (
                    "Assignment failed: CAO_TERMINAL_ID not set — assign must run "
                    "from inside a CAO terminal so the worker joins the caller's "
                    "session and its results can route back."
                ),
            }

        if target_host:
            # The remote node resolves the worker's provider from its own
            # profile store, so the callback suffix is composed there, once
            # the node is known to be up (see ``_assign_remote``).
            return _assign_remote(
                agent_profile=agent_profile,
                worker_message=message,
                inject_sender_suffix=ENABLE_SENDER_ID_INJECTION,
                current_terminal_id=current_terminal_id,
                target_host=target_host,
                working_directory=working_directory,
                engine=engine,
                model=model,
                use_worktree=use_worktree,
                ready_wait_seconds=ready_wait_seconds,
                callback_url=callback_url,
                remote_session_name=remote_session_name,
                description=description,
                display_name=display_name,
                delegation_message=canonical_message,
            )

        # Compose the message the worker will see once it is ready. We do
        # this here (not on the server) because the callback-instructions
        # suffix depends on ``CAO_TERMINAL_ID``, which lives in the calling
        # process's env (the supervisor-owned MCP subprocess, or a ``cao
        # agent assign`` shell), not on the cao-server side. The helper leaves
        # a kiro-cli ``@<prompt> [args]`` invocation untouched (issue #70) and
        # looks the worker's provider up only when the task leads with ``@``.
        if ENABLE_SENDER_ID_INJECTION:
            worker_message = append_sender_suffix(
                message,
                ASSIGN_SUFFIX_TEMPLATE,
                current_terminal_id,
                provider=lambda: _assign_worker_provider(agent_profile, claim),
            )
        else:
            worker_message = message

        # Create terminal in DEFERRED-INIT mode: cao-server returns as soon
        # as the tmux window is up and the DB row is written; the actual
        # provider.initialize() and initial-message delivery run as a
        # background task on the server. The call typically returns
        # in under 2 seconds regardless of how long init takes.
        claim_kwargs: Dict[str, Any] = {"claim": claim} if claim is not None else {}
        if task_id is not None:
            claim_kwargs["task_id"] = task_id
        terminal_id, _ = _create_terminal(
            agent_profile,
            working_directory,
            engine=engine,
            defer_init=True,
            description=description,
            display_name=display_name,
            initial_message=worker_message,
            memory_pack=memory,
            initial_message_orchestration_type=OrchestrationType.ASSIGN,
            model=model,
            use_worktree=use_worktree,
            delegation_message=canonical_message,
            response_sink=_decision_response_sink(notes),
            expect_callback=expect_callback,
            **claim_kwargs,
        )

        briefing_record = None
        if memory is not None:
            try:
                briefing_record = _get_briefing_record(terminal_id)
            except Exception:
                logger.warning("Assignment briefing read unavailable for terminal %s", terminal_id)

        return {
            "success": True,
            "terminal_id": terminal_id,
            **({"memory_briefing": briefing_record} if briefing_record is not None else {}),
            "message": _append_decision_note(
                (
                    f"Task assigned to {agent_profile} (terminal: {terminal_id}). "
                    f"Worker is initializing in the background; your task will be "
                    f"delivered once it is ready. "
                    f"Call delete_terminal('{terminal_id}') when you no longer need this terminal."
                    + _get_cleanup_nudge()
                ),
                notes,
            ),
        }

    except _ClaimRefused as exc:
        return {"success": False, "terminal_id": terminal_id, "rule": exc.rule, "message": str(exc)}

    except Exception as e:
        if claim is not None and terminal_id is None:
            logger.warning("ephemeral launch failed after claim: %s", type(e).__name__)
            return {
                "success": False,
                "terminal_id": None,
                "rule": "unexpected_failure",
                "message": "ephemeral launch failed",
            }
        # Surface the terminal_id when creation succeeded before the failure
        # (e.g. the send POST failed) so the orphaned terminal can be
        # inspected or deleted — matching the ready-timeout path above.
        return {
            "success": False,
            "terminal_id": terminal_id,
            "message": f"Assignment failed: {str(e)}",
        }


# Implementation function for send_message
def _send_message_impl(
    receiver_id: Optional[str], message: str, expect_reply: bool = False
) -> Dict[str, Any]:
    """Implementation of send_message logic."""
    try:
        own_terminal_id = _current_terminal_id()
        explicit_receiver = bool(receiver_id)

        # A REMOTE worker has no local caller row; its cross-node supervisor is
        # recorded in CAO_CALLBACK_TERMINAL_ID instead (injected at creation) —
        # _send_to_inbox routes that ID to the supervisor's node. Checked BEFORE
        # the caller lookup below, which would otherwise GET a caller_id that
        # this node's DB cannot have.
        if not receiver_id:
            _, callback_terminal_id = _callback_route()
            if callback_terminal_id:
                receiver_id = callback_terminal_id

        # Default the receiver to the recorded caller (issue #284): handoff/
        # assign persist the creating terminal's ID on the worker's row, so a
        # worker can reply without parsing an ID out of the task message text.
        if not receiver_id:
            if not own_terminal_id:
                return {
                    "success": False,
                    "error": (
                        "receiver_id not provided and CAO_TERMINAL_ID not set - cannot "
                        "look up the recorded caller. Pass receiver_id explicitly."
                    ),
                }
            response = requests.get(
                f"{API_BASE_URL}/terminals/{own_terminal_id}",
                headers=_auth_headers() or None,
                timeout=_mcp_timeout(),
            )
            try:
                response.raise_for_status()
            except requests.HTTPError as exc:
                detail = _extract_error_detail(response, str(exc))
                return {
                    "success": False,
                    "error": (
                        f"receiver_id not provided and the caller lookup for this "
                        f"terminal ({own_terminal_id}) failed: {detail}. Pass "
                        "receiver_id explicitly."
                    ),
                }
            receiver_id = response.json().get("caller_id")
            if not receiver_id:
                return {
                    "success": False,
                    "error": (
                        "receiver_id not provided and this terminal has no recorded "
                        "caller (it was not created via handoff/assign). Pass "
                        "receiver_id explicitly."
                    ),
                }

        # Guard against the worker sending a message to itself (issue #24).
        # Worker agents sometimes confuse their own CAO_TERMINAL_ID with the
        # supervisor's and end up queueing a message into their own inbox,
        # which never reaches the supervisor. Reject that here so the worker
        # gets a clear error and can pick the correct receiver_id instead.
        if own_terminal_id and receiver_id == own_terminal_id:
            return {
                "success": False,
                "error": (
                    f"receiver_id ({receiver_id}) is this terminal's own CAO_TERMINAL_ID. "
                    "send_message cannot deliver to the sender. Omit receiver_id to reply "
                    "to the terminal that assigned this task (the recorded caller), or "
                    "use the supervisor's terminal ID from the task message."
                ),
            }

        # An explicitly named receiver must be in the caller's assign/handoff
        # tree: the recorded caller and the cross-node callback supervisor were
        # resolved above from trusted DB/env fields, so only an ID the agent
        # typed needs checking (self was already refused).
        if own_terminal_id and explicit_receiver:
            denial = _target_binding_denial(
                receiver_id, allow_parent=True, allow_discovered_sibling=True
            )
            if denial:
                return {"success": False, "error": denial}

        # Auto-inject sender terminal ID suffix when enabled. Skipped when
        # CAO_TERMINAL_ID is unset — never inject 'unknown' as a routable
        # address (issue #284); _send_to_inbox raises a clear error for that
        # case anyway. The helper leaves a kiro-cli ``@<prompt> [args]``
        # invocation untouched (issue #70) and reads the RECEIVER's provider
        # only when the message leads with ``@``.
        receiver: str = receiver_id
        if ENABLE_SENDER_ID_INJECTION and own_terminal_id:
            message = append_sender_suffix(
                message,
                MESSAGE_SUFFIX_TEMPLATE,
                own_terminal_id,
                provider=lambda: _receiver_provider(receiver),
            )

        return _send_to_inbox(receiver, message, expect_reply=expect_reply)
    except requests.HTTPError as exc:
        # e.g. the receiver terminal (a recorded caller included) was deleted
        # before this reply — surface the API detail instead of a raw
        # requests error string so the agent knows the address is gone.
        detail = str(exc)
        if exc.response is not None:
            detail = _extract_error_detail(exc.response, detail)
        return {
            "success": False,
            "error": f"Failed to deliver to terminal {receiver_id}: {detail}",
        }
    except Exception as e:
        return {"success": False, "error": str(e)}


def _delete_terminal_impl(
    terminal_id: str,
    target_host: Optional[str] = None,
    *,
    check_binding: bool = True,
    keep_if_enabled: bool = False,
) -> Dict[str, Any]:
    """Implementation of delete_terminal logic.

    Kills the tmux window and removes the terminal record. Used both by the
    ``delete_terminal`` MCP tool and by ``cao agent cancel --delete``.

    ``target_host``: delete a terminal that lives on ANOTHER node (the same
    one-agent-per-pod placement assign/handoff accept). Omitted, this targets
    the local cao-server exactly as before. The MCP tool wrapper launders
    pydantic's ``FieldInfo`` default into ``None`` before calling; the CLI
    passes a real ``Optional[str]``, so no laundering happens here.

    ``check_binding``: refuse a target outside the caller's assign/handoff tree
    (see ``_target_binding_denial``). Internal callers that are tearing down a
    terminal they created in the same call pass ``False``; the tool and CLI
    paths keep the default.

    ``keep_if_enabled`` (issue #1225 phase 1): sent ONLY by the agent-side callers,
    the ``delete_terminal`` MCP tool and ``cao agent handoff``'s own post-success
    teardown. While ``terminal.keep_finished`` is on, cao-server then keeps an idle
    child instead of deleting it, and the result says ``kept`` and until when.
    ``cao agent cancel --delete`` and every other operator path leave it False, so
    they always delete at once. The flag is a convenience, not a security
    boundary: it can only turn a delete into a keep, never the reverse. False sends
    exactly the request this function sent before.
    """
    # Hoisted above the try because the HTTPError arm below interpolates it: if
    # it were assigned inside, a raise before that line would turn a reportable
    # failure into an UnboundLocalError.
    location = f" on node {target_host}" if target_host else ""
    try:
        base_url = _resolve_target_base_url(target_host) if target_host else API_BASE_URL
        if check_binding:
            denial = _target_binding_denial(terminal_id, base_url=base_url)
            if denial:
                return {"success": False, "message": denial}
        delete_kwargs: Dict[str, Any] = (
            {"params": {"keep_if_enabled": "true"}} if keep_if_enabled else {}
        )
        response = requests.delete(
            f"{base_url}/terminals/{terminal_id}",
            headers=_auth_headers_for(base_url) or None,
            # A remote node that is unreachable must fail on CONNECT rather than
            # hang for the full read timeout; a local delete keeps its single
            # scalar timeout so default-path behavior is unchanged.
            timeout=(REMOTE_CONNECT_TIMEOUT, _mcp_timeout()) if target_host else _mcp_timeout(),
            **delete_kwargs,
        )
        if response.status_code == 409:
            return {
                "success": False,
                "message": (
                    f"Terminal {terminal_id}{location} cleanup is pending. Retry "
                    "delete_terminal after any remaining provider processes exit."
                ),
            }
        response.raise_for_status()
        payload = response.json()
        if not payload.get("success", False):
            return {
                "success": False,
                "message": (
                    f"Terminal {terminal_id}{location} cleanup is pending. Retry "
                    "delete_terminal after any remaining provider processes exit."
                ),
            }
        keep_note = payload.get("keep_note")
        keep_note = keep_note if isinstance(keep_note, str) and keep_note else None
        if payload.get("kept") is True:
            # Nothing was deleted: say so, and until when CAO keeps it (#1225).
            kept_until = payload.get("kept_until")
            message = (
                f"Terminal {terminal_id}{location} was kept until "
                f"{_format_kept_until(kept_until)}, not deleted."
            )
            return {
                "success": True,
                "kept": True,
                "kept_until": kept_until,
                "keep_note": keep_note,
                "message": f"{message} {keep_note}" if keep_note else message,
            }
        message = f"Terminal {terminal_id}{location} deleted successfully"
        if keep_note:
            # Said only while keeping is on: why this one was deleted anyway.
            return {"success": True, "message": f"{message}. {keep_note}", "keep_note": keep_note}
        return {"success": True, "message": message}
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code == 404:
            return {"success": False, "message": f"Terminal {terminal_id}{location} not found"}
        if e.response is not None and e.response.status_code == 409:
            return {
                "success": False,
                "message": (
                    f"Terminal {terminal_id}{location} cleanup is pending. Retry "
                    "delete_terminal after any remaining provider processes exit."
                ),
            }
        return {"success": False, "message": f"Failed to delete terminal: {str(e)}"}
    except Exception as e:
        return {"success": False, "message": f"Failed to delete terminal: {str(e)}"}


def _status_impl(terminal_id: str) -> Dict[str, Any]:
    """Fetch a terminal's current status and identifying metadata.

    Backs ``cao agent status`` (issue #616) -- no MCP tool exposes this today
    (an LLM caller of assign/handoff already gets a terminal_id back and
    learns completion via handoff's own return, or via send_message from the
    worker); the CLI path needs an explicit poll-style check since there is
    no one to call it back.
    """
    try:
        response = requests.get(
            f"{API_BASE_URL}/terminals/{terminal_id}",
            headers=_auth_headers() or None,
            timeout=_mcp_timeout(),
        )
        if response.status_code == 404:
            return {
                "success": False,
                "terminal_id": terminal_id,
                "error": f"Terminal {terminal_id} not found",
            }
        response.raise_for_status()
        terminal = response.json()
        result = {
            "success": True,
            "terminal_id": terminal.get("id", terminal_id),
            "status": terminal.get("status"),
            "agent_profile": terminal.get("agent_profile"),
            "provider": terminal.get("provider"),
            "session_name": terminal.get("session_name"),
        }
        if terminal.get("kept_until"):
            # #1225: only for a kept child, so the output is unchanged otherwise.
            result["kept_until"] = terminal["kept_until"]
        return result
    except requests.HTTPError as exc:
        detail = (
            _extract_error_detail(exc.response, str(exc)) if exc.response is not None else str(exc)
        )
        return {"success": False, "terminal_id": terminal_id, "error": detail}
    except requests.ConnectionError:
        return {
            "success": False,
            "terminal_id": terminal_id,
            "error": "Failed to connect to cao-server. The server may not be running.",
        }
    except Exception as e:
        return {"success": False, "terminal_id": terminal_id, "error": str(e)}


def _result_impl(terminal_id: str) -> Dict[str, Any]:
    """Fetch a terminal's last response (the tail of its most recent turn).

    Backs ``cao agent result`` (issue #616): the CLI counterpart of what a
    supervisor would otherwise learn from a worker's own send_message
    callback -- for when that callback never arrives (MCP down on the worker
    side too, or the worker was created via assign and hasn't been told to
    call back yet).
    """
    try:
        response = requests.get(
            f"{API_BASE_URL}/terminals/{terminal_id}/output",
            params={"mode": "last"},
            headers=_auth_headers() or None,
            timeout=_mcp_timeout(),
        )
        if response.status_code == 404:
            return {
                "success": False,
                "terminal_id": terminal_id,
                "error": f"Terminal {terminal_id} not found",
            }
        response.raise_for_status()
        return {
            "success": True,
            "terminal_id": terminal_id,
            "output": response.json().get("output"),
        }
    except requests.HTTPError as exc:
        detail = (
            _extract_error_detail(exc.response, str(exc)) if exc.response is not None else str(exc)
        )
        return {"success": False, "terminal_id": terminal_id, "error": detail}
    except requests.ConnectionError:
        return {
            "success": False,
            "terminal_id": terminal_id,
            "error": "Failed to connect to cao-server. The server may not be running.",
        }
    except Exception as e:
        return {"success": False, "terminal_id": terminal_id, "error": str(e)}


def _cancel_impl(terminal_id: str, delete: bool = False) -> Dict[str, Any]:
    """Stop a worker terminal: interrupt its current turn, or free it entirely.

    Backs ``cao agent cancel`` (issue #616). Default (``delete=False``) sends
    a tmux interrupt (C-c) -- cooperative, matching this codebase's other
    "cancel" verb (``cao workflow cancel``): the terminal survives so it can
    be reassigned. ``delete=True`` instead frees the terminal via the same
    path as the ``delete_terminal`` MCP tool -- for "I'm done with this
    worker", the cleanup verb assign's own success message already points
    callers at.
    """
    if delete:
        return _delete_terminal_impl(terminal_id)

    try:
        # Same binding as --delete: a caller with CAO_TERMINAL_ID (a shell
        # inside a CAO pane) may interrupt itself or its own workers only. An
        # operator shell with no identity is unchanged.
        denial = _target_binding_denial(terminal_id)
        if denial:
            return {"success": False, "terminal_id": terminal_id, "error": denial}
        response = requests.post(
            f"{API_BASE_URL}/terminals/{terminal_id}/key",
            params={"key": "C-c"},
            headers=_auth_headers() or None,
            timeout=_mcp_timeout(),
        )
        if response.status_code == 404:
            return {
                "success": False,
                "terminal_id": terminal_id,
                "error": f"Terminal {terminal_id} not found",
            }
        response.raise_for_status()
        return {
            "success": True,
            "terminal_id": terminal_id,
            "message": f"Sent interrupt (C-c) to terminal {terminal_id}",
        }
    except requests.HTTPError as exc:
        detail = (
            _extract_error_detail(exc.response, str(exc)) if exc.response is not None else str(exc)
        )
        return {"success": False, "terminal_id": terminal_id, "error": detail}
    except requests.ConnectionError:
        return {
            "success": False,
            "terminal_id": terminal_id,
            "error": "Failed to connect to cao-server. The server may not be running.",
        }
    except Exception as e:
        return {"success": False, "terminal_id": terminal_id, "error": str(e)}
