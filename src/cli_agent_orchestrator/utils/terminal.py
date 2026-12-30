"""Session utilities for CLI Agent Orchestrator."""

import asyncio
import hashlib
import logging
import os
import re
import time
import uuid
from typing import TYPE_CHECKING, Awaitable, Callable, Optional, Union

from cli_agent_orchestrator.constants import (
    API_BASE_URL,
    SESSION_PREFIX,
    TURN_START_CONFIRM_SECONDS,
)
from cli_agent_orchestrator.models.terminal import TerminalStatus
from cli_agent_orchestrator.utils import api_http

# How long ``poll_until_done`` keeps refusing a ready status whose stamp never
# moved past the dispatch boundary AFTER output has landed since the send, before
# it concludes the turn finished without a sampled PROCESSING and degrades to the
# frame-based wait. Same budget the server gives a worker to show its first
# PROCESSING before it resubmits (``terminal_service._DEFERRED_SUBMIT_CONFIRM_TIMEOUT``);
# the two gates read the same stamp and answer the same question, "has this turn
# been seen yet", so one shared constant describes both.
STAMP_GRACE_SECONDS = TURN_START_CONFIRM_SECONDS

if TYPE_CHECKING:
    from cli_agent_orchestrator.utils.fleet import BrokerRequestError

logger = logging.getLogger(__name__)

# Allowlist for tmux session/window names. tmux uses ':' and '.' as target
# delimiters and treats leading '-' as an option, so we constrain names to
# safe characters only. The cap matches typical tmux name lengths.
SESSION_NAME_MAX_LENGTH = 64
_VALID_TMUX_NAME = re.compile(rf"^[A-Za-z0-9_][A-Za-z0-9_\-]{{0,{SESSION_NAME_MAX_LENGTH - 1}}}$")


def validate_tmux_name(name: str, kind: str = "name") -> str:
    """Validate a tmux session or window name against an allowlist.

    Rejects names containing tmux target delimiters (':', '.'), shell
    metacharacters, leading dashes (parsed as flags), or any character
    outside ``[A-Za-z0-9_-]``. The first character must be alphanumeric
    or underscore.

    Args:
        name: Candidate session or window name.
        kind: Label used in the error message (e.g. ``"session_name"``).

    Returns:
        The validated name unchanged.

    Raises:
        ValueError: If ``name`` is not a string or fails the allowlist.
    """
    # fullmatch() (not match()): Python's `$` anchor can match before a
    # trailing newline, so `match()` would accept `"name\n"`. fullmatch
    # forces the entire string to satisfy the pattern.
    if not isinstance(name, str) or not _VALID_TMUX_NAME.fullmatch(name):
        # Use repr() so control characters (newlines, escapes) in a hostile
        # name cannot smuggle log/response-injection payloads through the
        # error string.
        raise ValueError(f"Invalid {kind}: {name!r}")
    return name


def ensure_session_prefix(session_name: str) -> str:
    """Return ``session_name`` under ``SESSION_PREFIX``, adding it when missing.

    ``POST /sessions`` stores ``demo`` as ``cao-demo``; every other route that
    takes a session name must address the same tmux session whichever
    spelling the operator uses, or a bare name succeeds on one endpoint
    (``POST /sessions/demo/label``) and 404s on the next (``GET
    /sessions/demo``). One helper, used by create, GET, DELETE and the label
    endpoint, instead of the same four-line block copied into each (plauzy,
    #724 review). Idempotent: an already-prefixed name is returned as is.
    """
    if session_name.startswith(SESSION_PREFIX):
        return session_name
    return f"{SESSION_PREFIX}{session_name}"


def generate_session_name() -> str:
    """Generate a unique session name with SESSION_PREFIX."""
    session_uuid = uuid.uuid4().hex[:8]
    return validate_tmux_name(f"{SESSION_PREFIX}{session_uuid}", "session_name")


def generate_session_name_for_key(idempotency_key: str) -> str:
    """Derive a STABLE session name from an idempotency key.

    Review on PR #634, issue #616. ``generate_session_name`` mints a fresh
    uuid4 per call, which is right for an ordinary create but wrong for a
    KEYED one: the server fingerprints ``session_name``, so a retry that
    generated a new name produced a different fingerprint for the same logical
    request and 409'd against its own first attempt instead of reattaching.

    Same shape as ``generate_session_name`` (prefix + 8 hex chars) and run
    through the same validator, so nothing downstream can tell the two apart.
    sha256 rather than ``hash()`` because the latter is salted per process and
    would defeat the entire point across two separate CLI invocations.
    """
    digest = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()[:8]
    return validate_tmux_name(f"{SESSION_PREFIX}{digest}", "session_name")


_LINEAGE_TERMINAL_ID_RE = re.compile(r"^[a-f0-9]{8}$")


def lineage_terminal_id_from_env() -> Optional[str]:
    """``CAO_TERMINAL_ID`` for the lineage-only ``launched_from_terminal_id``, if well formed.

    Only a value with the terminal-id shape (8 hex chars, ``generate_terminal_id``)
    is sent: the field is a lineage hint, so a stale or nonstandard value in the
    shell is dropped rather than failing the launch on the server's bound.
    ``cao launch`` also sends the id as ``caller_id`` (from
    ``_current_terminal_id``), which the server does refuse when the terminal
    has no row, and which fails the launch when malformed.
    """
    value = os.environ.get("CAO_TERMINAL_ID")
    return value if value and _LINEAGE_TERMINAL_ID_RE.fullmatch(value) else None


def generate_terminal_id() -> str:
    """Generate a CANDIDATE terminal ID (8 hex chars, no prefix).

    Not unique on its own. Anything that persists an id must redraw on a
    collision with a live or retained reference -- see
    ``terminal_service._allocate_terminal_id`` (issue #1088).
    """
    return uuid.uuid4().hex[:8]


def generate_window_name(agent_profile: str) -> str:
    """Generate window name from agent profile with unique suffix."""
    return validate_tmux_name(f"{agent_profile}-{uuid.uuid4().hex[:4]}", "window_name")


def _resolve_window(terminal_id: str) -> "tuple[str, str] | None":
    """Resolve (session_name, window_name) for a terminal from its provider.

    The provider is registered (provider_manager.create_provider) before
    initialize() runs, so it is the most reliable in-process source for the
    backend coordinates the wait helpers need when they have to query the
    backend directly. Returns None if no provider is registered for
    ``terminal_id`` yet.
    """
    from cli_agent_orchestrator.providers.manager import provider_manager

    provider = provider_manager.get_provider(terminal_id)
    if provider is None:
        return None
    return provider.session_name, provider.window_name


async def wait_for_shell(
    terminal_id: str,
    timeout: float = 10.0,
    stable_duration: float = 2.0,
    polling_interval: float = 0.3,
) -> bool:
    """Wait for shell to be ready by checking if the output buffer is stable and non-empty.

    For pipe-pane backends (tmux) this reads the StatusMonitor's in-memory
    buffer, populated by the FIFO reader → event bus → StatusMonitor pipeline.
    Returns True when the buffer is non-empty and has not changed for
    *stable_duration* seconds.

    Event-inbox backends (herdr) deliberately skip that pipeline — their
    pipe_pane is a no-op and create_terminal() never starts a FIFO reader for
    them (the FIFO setup is gated on ``not supports_event_inbox()``), so the
    StatusMonitor buffer would stay empty forever and this would always time
    out. For those backends we read pane output directly via
    ``backend.get_history()`` instead.

    This does NOT use provider-specific status detection because the provider
    is already registered before initialize() runs, and provider patterns
    don't match raw shell output.
    """
    from cli_agent_orchestrator.backends.registry import get_backend
    from cli_agent_orchestrator.services.status_monitor import status_monitor

    backend = get_backend()
    window = _resolve_window(terminal_id) if backend.supports_event_inbox() else None
    if backend.supports_event_inbox() and window is None:
        logger.warning(
            f"wait_for_shell [{terminal_id}]: event-inbox backend but no provider "
            f"registered; falling back to (empty) StatusMonitor buffer"
        )

    if window is not None:
        session_name, window_name = window

        def read_buffer() -> str:
            try:
                return backend.get_history(session_name, window_name, strip_escapes=True)
            except Exception as e:
                logger.debug(f"wait_for_shell [{terminal_id}]: backend history read failed: {e}")
                return ""

    else:

        def read_buffer() -> str:
            return status_monitor.get_buffer(terminal_id)

    logger.info(f"Waiting for shell to be ready for terminal {terminal_id}...")

    # Monotonic clock: a wall-clock step (NTP, VM resume) must not cut the wait short or
    # stretch it, since a timeout here gates whether the identity check runs in time.
    deadline = time.monotonic() + timeout
    previous_buffer = ""
    last_change = time.monotonic()

    while time.monotonic() < deadline:
        buf = read_buffer()

        if buf != previous_buffer:
            previous_buffer = buf
            last_change = time.monotonic()

        stable_elapsed = time.monotonic() - last_change

        if buf.strip() and stable_elapsed >= stable_duration:
            logger.info(f"Shell ready for {terminal_id} (buffer stable, {len(buf)} bytes)")
            return True

        await asyncio.sleep(polling_interval)

    logger.warning(f"Timeout waiting for shell to be ready for {terminal_id}")
    return False


async def wait_until_status(
    terminal_id: str,
    target_status: "TerminalStatus | set[TerminalStatus]",
    timeout: float = 30.0,
    polling_interval: float = 1.0,
    *,
    on_poll: Optional[Callable[[], Awaitable[None]]] = None,
) -> bool:
    """Wait until terminal reaches target status by polling status_monitor.

    status_monitor.get_status() is backend-aware: for pipe-pane backends (tmux)
    it returns the pushed pipeline status, and for event-inbox backends (herdr)
    it derives status on demand from the provider's native status. So this poll
    works for both backends without special-casing here.

    get_status() is no longer purely in-memory: for a terminal stuck in PROCESSING it can
    shell out to a real tmux capture-pane subprocess (the stale-PROCESSING fallback in
    status_monitor.py), and on herdr it shells out to the herdr CLI. Offload each poll via
    asyncio.to_thread so that blocking I/O can't fork/exec on the shared event loop —
    matches the pattern GET /terminals/{id} (api/main.py) uses for the identical hazard.

    ``on_poll`` is awaited after every status read and BEFORE the read is acted
    on. It is how a caller abandons the wait for a reason the status cannot
    express: a provider's ``initialize()`` passes its exit-to-shell check so a
    CLI that dies during startup ends the wait with that fact instead of
    burning the whole timeout (#1018) -- and so a ready status read from a pane
    that is a bare shell is vetoed before this function can return True on it.
    The hook aborts by raising; whatever it raises propagates unchanged.
    """
    from cli_agent_orchestrator.services.status_monitor import status_monitor

    targets = target_status if isinstance(target_status, set) else {target_status}
    target_str = ", ".join(s.value for s in targets)
    logger.info(
        f"wait_until_status [{terminal_id}]: waiting for {{{target_str}}}, timeout={timeout}s"
    )
    start = time.monotonic()
    while time.monotonic() - start < timeout:
        current = await asyncio.to_thread(status_monitor.get_status, terminal_id)
        if on_poll is not None:
            await on_poll()
        if current in targets:
            logger.info(f"wait_until_status [{terminal_id}]: reached {current.value}")
            return True
        await asyncio.sleep(polling_interval)
    logger.warning(f"wait_until_status [{terminal_id}]: timeout waiting for {{{target_str}}}")
    return False


def server_terminal_backend() -> Optional[str]:
    """The terminal backend the running cao-server reports, or None if unknown.

    Unknown (server unreachable, unexpected response) is not an error here: the
    callers fall back to their ordinary local behavior.
    """
    try:
        resp = api_http.get(f"{API_BASE_URL}/health", timeout=2.0)
        resp.raise_for_status()
        name = resp.json().get("terminal_backend")
        return name if isinstance(name, str) and name else None
    except Exception as e:
        logger.debug(f"server_terminal_backend: could not reach server: {e}")
        return None


# How long server_terminal_backend_or_absent() waits for /health. The route
# reads the backend singleton and touches no runner, so it answers within the
# example's readinessProbe budget (1 s) on a healthy server; this allows a busy
# one five times that. A timeout is never read as "no server": it refuses.
_HEALTH_PROBE_TIMEOUT = 5.0


class ServerBackendUnknown(RuntimeError):
    """A cao-server answers (or may be there) but its terminal backend is unknown."""


def _connection_refused(exc: BaseException) -> bool:
    """Whether ``exc`` comes from a refused TCP connect (nothing listening).

    requests wraps it several levels deep (ConnectionError, MaxRetryError,
    NewConnectionError, then ConnectionRefusedError), so the reasons, causes,
    contexts and exception arguments are followed.
    """
    pending: list = [exc]
    seen: set = set()
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen or len(seen) > 32:
            continue
        seen.add(id(current))
        if isinstance(current, ConnectionRefusedError):
            return True
        pending.extend(
            [
                getattr(current, "reason", None),
                current.__cause__,
                current.__context__,
                *(a for a in getattr(current, "args", ()) if isinstance(a, BaseException)),
            ]
        )
    return False


def server_terminal_backend_or_absent() -> Optional[str]:
    """The running cao-server's terminal backend; None only when no server listens.

    For a caller that must not fail open: :func:`server_terminal_backend` folds
    every failure into None, so a remote server that is slow, restarting or
    answering 5xx would look like no server at all, and the caller would do
    locally what that server would refuse (#745). Here only a refused
    connection (nothing listening at ``API_BASE_URL``) is None; any other
    failure raises :class:`ServerBackendUnknown`.
    """
    try:
        resp = api_http.get(f"{API_BASE_URL}/health", timeout=_HEALTH_PROBE_TIMEOUT)
    except api_http.exceptions.ConnectTimeout as e:
        raise ServerBackendUnknown(f"cao-server at {API_BASE_URL} did not answer: {e}") from e
    except api_http.exceptions.ConnectionError as e:
        if isinstance(e, api_http.exceptions.ProxyError) or not _connection_refused(e):
            # DNS, proxy, TLS or a reset: something may be there. A proxy
            # error is never "no server", even when the proxy itself refused
            # the connect: the server behind it was never asked.
            raise ServerBackendUnknown(f"cao-server at {API_BASE_URL} did not answer: {e}") from e
        logger.debug(f"server_terminal_backend_or_absent: no server at {API_BASE_URL}: {e}")
        return None
    except api_http.exceptions.RequestException as e:
        raise ServerBackendUnknown(f"cao-server at {API_BASE_URL} did not answer: {e}") from e
    try:
        resp.raise_for_status()
        name = resp.json().get("terminal_backend")
    except Exception as e:
        raise ServerBackendUnknown(
            f"cao-server at {API_BASE_URL} did not report its terminal backend: {e}"
        ) from e
    if not isinstance(name, str) or not name:
        raise ServerBackendUnknown(
            f"cao-server at {API_BASE_URL} did not report its terminal backend"
        )
    return name


def sync_backend_from_server() -> None:
    """Query the running cao-server's /health endpoint and align the local backend singleton.

    When ``cao-server --terminal herdr`` is used without setting ``terminal_backend``
    in config.json, CLI processes that call ``get_backend()`` default to tmux.
    This function bridges the gap by reading the server's active backend and
    calling ``set_backend()`` so subsequent ``get_backend()`` calls return the
    correct backend type.

    Failures (server unreachable, unexpected response) are logged and silently
    ignored — the CLI falls back to its normal config-based resolution.
    """
    from cli_agent_orchestrator.backends.factory import BackendFactory
    from cli_agent_orchestrator.backends.registry import set_backend

    backend_name = server_terminal_backend()
    if not backend_name:
        return
    try:
        set_backend(BackendFactory.create(backend_override=backend_name))
    except Exception as e:
        logger.debug(f"sync_backend_from_server: could not select {backend_name!r}: {e}")


def _is_transient_poll_error(
    exc: Union[api_http.exceptions.RequestException, "BrokerRequestError"],
) -> bool:
    """Whether a failed status poll is worth retrying before the caller's timeout.

    A 4xx will not change on retry (a deleted terminal, a missing credential), so
    it is final. A 5xx, a connection error, a read timeout or a reply that is not
    JSON can clear while the server or broker catches up (#882, #1016). Every loop
    that waits on a terminal's status classifies its failures here, so a local
    terminal and a ``cao worker`` behind the fleet broker get the same policy.
    """
    from cli_agent_orchestrator.utils.fleet import BrokerRequestError

    if isinstance(exc, BrokerRequestError):
        status_code = exc.status_code
    else:
        response = getattr(exc, "response", None)
        status_code = response.status_code if response is not None else None
    return status_code is None or not 400 <= status_code < 500


def poll_until_done(
    terminal_id: str,
    timeout: float,
    polling_interval: float = 1.0,
    idle_stable_polls: int = 3,
    read_status: Optional[Callable[[str], Optional[str]]] = None,
    min_generation: Optional[int] = None,
    stamp_grace: float = STAMP_GRACE_SECONDS,
) -> None:
    """Poll terminal status until the agent is done, errored, or timeout.

    Two "done" signals, treated differently:

    - **COMPLETED** — a definitive response-done marker (Credits line / green
      arrow). Returns immediately, exactly as before; a single reading is
      trustworthy.
    - **IDLE** — returns only after (a) the agent has been observed actually
      working at least once (a PROCESSING/non-ready reading), AND (b) IDLE then
      persists for ``idle_stable_polls`` consecutive reads. kiro-cli 2.11
      frequently finishes a turn with no COMPLETED marker and settles back to
      its persistent idle prompt, so a finished kiro agent reports IDLE —
      requiring COMPLETED only would hang here until timeout even though the
      agent is done. But IDLE is ambiguous: a terminal is *also* idle right
      after a send before it has begun processing. Gating the IDLE path on
      "has started" prevents returning early with empty/partial output when the
      agent simply hasn't picked up the task yet; the stable-window then guards
      against a momentary idle flap mid-turn.

    ``min_generation`` is the dispatch boundary ``POST /terminals/{id}/input``
    returned for the send this call is waiting on. Supplied, NO reading is treated
    as evidence — not COMPLETED, not IDLE, not "started working" — unless the
    ``status_generation`` reported alongside it is strictly greater, i.e. the
    status was earned from output that landed after the send. This is what makes
    "done" mean the turn that was sent rather than the frame on screen: for the
    whole window between a dispatch and the new turn's first applied PROCESSING,
    the server correctly reports the PREVIOUS turn's COMPLETED (``notify_input_sent``
    deliberately leaves ``_last_status`` alone), and a bare COMPLETED returned
    immediately with the previous turn's answer (#735, #407).

    The refusal is BOUNDED, because the latch does not stamp every turn: an
    unchanged COMPLETED -> COMPLETED re-detection and the COMPLETED -> IDLE ->
    COMPLETED round trip both keep the previous turn's stamp by design
    (``StatusMonitor._apply_detection_locked``), so a fast turn whose spinner and
    answer land in one chunk, sent from the COMPLETED a previous send left, ends
    with ``status_generation`` still at or below the boundary. The server cannot
    tell that from a repaint of the previous frame; its own gate resubmits after
    a deadline, which a CLI must never do. So this wait also reads the terminal's
    CURRENT ``output_generation`` and, once output has landed since the send
    (counter above the boundary) with the stamp still not past it, gives the stamp
    ``stamp_grace`` seconds to move. If it does not, the wait prints a warning on
    stderr, stops refusing readings and finishes on the frame-based rules above:
    the answer printed may then be the previous turn's, and the warning says so.
    While NOTHING has landed since the send (counter equal to the boundary) the
    refusal has no bound -- there is no turn to be done yet, and finishing on the
    previous frame there is exactly #735. The server counts only output that changed
    the screen, in the same units as the stamp and the boundary, so the terminal-mode
    codes an idle Antigravity CLI repeats do not count as output: a send that never
    reached the pane stays in this unbounded state instead of ending on the previous
    answer after the grace (#1486 review). The other side: a turn whose output leaves
    every row's text as it was is not seen as output either, so the wait times out on it
    (docs/inbox-delivery.md, Submit Confirmation). A counter BELOW the boundary cannot
    happen within one cao-server lifetime (the boundary was sampled from it), so
    it means the server restarted and its stamps no longer share the boundary's
    timeline; the wait warns and degrades at once instead of refusing every
    reading until the timeout.

    Omitted — or when the server reports no ``status_generation``, which is the
    case for an older cao-server and for event-inbox backends (herdr) whose status
    is derived on demand — the wait degrades to the frame-based behaviour above
    rather than hanging. ERROR is honoured regardless of generation: a dead
    provider is not a stale frame.

    ``read_status`` overrides only WHERE the status is read from, returning the
    same string ``GET /terminals/{id}`` puts in its ``status`` field. It exists so
    a terminal on a remote node - a `cao worker` reached through a cluster broker -
    is judged done by exactly this logic rather than by a second copy of it. The
    IDLE-versus-COMPLETED reasoning above is provider behaviour, not transport
    behaviour, so it must not be duplicated per transport.

    A failed poll is retried until ``timeout`` unless it is a 4xx (see
    ``_is_transient_poll_error``); the agent keeps working while the server or
    broker is briefly unavailable, and giving up on one 503 made ``cao session
    send`` drop a reply that was on its way (#1016).

    Raises click.ClickException on ERROR status, on a 4xx, or on timeout, which
    names the last failed poll if the final ones failed.
    """
    import click

    from cli_agent_orchestrator.utils.fleet import BrokerRequestError

    if idle_stable_polls < 1:
        raise click.ClickException(f"idle_stable_polls must be >= 1, got {idle_stable_polls}")

    start = time.time()
    consecutive_idle = 0
    observed_working = False
    # The turn-identity gate; switched off for the rest of this wait (with a
    # warning) when the stamp provably cannot or did not move -- see docstring.
    gate_engaged = min_generation is not None
    stamp_grace_started: Optional[float] = None
    # Why the most recent reading was refused by the gate, for the timeout
    # message: an operator who waited 300 s deserves to know the status never
    # moved past the previous turn, not just that time ran out.
    last_refusal: Optional[str] = None
    last_error: Optional[str] = None
    while True:
        elapsed = time.time() - start
        if elapsed > timeout:
            message = f"Timed out after {int(elapsed)}s waiting for terminal {terminal_id}"
            if last_error is not None:
                message += f"; the last poll failed: {last_error}"
            elif last_refusal is not None:
                message += f"; {last_refusal}"
            raise click.ClickException(message)
        try:
            generation: Optional[int] = None
            current_generation: Optional[int] = None
            if read_status is not None:
                # A transport override reports a status only; it cannot carry the
                # generation, so such a caller degrades to the frame-based wait.
                status = read_status(terminal_id)
            else:
                # Per-request timeout so a stalled server/network can't block past
                # the outer timeout budget (matches wait_until_terminal_status).
                resp = api_http.get(f"{API_BASE_URL}/terminals/{terminal_id}", timeout=5.0)
                resp.raise_for_status()
                payload = resp.json()
                payload = payload if isinstance(payload, dict) else {}
                status = payload.get("status")
                raw_generation = payload.get("status_generation")
                generation = raw_generation if isinstance(raw_generation, int) else None
                raw_current = payload.get("output_generation")
                current_generation = raw_current if isinstance(raw_current, int) else None
        except (api_http.exceptions.RequestException, BrokerRequestError) as e:
            if not _is_transient_poll_error(e):
                raise click.ClickException(f"Failed to poll terminal status: {e}")
            last_error = str(e)
            logger.debug(f"poll_until_done [{terminal_id}]: poll failed, retrying: {e}")
            time.sleep(polling_interval)
            continue
        last_error = None
        if (
            gate_engaged
            and min_generation is not None
            and generation is not None
            and generation <= min_generation
            and status != TerminalStatus.ERROR.value
        ):
            # Earned at or before the send's dispatch boundary: this describes
            # the frame the previous turn left, not the turn being waited on.
            # Not "done", and not evidence that this turn started either.
            if current_generation is not None and current_generation < min_generation:
                # The counter the boundary was sampled from has gone backwards:
                # the server restarted, and no stamp it issues from now on is
                # comparable with this boundary. Refusing on would wait out the
                # whole timeout for a turn that may well be finished.
                click.echo(
                    f"Warning: cao-server's output generation for terminal {terminal_id} "
                    f"is below this send's dispatch boundary (server restarted?); "
                    "cannot tell this turn's status from the previous one, waiting "
                    "on the frame instead.",
                    err=True,
                )
                gate_engaged = False
            elif current_generation is not None and current_generation > min_generation:
                # Output has landed since the send but the status was not
                # re-earned: a turn too fast for its PROCESSING to be sampled,
                # or a repaint of the previous frame while the worker starts.
                # Give the stamp ``stamp_grace`` to move, then stop refusing.
                now = time.time()
                if stamp_grace_started is None:
                    stamp_grace_started = now
                if now - stamp_grace_started < stamp_grace:
                    last_refusal = (
                        "output landed after the send but the status was not re-earned "
                        "for this turn"
                    )
                    consecutive_idle = 0
                    time.sleep(polling_interval)
                    continue
                click.echo(
                    f"Warning: terminal {terminal_id} produced output after the send "
                    f"but its status was not re-earned within {stamp_grace:g}s; "
                    "finishing on the current frame, which may still be the "
                    "previous turn's answer.",
                    err=True,
                )
                gate_engaged = False
            else:
                # Nothing has landed since the send (or the server does not say):
                # there is no turn to be done yet. Unbounded by design -- ending
                # here on the previous frame is #735 itself.
                last_refusal = (
                    "no output has landed since the send, so the status still "
                    "describes the previous turn"
                )
                consecutive_idle = 0
                time.sleep(polling_interval)
                continue
        last_refusal = None
        if status == TerminalStatus.COMPLETED.value:
            return
        if status == TerminalStatus.ERROR.value:
            raise click.ClickException("Terminal reached ERROR status")
        if status == TerminalStatus.IDLE.value:
            # Only count IDLE as progress toward "done" once we've seen the
            # agent actually start working — otherwise the idle-before-
            # processing window right after a send would return early with
            # empty output.
            if observed_working:
                consecutive_idle += 1
                if consecutive_idle >= idle_stable_polls:
                    return
        elif status in (
            TerminalStatus.PROCESSING.value,
            TerminalStatus.WAITING_USER_ANSWER.value,
        ):
            # The agent is actively working (or blocked on a prompt after
            # starting). Mark that it started and reset the idle streak so a
            # mid-turn idle flap can't accumulate. UNKNOWN is deliberately
            # NOT treated as "started": a terminal can report UNKNOWN before
            # it begins (no output yet / provider not registered / deferred
            # init), and counting it would let a subsequent stable idle
            # satisfy the gate and return early with empty output.
            observed_working = True
            consecutive_idle = 0
        else:
            # UNKNOWN or any other non-ready status: not evidence of work.
            # Reset the idle streak but do not flip observed_working.
            consecutive_idle = 0
        time.sleep(polling_interval)


def wait_for_initial_delivery(
    terminal_id: str,
    timeout: float,
    polling_interval: float = 1.0,
) -> dict:
    """Block until the server has settled the initial message this terminal was created with.

    ``POST /sessions`` with ``initial_message`` returns as soon as the terminal
    row exists; provider init, the send and its confirmation then run server-side
    (``terminal_service._schedule_deferred_init``). The outcome is persisted on
    the terminal row as ``initial_delivery`` -- ``pending`` until the worker has
    been observed working on the message, then ``delivered``, or ``failed`` with
    a ``kind`` and ``message`` -- so a client can wait for a durable verdict
    rather than inferring one from status samples, and so a cao-server restart
    (which sweeps a stranded ``pending`` to ``failed``/``interrupted``) cannot
    leave it waiting on a task that no longer exists. ``cao launch`` uses this
    for both ``--async`` (exit only once delivery is confirmed, or non-zero with
    the reason) and the synchronous headless run (start the task budget here).

    Returns the terminal payload once ``initial_delivery.state == "delivered"``.
    Raises ``click.ClickException`` when the delivery failed, when the terminal
    reached ERROR first (``deferred_init_failure`` carries the detail), on
    timeout, or on a 4xx from the poll. Any other request error (a connection
    error, a read timeout, a 5xx, or a reply that is not JSON) is retried until
    ``timeout``: the server is busy initializing and delivering while this runs,
    and giving up on one failed poll made ``cao launch --async`` exit non-zero
    for a task that was still going to be delivered (#882).
    """
    import click

    start = time.time()
    last_error: Optional[str] = None
    while True:
        elapsed = time.time() - start
        if elapsed > timeout:
            message = (
                f"Timed out after {int(elapsed)}s waiting for the initial message to be "
                f"delivered to terminal {terminal_id}; the server may still be initializing "
                "the provider. Inspect it with `cao terminal`."
            )
            if last_error is not None:
                message += (
                    f" The last poll failed ({last_error}), so the message may already "
                    "have been delivered."
                )
            raise click.ClickException(message)
        try:
            resp = api_http.get(f"{API_BASE_URL}/terminals/{terminal_id}", timeout=5.0)
            resp.raise_for_status()
            payload = resp.json()
        except api_http.exceptions.RequestException as e:
            if not _is_transient_poll_error(e):
                raise click.ClickException(f"Failed to poll terminal delivery state: {e}")
            last_error = str(e)
            logger.debug(f"wait_for_initial_delivery [{terminal_id}]: poll failed, retrying: {e}")
            time.sleep(polling_interval)
            continue
        last_error = None
        if not isinstance(payload, dict):
            payload = {}
        delivery = payload.get("initial_delivery")
        delivery = delivery if isinstance(delivery, dict) else {}
        state = delivery.get("state")
        if state == "delivered":
            return payload
        if state == "failed":
            kind = delivery.get("kind") or "failed"
            detail = delivery.get("message") or "no detail recorded"
            if kind in _KINDS_WRITTEN_BEFORE_THE_TASK_IS_TYPED:
                raise click.ClickException(
                    f"Initial message was not delivered to terminal {terminal_id} "
                    f"({kind}): {detail}"
                )
            # Every other kind, and any kind added later: the task may have been
            # typed, so do not say it was not delivered (#882).
            raise click.ClickException(
                f"Delivery of the initial message to terminal {terminal_id} was not "
                f"confirmed ({kind}): {detail}"
            )
        if payload.get("status") == TerminalStatus.ERROR.value:
            # The server persists the deferred-init failure (which sets ERROR)
            # before it writes the delivery verdict, so this poll can land in
            # between, including for a kind written after the task was typed.
            # Without a verdict, do not say it was not delivered (#882).
            failure = payload.get("deferred_init_failure")
            failure = failure if isinstance(failure, dict) else {}
            kind = failure.get("kind")
            detail = failure.get("message")
            raise click.ClickException(
                f"Terminal {terminal_id} reached ERROR; delivery of the initial message "
                "was not confirmed"
                + (f" ({kind})" if kind else "")
                + (f": {detail}" if detail else "")
            )
        time.sleep(polling_interval)


# Failed ``initial_delivery`` kinds the server writes only when nothing was typed
# into the pane. For these the CLI may say "was not delivered". For every other
# kind the task may have reached the agent, and a new kind is treated that way
# until it is listed here.
#
# - ``provider_exited``: the delivery guard refused the first send because the
#   provider process was gone (terminal_service, the ``task_dispatched`` False
#   branch; its text says "nothing was typed into the pane").
#
# Not listed, on purpose: ``provider_init_error`` and ``waiting_user_answer``
# are usually written before the send, but the handlers that write them also
# cover a failure after it. ``interrupted``, ``interrupted_init``,
# ``task_not_started``, ``provider_exited_after_dispatch`` and
# ``provider_error_after_delivery`` all describe a task that was or may have
# been typed.
_KINDS_WRITTEN_BEFORE_THE_TASK_IS_TYPED = frozenset({"provider_exited"})


def wait_until_terminal_status(
    terminal_id: str,
    target_status: Union[TerminalStatus, set],
    timeout: float = 30.0,
    polling_interval: float = 1.0,
) -> bool:
    """Wait until terminal reaches target status by polling GET /terminals/{id}.

    Args:
        terminal_id: Terminal to poll status for.
        target_status: A single TerminalStatus or a set of acceptable statuses.
        timeout: Maximum wait time in seconds.
        polling_interval: Seconds between polls.

    Returns:
        True if the terminal reached one of the target statuses within timeout.
    """
    if isinstance(target_status, TerminalStatus):
        target_values = {target_status.value}
    else:
        target_values = {s.value for s in target_status}

    logger.info(
        f"wait_until_terminal_status [{terminal_id}]: waiting for "
        f"{{{', '.join(target_values)}}}, timeout={timeout}s"
    )
    start_time = time.time()
    last_seen: Optional[str] = None
    poll_count = 0
    while time.time() - start_time < timeout:
        poll_count += 1
        try:
            response = api_http.get(f"{API_BASE_URL}/terminals/{terminal_id}", timeout=5.0)
            if response.status_code == 200:
                current_status = response.json().get("status")
                last_seen = current_status
                if current_status in target_values:
                    logger.info(
                        f"wait_until_terminal_status [{terminal_id}]: reached "
                        f"{current_status} after {poll_count} polls "
                        f"({time.time() - start_time:.1f}s)"
                    )
                    return True
        except Exception as e:
            logger.debug(
                f"wait_until_terminal_status [{terminal_id}] poll #{poll_count} error: {e}"
            )
        time.sleep(polling_interval)
    logger.warning(
        f"wait_until_terminal_status [{terminal_id}]: timeout after {timeout}s "
        f"(polls={poll_count}, last_seen={last_seen!r})"
    )
    return False
