"""The steering module: the only place that writes to CAO.

Writes exist behind five endpoints: ask a conductor, answer a waiting terminal, start a session,
and stop (plan then execute). ``CaoWriter`` is the one client that may send ``POST`` or ``DELETE``.
Every write re-reads CAO first and refuses when the world no longer matches what the user saw.

Nothing here logs a message body, an answer, a prompt, a working directory or a first message.
The stop audit line carries a session name, a terminal count and an outcome.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import re
import secrets
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import (
    Any,
    Callable,
    Dict,
    FrozenSet,
    Iterator,
    List,
    Mapping,
    Optional,
    Set,
    Tuple,
    TypedDict,
)

from . import prompts, tiering
from .cao import (
    CONNECT_TIMEOUT,
    READ_TIMEOUT,
    CaoClient,
    RequestExpired,
    cao_session_name,
    check_cao_name,
    check_terminal_id,
    extract_cao_detail,
)
from .errors import (
    ANSWER_IN_TERMINAL_MESSAGE,
    ANSWER_UNKNOWN_MESSAGE,
    ASK_UNKNOWN_MESSAGE,
    START_UNKNOWN_MESSAGE,
    TRANSPORT_CODES,
    ShelfError,
)
from .options import DEFAULTS, HostOptions
from .poller import HEALTH_INTERVAL, Poller
from .validation import (
    NAME_PATTERN,
    TERMINAL_ID_PATTERN,
    TERMINAL_ID_RE,
    Field,
    check_name,
    has_control,
    validate_object,
)

MODEL_ID_PATTERN = r"[A-Za-z0-9._:/-]+"
_KNOWN_PROVIDERS = frozenset(
    {
        "kiro_cli",
        "claude_code",
        "codex",
        "kimi_cli",
        "qwen_cli",
        "copilot_cli",
        "opencode_cli",
        "hermes",
        "cursor_cli",
        "antigravity_cli",
        "omp",
        "grok_cli",
        "mcode",
        "vibe",
        "mock_cli",
    }
)

log = logging.getLogger("cao_shelf.actions")

SENDER_ID = "cao-shelf"
PLAN_TTL_SECONDS = 300
MAX_PLANS = 20
MAX_STOP_TARGETS = 25
PROMPT_CACHE_SECONDS = 10.0


ANSWERED_SECONDS = 30.0  # a prompt answered within this time is not typed into again
MAX_ANSWERED = 256


def _gen(term: Mapping[str, Any], key: str) -> Optional[int]:
    raw = term.get(key)
    return raw if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0 else None


def _generations(term: Mapping[str, Any]) -> Tuple[Optional[int], Optional[int]]:
    """CAO's ``status_generation`` (the output generation the status was earned at) and
    ``output_generation`` (the current one). Both key the tail cache; only the first is part of
    the prompt token. Each is None for event-inbox backends and CAO servers without it."""
    return _gen(term, "status_generation"), _gen(term, "output_generation")


def _output_digest(output: str) -> str:
    """SHA-256 of the whole output CAO returned, not of the 20-line display tail, so two prompts
    that differ outside the shown lines get different tokens."""
    return hashlib.sha256(output.encode("utf-8", "surrogatepass")).hexdigest()[:32]


def _prompt_token(status_generation: Optional[int], digest: str) -> str:
    """``<status_generation or ->:<digest>``.

    The whole-output digest tells two prompts apart even when CAO keeps ``status_generation``
    from one waiting prompt to the next. ``output_generation`` is left out on purpose: it can
    move while the text stays the same (a provider read from raw output advances it on every
    chunk, and a screen provider does when a repaint is bigger than CAO's comparison budget),
    and the digest already covers the text. Counting it would make a provider that repaints
    while it waits impossible to answer.
    """
    return f"{'-' if status_generation is None else status_generation}:{digest}"


def _readable(tail: List[str]) -> bool:
    return any(line.strip() for line in tail)


# A write that CAO certainly did not type: the connection was refused or not made in time, before
# anything was sent, or CAO answered 4xx. Anything else (a read timeout, a reset or disconnect after
# the request went out, a 5xx, an unreadable answer) may have typed it, so the prompt counts as
# answered.
_REFUSED_4XX_CODES = frozenset({"cao_auth_required", "not_found"})


def _certainly_not_sent(err: ShelfError) -> bool:
    if err.not_sent or err.code in _REFUSED_4XX_CODES:
        return True
    status = (err.detail or {}).get("cao_status") if isinstance(err.detail, dict) else None
    return err.code == "cao_error" and isinstance(status, int) and 400 <= status < 500


def _late(text: str) -> ShelfError:
    """The refusal of a write whose checks ran out of time: nothing was sent (``cao_timeout``)."""
    late = ShelfError("cao_timeout", text)
    late.not_sent = True
    return late


def _least(*times: Optional[float]) -> Optional[float]:
    """The smallest of the times that are set; None when none is."""
    given = [t for t in times if t is not None]
    return min(given) if given else None


class _Within(TypedDict, total=False):
    within: float


def _past_checks(
    err: ShelfError, deadline: Optional[float], expiry: Optional[float], now: float
) -> bool:
    """True when a write's post (an ask's, an answer's input) was not sent because its check
    ``deadline`` had passed, and the deadline is the earlier bound (else the refusal is the
    expiry's own)."""
    if deadline is None or err.code != "request_expired" or now < deadline:
        return False
    return expiry is None or deadline <= expiry


def _bound(within: Optional[float]) -> _Within:
    """The ``within`` keyword of one CAO call, only when it has a bound: a call without one is
    made as it always was (a writer a host or a test supplies need not take ``within``)."""
    return {} if within is None else {"within": within}


def _no_answer(err: ShelfError) -> bool:
    """True when the write went out to CAO and CAO's answer did not come (a read timeout, or the
    connection was lost after the send): CAO may have done it (``result_unknown``). A refused
    connection or a connect that timed out proves nothing was sent; an HTTP answer is CAO's own."""
    return err.code in ("cao_timeout", "cao_unreachable") and not err.not_sent


PROFILE_CACHE_SECONDS = 60.0
START_RESULT_SECONDS = 600.0  # a retry inside this time gets the first launch's answer
MAX_START_RESULTS = 100
ASK_DELIVERY_ROWS = 20
START_READ_TIMEOUT = 30.0  # a Start's read wait when the host leaves ``start_wait_from_cao`` off
START_ALLOWANCE_READ_TIMEOUT = 5.0  # reading CAO's start allowance for one profile
# With the ``write_bounds`` option (Hermes): the reads an ask makes before its inbox post (the
# session, and each helper the poller has not read yet, up to 200) end within this time, or nothing
# is sent. So a host's deadline for an ask is an
# upper bound for the post: the post starts within this time plus one CAO call. Measured on the
# monotonic clock (``Actions(monotonic=...)``), never on the wall clock that dates caches and plans.
# The budget is checked before each read, and each read must end within the time left: its connect,
# its headers and its whole body (``within``), so a CAO that trickles its answer cannot stretch it.
ASK_CHECK_SECONDS = 24.0
# The checks an answer with a deadline makes before it types (RPC: the page's deadline): the wait
# for another answer to that terminal (``Actions._answer_lock``), the terminal and its whole output
# end within this time, and the input's send starts by it, or nothing is typed
# (``ANSWER_LATE_MESSAGE``). A host's deadline for such an
# answer counts this time, the input and a margin. Without a deadline (REST, Kiro Crew) the answer
# waits as long as it takes, as it always has.
ANSWER_CHECK_SECONDS = 24.0
ASK_LATE_MESSAGE = "CAO was too slow to check the session, so nothing was sent. Try again."
ANSWER_LATE_MESSAGE = (
    "Another answer to this terminal, or CAO, took too long, so nothing was typed. Read the "
    "question again before you answer."
)
# With ``write_bounds``: how long a stop waits for another stop of this backend to end
# (``Actions._stop_lock``; without it, as long as it takes). A stop
# that waits longer stops nothing (each session: ``failed``, "not stopped"); a host's deadline for
# a stop counts this wait. Once it holds the lock, the stop checks its plan's expiry again.
STOP_LOCK_WAIT_SECONDS = 30.0
# The longest one CAO call can take (its connect, and its read), and the create call's: with an
# expiry (a host door's write: ``served.expiry_of``), a call is made only when it can end by then,
# and it is given the time left (``within``), so all of a write is done when it expires. With
# ``start_wait_from_cao`` the create call's read is the Start wait instead (``Actions.start``), and
# its room is ``CONNECT_TIMEOUT`` plus that wait.
CALL_SECONDS = CONNECT_TIMEOUT + READ_TIMEOUT
START_CALL_SECONDS = CONNECT_TIMEOUT + START_READ_TIMEOUT
STOP_EXPIRED_MESSAGE = "not stopped: this stop ran out of its time before this session. Try again."
MAX_ENCODED_QUERY = 12000
WORKING_STATUSES = ("processing", "waiting_user_answer")

# How long the Shelf waits for CAO to answer a Start (host option ``start_wait_from_cao``). CAO
# owns the bound: it reports the allowance its own clients wait for ``POST /sessions``
# (src/cli_agent_orchestrator/utils/init_allowance.py) as ``start_allowance_seconds``, on
# ``GET /health`` for no profile and on ``GET /agents/profiles/{name}/start-allowance`` for one
# (CAO releases after 2.7.0). The Shelf adds only ``START_SETUP_MARGIN``.
FALLBACK_START_ALLOWANCE = 430  # a CAO that does not report it (2.7.0 or earlier); fixed
START_SETUP_MARGIN = 15  # this app's own margin for the request on its way to CAO and back
START_WAIT_SECONDS = 600.0  # how long the wait reported for a dialog's key stays its Start's
MAX_START_WAITS = 100


_STILL_STARTING_MESSAGE = (
    "CAO is still starting the session. It appears on the shelf if it starts; check the shelf "
    "before you start it again."
)

_GENERIC_START_MESSAGE = (
    "CAO refused to start the session. Check that the name is not already used, the "
    "working directory exists and the profile is installed."
)

# Anchored patterns built from each CAO raise site so that user-supplied values
# embedded in the detail string (session names, paths) cannot trigger a wrong match.
# terminal_service.py:3739
_RE_NAME_TAKEN = re.compile(r"^Session 'cao-[A-Za-z0-9_][A-Za-z0-9_-]*' already exists$")
# providers/manager.py:65,277
_RE_UNKNOWN_PROVIDER = re.compile(r"^Unknown provider type: [A-Za-z0-9_.-]+$")
# utils/paths.py:147
_RE_CANNOT_EXPAND = re.compile(r"^Cannot expand .+: no home directory for that user$")
# utils/paths.py:155-167,215,222,251,255-266 and others. A path is formatted with ``!r``, which
# quotes it with double quotes when it holds an apostrophe, so both paired quote styles match.
_RE_WORKING_DIR = re.compile(
    r"^(?:Working directory |Folder )"
    r"|^(['\"]).+\1 is a Windows path"
    r"|^(['\"]).+\2 leaves drive "
    r"|^(['\"]).+\3 is not a folder$"
)
# Agent names are put between single quotes without escaping, so a name can hold an apostrophe:
# each name field is ``.+`` between CAO's fixed literals, and the match is anchored at the start.
# providers/kiro_identity.py:220
_RE_KIRO_REFUSED = re.compile(
    r"^Kiro agent '.+' is refused: it is the agent a Kiro launch falls back to "
)
# providers/kiro_identity.py:233
_RE_KIRO_NOT_FOUND = re.compile(
    r"^Kiro agent '.+' was not found in any agent directory CAO searches "
)
# providers/kiro_identity.py:360-418: kiro-cli started, its header did not confirm the agent
_RE_KIRO_IDENTITY = re.compile(r"^Kiro agent identity not confirmed for '")
# providers/kiro_identity.py:402: kiro-cli started another agent (its fallback); the remedy CAO
# gives is ``cao install <expected> --provider kiro_cli``
_RE_KIRO_WRONG = re.compile(
    r"^Kiro started agent '.+' instead of '.+'\. kiro-cli falls back to its built-in agent "
)
# providers/kiro_capabilities.py:188
_RE_KIRO_MISSING_CLI = re.compile(
    r"^Kiro engine '[A-Za-z0-9_-]+' cannot start because 'kiro-cli' was not found\."
)
# providers/kiro_capabilities.py:196
_RE_KIRO_PROBE_TIMEOUT = re.compile(
    r"^Kiro capability probe for engine '[A-Za-z0-9_-]+' timed out after [0-9.]+s\.$"
)
# providers/kiro_capabilities.py:204
_RE_KIRO_PROBE_UNUSABLE = re.compile(
    r"^Kiro capability probe for engine '[A-Za-z0-9_-]+' returned unusable help output\.$"
)


# A provider's start that ran out of time. Each is a ``TimeoutError`` raised by the provider's
# ``initialize``; ``POST /sessions`` gives it as the detail, prefixed by "Failed to create
# session: " when it answers 500 (api/main.py ``create_session``).
_INIT_FAILED_PREFIX = r"^(?:Failed to create session: )?"
_AFTER = r" timed out after [0-9]+(?:\.[0-9]+)?(?:s| seconds)"
# providers/kiro_cli.py:825; the profile is formatted with ``!r``
_RE_KIRO_PROMPT_TIMEOUT = re.compile(
    _INIT_FAILED_PREFIX + r"Kiro CLI initialization timed out waiting for the agent prompt "
    r"\(engine=[A-Za-z0-9_-]+, profile=(['\"]).+\1\)$"
)
# CAO's name for the CLI in each raise site -> the provider, and whether its readiness wait follows
# provider_init_timeout (True) or is a fixed number of seconds in the provider (False).
_INIT_TIMEOUT_NAMES: Dict[str, Tuple[str, bool]] = {
    "Claude Code": ("claude_code", True),  # claude_code.py:1989
    "Codex": ("codex", True),  # codex.py:2735
    "Copilot": ("copilot_cli", False),  # copilot_cli.py:473, a 60 s loop
    "Cursor CLI": ("cursor_cli", True),  # cursor_cli.py:621 (it says 30 s; it waits T)
    "Grok CLI": ("grok_cli", True),  # grok_cli.py:755
    "Hermes": ("hermes", False),  # hermes.py:212, 120 s
    "Kimi CLI": ("kimi_cli", True),  # kimi_cli.py:2321, max(120, T)
    "MiniMax Code": ("mcode", True),  # minimax_code.py:530, max(120, T), "{:g}s"
    "Antigravity CLI": ("antigravity_cli", True),  # antigravity_cli.py:830, max(180, T)
    "Qwen Code": ("qwen_cli", True),  # qwen_cli.py:452, max(180, T)
    "OMP": ("omp", True),  # omp.py:188
    "Vibe": ("vibe", True),  # vibe_cli.py:292
    "OpenCode CLI": ("opencode_cli", False),  # opencode_cli.py:361, 120 s
    "mock_cli": ("mock_cli", False),  # mock_cli.py:96, 15 s
}
_RE_INIT_TIMEOUT = re.compile(
    _INIT_FAILED_PREFIX
    + "(?P<cli>"
    + "|".join(re.escape(n) for n in _INIT_TIMEOUT_NAMES)
    + ") initialization"
    + _AFTER
    # OpenCode goes on with ". Launch shell baseline ...", ". Pane tail: ..." (pane text)
    + r"(?:$|\. )"
)
# Before the CLI is launched: kiro_cli.py:757, copilot_cli.py:448, vibe_cli.py:280, claude_code.py,
# codex.py, cursor_cli.py, grok_cli.py, hermes.py, kimi_cli.py, omp.py, opencode_cli.py (all "{T}s"
# or "{T:g}s"), antigravity_cli.py:793, qwen_cli.py:415 ("10 seconds")
_RE_SHELL_TIMEOUT = re.compile(_INIT_FAILED_PREFIX + "Shell initialization" + _AFTER + "$")

# A Start sent again with the key of one whose CLI failed to start: CAO answers 424 with the first
# try's cause after a fixed prefix, and a fixed suffix when it kept the terminal's record
# (services/terminal_service.py ``_failed_replay_error``). Both are cut, so the cause is read as on
# the first try. CAO formats the terminal id and the key with ``!r``; neither can hold a quote.
_RE_REPLAY_PREFIX = re.compile(
    r"^terminal '[A-Za-z0-9_-]+' for idempotency_key '[A-Za-z0-9_-]+' failed to initialize: "
)
_REPLAY_RETAINED_SUFFIX = (
    "; its terminal record was retained because provider cleanup was deferred: delete it using "
    "this terminal_id"
)


def _replayed_cause(cao_detail: str) -> str:
    """The first try's cause in a keyed replay's 424 detail; any other detail as it is."""
    replay = _RE_REPLAY_PREFIX.match(cao_detail)
    if not replay:
        return cao_detail
    cause = cao_detail[replay.end() :]
    if cause.endswith(_REPLAY_RETAINED_SUFFIX):
        cause = cause[: -len(_REPLAY_RETAINED_SUFFIX)]
    return cause


def _not_ready_message(provider: str, follows_limit: bool, init_timeout: Optional[int]) -> str:
    if not follows_limit:
        return (
            f"The {provider} CLI started but did not become ready within its own start limit, "
            "which CAO's provider_init_timeout does not change. Check that the CLI works, or "
            "choose another provider."
        )
    now = f" (now {init_timeout} s)" if init_timeout else ""
    return (
        f"The {provider} CLI started but did not become ready within CAO's start limit. "
        f"Raise CAO's provider_init_timeout{now}, or choose another provider."
    )


def _classify_start_error(
    cao_body: bytes, request_provider: Optional[str], init_timeout: Optional[int] = None
) -> Tuple[str, str]:
    """Classify a CAO start error and return ``(reason, fixed_message)``.

    Matches anchored regexes from CAO's raise sites, never bare substrings. ``init_timeout`` is
    CAO's ``provider_init_timeout`` when /health said it; only that number enters a message.
    """
    cao_detail = extract_cao_detail(cao_body)
    if not isinstance(cao_detail, str) or not cao_detail:
        return "unknown", _GENERIC_START_MESSAGE
    cao_detail = _replayed_cause(cao_detail)

    if _RE_NAME_TAKEN.search(cao_detail):
        return "name_taken", "A session with that name already exists."

    if _RE_WORKING_DIR.search(cao_detail) or _RE_CANNOT_EXPAND.search(cao_detail):
        return "directory_missing", "The working directory does not exist or is not allowed."

    if _RE_UNKNOWN_PROVIDER.search(cao_detail):
        return "provider_invalid", "The chosen provider is not available in this CAO version."

    if _RE_KIRO_REFUSED.search(cao_detail):
        return (
            "profile_refused",
            "That profile is a Kiro fallback agent, which CAO does not launch. Choose a CAO "
            "profile that is not a Kiro fallback agent.",
        )

    if _RE_KIRO_NOT_FOUND.search(cao_detail) or _RE_KIRO_WRONG.search(cao_detail):
        return "profile_missing", "The agent profile is not installed for the provider."

    if _RE_KIRO_IDENTITY.search(cao_detail):
        return (
            "identity_unconfirmed",
            "The CLI started, but CAO could not confirm which agent is running. Check the "
            "agent profile, the kiro-cli version and the pane width, then retry.",
        )

    # The capability probe runs before kiro-cli starts: these mean the CLI did not start.
    if (
        _RE_KIRO_MISSING_CLI.search(cao_detail)
        or _RE_KIRO_PROBE_TIMEOUT.search(cao_detail)
        or _RE_KIRO_PROBE_UNUSABLE.search(cao_detail)
    ):
        provider = request_provider if request_provider in _KNOWN_PROVIDERS else None
        if provider:
            return (
                "provider_failed",
                f"The {provider} CLI did not start. Check that the CLI is installed"
                " and working.",
            )
        return (
            "provider_failed",
            "The agent CLI did not start. With no provider chosen, CAO uses "
            "the profile's provider or kiro_cli.",
        )

    if _RE_KIRO_PROMPT_TIMEOUT.search(cao_detail):
        return "provider_not_ready", _not_ready_message("kiro_cli", True, init_timeout)

    found = _RE_INIT_TIMEOUT.search(cao_detail)
    if found:
        provider, follows_limit = _INIT_TIMEOUT_NAMES[found.group("cli")]
        return "provider_not_ready", _not_ready_message(provider, follows_limit, init_timeout)

    if _RE_SHELL_TIMEOUT.search(cao_detail):
        return (
            "provider_not_ready",
            "The terminal's shell did not become ready, so CAO did not start the CLI. Check "
            "that a new terminal opens a working shell, then start again.",
        )

    return "unknown", _GENERIC_START_MESSAGE


# ------------------------------------------------------------------------------- the write client
class CaoWriter(CaoClient):
    """``CaoClient`` plus the four write calls. Used only from this module."""

    ALLOWED_METHODS: FrozenSet[str] = frozenset({"GET", "POST", "DELETE"})

    @staticmethod
    def _fits(text: str) -> None:
        if len(urllib.parse.quote(text)) > MAX_ENCODED_QUERY:
            raise ShelfError("invalid_request", "the text is too long to send to CAO")

    def post_inbox_message(
        self, receiver_id: str, sender_id: str, message: str, *, within: Optional[float] = None
    ) -> int:
        rid = check_terminal_id(receiver_id)
        self._fits(message)
        data = self._request(
            "POST",
            f"/terminals/{rid}/inbox/messages",
            {"sender_id": sender_id, "message": message},
            within=within,
        )
        mid = data.get("message_id") if isinstance(data, dict) else None
        if isinstance(mid, bool) or not isinstance(mid, int):
            raise ShelfError("cao_incompatible", "CAO did not return a message id")
        return mid

    def post_input(self, terminal_id: str, message: str, *, within: Optional[float] = None) -> None:
        """Type ``message`` into a terminal (what ``answer_user_prompt`` does)."""
        tid = check_terminal_id(terminal_id)
        self._fits(message)
        data = self._request("POST", f"/terminals/{tid}/input", {"message": message}, within=within)
        if not isinstance(data, dict) or data.get("success") is not True:
            raise ShelfError("cao_error", "CAO did not accept the input")

    def create_session(
        self,
        *,
        agent_profile: str,
        provider: Optional[str],
        session_name: Optional[str],
        working_directory: str,
        initial_message: Optional[str],
        idempotency_key: str,
        model: Optional[str] = None,
        within: Optional[float] = None,
        read_timeout: float = START_READ_TIMEOUT,
    ) -> Dict[str, Any]:
        for text in (agent_profile, working_directory, initial_message or ""):
            self._fits(text)
        if model is not None:
            self._fits(model)
        query = {
            "agent_profile": agent_profile,
            "provider": provider,
            "session_name": cao_session_name(session_name) if session_name else None,
            "working_directory": working_directory,
            "idempotency_key": idempotency_key,
            "model": model,
        }
        body = {"initial_message": initial_message} if initial_message else None
        data = self._request(
            "POST", "/sessions", query, body=body, read_timeout=read_timeout, within=within
        )
        if not isinstance(data, dict) or not isinstance(data.get("id"), str):
            raise ShelfError("cao_incompatible", "CAO did not describe the new session")
        return data

    def delete_session(self, cao_name: str, *, within: Optional[float] = None) -> None:
        """End one session. The name is always the canonical ``cao-<name>``."""
        name = check_cao_name(cao_name)
        data = self._request("DELETE", f"/sessions/{name}", within=within)
        if not isinstance(data, dict) or data.get("success") is not True:
            raise ShelfError("cao_error", "CAO did not confirm the stop")


WriterFactory = Callable[[str, Callable[[str, str], None]], CaoWriter]


@dataclass
class _PlanSession:
    terminal_ids: Set[str]
    last_active: str


@dataclass
class _Plan:
    scope: str
    expires_at: float
    sessions: Dict[str, _PlanSession]
    consumed: Set[str] = field(default_factory=set)


# ------------------------------------------------------------------------------- request shapes
ASK = {
    "message": Field("str", required=True, min_len=1, max_len=8000),
    "conductor_id": Field("str", required=True, pattern=TERMINAL_ID_PATTERN),
}
# What the page read with the prompt:
# "<status_generation or ->:<sha256 of the whole output, 32 hex>".
PROMPT_TOKEN_PATTERN = r"(?:[0-9]{1,20}|-):[0-9a-f]{32}"
ANSWER = {
    "answer": Field("str", required=True, min_len=1, max_len=2000),
    "expect_status": Field("enum", required=True, choices=("waiting_user_answer",)),
    "prompt_token": Field("str", required=True, pattern=PROMPT_TOKEN_PATTERN),
}
IDEMPOTENCY_KEY_PATTERN = r"[A-Za-z0-9_-]{16,64}"
START = {
    # chosen by the page once per dialog and kept across retries; the backend never invents one
    "idempotency_key": Field("str", required=True, pattern=IDEMPOTENCY_KEY_PATTERN),
    "name": Field("str", pattern=NAME_PATTERN),
    "agent_profile": Field("str", required=True, min_len=1, max_len=200),
    "provider": Field("str", nullable=True, max_len=64, pattern=r"[A-Za-z0-9_.-]*"),
    "working_directory": Field("str", required=True, min_len=1, max_len=4096),
    "message": Field("str", nullable=True, max_len=8000),
    "model": Field("str", nullable=True, max_len=128, pattern=MODEL_ID_PATTERN),
}
STOP_PLAN = {
    "scope": Field("enum", required=True, choices=("stale", "named")),
    "sessions": Field(
        "array",
        items=Field("str", pattern=NAME_PATTERN),
        min_items=1,
        max_items=MAX_STOP_TARGETS,
        too_many=True,
    ),
}
_STOP_ITEM = {
    "name": Field("str", required=True, pattern=NAME_PATTERN),
    "last_active": Field("str", required=True, min_len=0, max_len=64),
    "acknowledge_working": Field("bool"),
}
STOP_EXECUTE = {
    "plan_id": Field("str", required=True, min_len=1, max_len=100),
    "sessions": Field(
        "array",
        required=True,
        items=Field("object", spec=_STOP_ITEM),
        min_items=1,
        max_items=MAX_STOP_TARGETS,
        too_many=True,
    ),
}


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _text_ok(*values: Optional[str]) -> None:
    for value in values:
        if value is not None and has_control(value):
            raise ShelfError("invalid_request", "control characters are not allowed")


class Actions:
    def __init__(
        self,
        poller: Poller,
        settings: Callable[[], Dict[str, Any]],
        writer_factory: WriterFactory,
        *,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        options: HostOptions = DEFAULTS,
    ) -> None:
        self._poller = poller
        # the host's options (``options.HostOptions``): ``result_unknown``, ``write_bounds``,
        # ``start_wait_from_cao``, ``start_error_reasons`` and ``screen_prompts`` are read here;
        # all off, the writes are Kiro Crew's as they always were
        self._options = options
        self._settings = settings
        self._factory = writer_factory
        # ``clock`` dates caches, plans and answers; ``monotonic`` measures an operation's budget
        self._clock = clock
        self._monotonic = monotonic
        self._started: Dict[Tuple[str, str], Tuple[float, Dict[str, Any]]] = {}
        # (idempotency key, profile) -> (when, the Start wait reported for it): a Start with that
        # key waits exactly what its page was told, so the page never gives up first
        self._start_waits: Dict[Tuple[str, str], Tuple[float, int]] = {}
        self._lock = threading.Lock()
        self._stop_lock = threading.Lock()
        self._plans: Dict[str, _Plan] = {}
        # terminal id -> (read at, generations, tail, output digest, is_screen)
        self._tails: Dict[
            str, Tuple[float, Tuple[Optional[int], Optional[int]], List[str], str, bool]
        ] = {}
        # (terminal id, token) -> answered at: each answered prompt, kept ANSWERED_SECONDS
        self._answered: Dict[Tuple[str, str], float] = {}
        # one answer at a time per terminal: terminal id -> (lock, number of callers using it).
        # An entry goes only when no caller uses it, so two callers always share one lock.
        self._answer_locks: Dict[str, Tuple[threading.Lock, int]] = {}
        self._profiles: Optional[Tuple[float, List[Dict[str, Any]]]] = None
        # screen mode availability: None = unknown, False = CAO returned 422
        self._screen_avail: Optional[bool] = None
        self._screen_avail_at: float = 0.0
        self._screen_avail_identity: Optional[Tuple[Optional[str], Optional[str]]] = None

    def _writer(self) -> CaoWriter:
        return self._factory(self._settings()["cao_url"], self._poller.observe)

    def _writer_until(self, expiry: Optional[float]) -> CaoWriter:
        """A writer for one write. With an ``expiry`` (see ``_room``) every CAO call of it carries
        that absolute deadline, on this clock, to its send (Copilot 5064659207): a call that
        could not start by it, or whose connect ended after it, sends nothing."""
        writer = self._writer()
        if expiry is not None:
            writer.monotonic, writer.end = self._monotonic, expiry
        return writer

    def _now(self) -> datetime:
        return datetime.fromtimestamp(self._clock(), tz=timezone.utc)

    # ------------------------------------------------------------------------------------- ask
    def ask(self, name: str, body: Any, *, expiry: Optional[float] = None) -> Dict[str, Any]:
        """Post the message to the session's conductor. ``expiry``: see ``_room``."""
        check_name(name)
        req = validate_object(body, ASK)
        _text_ok(req["message"])
        bounded = self._options.write_bounds
        deadline = self._monotonic() + ASK_CHECK_SECONDS if bounded else None

        def within() -> Optional[float]:
            budget = None if deadline is None else self._time_left(deadline)
            return _least(budget, self._room(expiry))

        writer = self._writer_until(expiry)
        try:
            data = writer.get_session(cao_session_name(name), **_bound(within()))
            rows = [r for r in data["terminals"] if _valid_id(r)]
            if not rows:
                raise ShelfError("not_found", "that session has no terminals")
            conductor = self._conductor_of(writer, rows, within)
        except ShelfError as err:
            if err.code == "cao_timeout" and deadline is not None:
                self._time_left(deadline)  # the budget ran out during a read: the same refusal
            raise
        if conductor is None:
            raise ShelfError(
                "conflict_changed",
                "this session has no conductor (it was deleted), so there is nobody to ask",
                detail={"conductor_id": None},
            )
        if conductor != req["conductor_id"]:
            raise ShelfError(
                "conflict_changed",
                "this session changed, reload",
                detail={"conductor_id": conductor},
            )
        if deadline is not None:
            self._time_left(deadline)
        try:
            with self._sent_by(writer, deadline, expiry, ASK_LATE_MESSAGE):
                message_id = writer.post_inbox_message(
                    conductor, SENDER_ID, req["message"], **_bound(self._room(expiry))
                )
        except ShelfError as err:
            if not (self._options.result_unknown and _no_answer(err)):
                raise
            self._poller.invalidate(name)
            raise ShelfError("result_unknown", ASK_UNKNOWN_MESSAGE) from None
        self._poller.invalidate(name)
        return {
            "accepted": True,
            "terminal_id": conductor,
            "message_id": message_id,
            "delivery": self._delivery(writer, conductor, message_id, expiry),
        }

    def model_honored_of(self, terminal_id: str, model: str) -> Optional[bool]:
        """Whether CAO applied *model* to this terminal, read from CAO now. Reads only.

        None when CAO does not say (``model_honored`` is not a bool, as from a CAO without the
        field) or the read fails: a retry that only rebuilds a lost answer must not fail on this
        read, and a CAO that says nothing must not give a warning. False when the terminal runs
        another model (CAO records the model it launched): a same-key retry with a changed model
        finds the first session, which does not run the requested model."""
        try:
            term = self._writer().get_terminal(terminal_id)
        except ShelfError:
            return None
        got = term.get("model_honored")
        if not isinstance(got, bool):
            return None
        if term.get("model") != model:
            return False
        return got

    def conductor_of_session(self, name: str) -> Optional[str]:
        """The conductor of a session read from CAO now, or None when it has none.

        ``not_found`` when the session is gone or has no terminals. Reads only."""
        writer = self._writer()
        data = writer.get_session(cao_session_name(check_name(name)))
        rows = [r for r in data["terminals"] if _valid_id(r)]
        if not rows:
            raise ShelfError("not_found", "that session has no terminals")
        return self._conductor_of(writer, rows)

    @contextlib.contextmanager
    def _sent_by(
        self, writer: CaoWriter, deadline: Optional[float], expiry: Optional[float], late_text: str
    ) -> Iterator[None]:
        """The post of a write with a check ``deadline`` (an ask's, an answer's input) must start
        its send by it (Copilot 5071032123, 5071389570): a pause after the last check, or a
        connect that ends after it, sends nothing, refused with ``late_text`` (an earlier expiry
        keeps its own refusal). Only the send: the answer keeps its own time, and the cutoff is
        cleared after the post. No deadline (default ``HostOptions``): nothing is set."""
        if deadline is None:
            yield
            return
        writer.monotonic, writer.send_by = self._monotonic, deadline
        try:
            yield
        except ShelfError as err:
            if _past_checks(err, deadline, expiry, self._monotonic()):
                raise _late(late_text) from None
            raise
        finally:
            writer.send_by = None  # a read after the post is not cut by it

    def _room(self, expiry: Optional[float], seconds: float = CALL_SECONDS) -> Optional[float]:
        """The seconds a CAO call of a write with an ``expiry`` (monotonic: a host door's write,
        ``served.expiry_of``) may take, None without one. A call that can take ``seconds`` is made
        only when it can end by the expiry (else ``request_expired``: it is not made, and nothing
        after it), and it is given the time left (``within``), so it ends by then."""
        if expiry is None:
            return None
        left = expiry - self._monotonic()
        if left < seconds:
            raise RequestExpired()
        return left

    def _time_left(self, deadline: float, late_text: str = ASK_LATE_MESSAGE) -> float:
        """The seconds the checks of an ask (or of an answer with a budget) have left; none left:
        refused with ``late_text``, and nothing is sent."""
        left = deadline - self._monotonic()
        if left <= 0:
            raise _late(late_text)
        return left

    def _conductor_of(
        self,
        writer: CaoWriter,
        rows: List[Dict[str, Any]],
        within: Optional[Callable[[], Optional[float]]] = None,
    ) -> Optional[str]:
        """The conductor of these rows, never a helper. Every caller of these rows that the poller
        has not read yet is read here: ``pick_conductor`` takes a missing caller for "no caller",
        so one unread helper row would be named conductor. A failed read raises, and nothing is
        sent. With ``within`` (an ask's: its budget and its expiry), each read starts only with
        time left (else it raises) and must end within it (its headers and whole body too)."""
        callers = dict(self._poller.caller_ids())
        for row in rows:
            tid = str(row["id"])
            if tid not in callers:
                got = writer.get_terminal(tid, **_bound(None if within is None else within()))
                caller = got.get("caller_id")
                is_id = isinstance(caller, str) and _valid_text_id(caller)
                callers[tid] = caller if is_id else None
        return tiering.pick_conductor(rows, callers, self._poller.role_live_ids())

    def _delivery(
        self, writer: CaoWriter, conductor: str, message_id: int, expiry: Optional[float]
    ) -> str:
        """What CAO did with the message: ``delivered``, ``pending`` (queued until the conductor is
        idle), ``failed``, or ``unknown`` when the row cannot be read back (or, with an expiry, not
        by then: the answer then still comes before the page stops waiting)."""
        try:
            rows = writer.inbox_messages(
                conductor, limit=ASK_DELIVERY_ROWS, order="desc", **_bound(self._room(expiry))
            )
        except ShelfError:
            return "unknown"
        for row in rows:
            if row.get("id") == message_id:
                status = row.get("status")
                return status if status in ("pending", "delivered", "failed") else "unknown"
        return "unknown"

    # ------------------------------------------------------------------- screen mode
    def _should_try_screen(self) -> bool:
        """Whether to attempt ``mode=screen`` on the next output read."""
        with self._lock:
            if self._screen_avail is None:
                return True
            if self._screen_avail:
                return True
            now = self._clock()
            if now - self._screen_avail_at > HEALTH_INTERVAL:
                return True
            if self._poller.cao_identity() != self._screen_avail_identity:
                return True
            return False

    def _mark_screen(self, available: bool) -> None:
        with self._lock:
            self._screen_avail = available
            self._screen_avail_at = self._clock()
            self._screen_avail_identity = self._poller.cao_identity()

    # --------------------------------------------------------------------------------- prompt
    def prompt(self, terminal_id: str) -> Dict[str, Any]:
        tid = check_terminal_id(terminal_id)
        writer = self._writer()
        term = writer.get_terminal(tid)
        status = tiering._status(term.get("status"))
        raw_provider = term.get("provider")
        provider = raw_provider if isinstance(raw_provider, str) else ""
        gens = _generations(term)
        tail: List[str] = []
        digest = ""
        is_screen = False
        if status in ("waiting_user_answer", "error"):
            tail, digest, is_screen = self._tail(writer, tid, gens)
        waiting = status == "waiting_user_answer"
        # ``screen_prompts`` only (``is_screen`` is never true without it): the question of a
        # recognised Claude Code dialog, and the forms a typed answer answers wrongly
        seen: Dict[str, Any] = {"suggested": [], "question": None, "answer_in_terminal": None}
        if waiting:
            seen = (
                prompts.read_screen(tail, provider)
                if is_screen
                else {**seen, "suggested": prompts.suggest(tail, provider)}
            )
        answerable = waiting and _readable(tail)
        reply: Dict[str, Any] = {
            "terminal_id": tid,
            "status": status,
            "provider": provider,
            "tail": tail,
            "suggested": seen["suggested"],
            "prompt_token": _prompt_token(gens[0], digest) if answerable else None,
        }
        for key in ("question", "answer_in_terminal"):
            if seen[key] is not None:
                reply[key] = seen[key]
        return reply

    def _tail(
        self, writer: CaoWriter, tid: str, gens: Tuple[Optional[int], Optional[int]]
    ) -> Tuple[List[str], str, bool]:
        """The cleaned tail and the output digest, cached 10 s and never past a change of
        either generation (without generations, only the 10 s hold)."""
        now = self._clock()
        with self._lock:
            for key in [
                k for k, (at, _, _, _, _) in self._tails.items() if now - at > PROMPT_CACHE_SECONDS
            ]:
                del self._tails[key]
            hit = self._tails.get(tid)
        if hit is not None and hit[1] == gens:
            return list(hit[2]), hit[3], hit[4]
        tail, digest, is_screen = self._fresh_tail(writer, tid)
        with self._lock:
            if len(self._tails) >= 64:
                self._tails.clear()
            self._tails[tid] = (now, gens, tail, digest, is_screen)
        return list(tail), digest, is_screen

    def _fresh_tail(
        self,
        writer: CaoWriter,
        tid: str,
        within: Optional[Callable[[], Optional[float]]] = None,
    ) -> Tuple[List[str], str, bool]:
        """The cleaned tail, the output digest and whether it was read with ``mode=screen``.
        ``within`` gives the seconds each read may take (an answer's checks with a budget)."""

        def bound() -> _Within:
            return _bound(None if within is None else within())

        if self._options.screen_prompts and self._should_try_screen():
            try:
                output = writer.get_output(tid, "screen", **bound())
                self._mark_screen(True)
                return prompts.clean_screen(output), _output_digest(output), True
            except ShelfError as err:
                detail = err.detail if isinstance(err.detail, dict) else {}
                if err.code == "cao_error" and detail.get("cao_status") == 422:
                    self._mark_screen(False)
                else:
                    raise
        output = writer.get_output(tid, "full", **bound())
        return prompts.clean_tail(output), _output_digest(output), False

    @contextlib.contextmanager
    def _answer_lock(
        self, tid: str, left: Callable[[], Optional[float]] = lambda: None
    ) -> Iterator[None]:
        """Hold the terminal's answer lock. Like CAO's ``_hold_prompt_answer_lock``: the entry is
        counted under ``self._lock`` before the caller waits on it, and removed only when the
        last caller leaves, so it is never swapped for a new lock while someone waits on it.
        ``left`` gives the time the wait may take (None: no limit); it ends by then: refused (by
        ``left`` itself when its time ran out), nothing typed."""
        with self._lock:
            lock, users = self._answer_locks.get(tid, (threading.Lock(), 0))
            self._answer_locks[tid] = (lock, users + 1)
        try:
            wait = left()
            if wait is None:
                with lock:
                    yield
            else:
                if not lock.acquire(timeout=wait):
                    left()  # another answer held it all the time: the budget's or the expiry's
                    raise _late(ANSWER_LATE_MESSAGE)
                try:
                    yield
                finally:
                    lock.release()
        finally:
            with self._lock:
                _, users = self._answer_locks[tid]
                if users == 1:
                    del self._answer_locks[tid]
                else:
                    self._answer_locks[tid] = (lock, users - 1)

    def _recently_answered(self, tid: str, token: str, now: float) -> bool:
        with self._lock:
            at = self._answered.get((tid, token))
            return at is not None and now - at < ANSWERED_SECONDS

    def _record_answer(self, tid: str, token: str, now: float) -> None:
        """Keep each answered (terminal, token) until it expires. Answering B does not forget A:
        a screen that comes back byte-identical to A within the window still gets
        ``already_answered`` (Copilot on 0b429739)."""
        with self._lock:
            for key in [k for k, at in self._answered.items() if now - at >= ANSWERED_SECONDS]:
                del self._answered[key]
            while len(self._answered) >= MAX_ANSWERED:  # still full: drop the oldest, not all
                del self._answered[min(self._answered, key=self._answered.__getitem__)]
            self._answered[(tid, token)] = now

    # --------------------------------------------------------------------------------- answer
    def answer(
        self,
        terminal_id: str,
        body: Any,
        *,
        within: Optional[float] = None,
        expiry: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Type an answer, but only into the prompt the page showed, and only once.

        ``prompt_token`` is what ``prompt()`` returned. Under a per-terminal lock, the terminal
        and its whole output are read again, uncached. The answer is refused with
        ``prompt_changed`` when the token no longer matches (another question, the same text at a
        later generation, or no readable text), and with ``already_answered`` when this token was
        answered in the last ``ANSWERED_SECONDS``. Only the time between this read and CAO's
        ``/input`` is left unguarded. A send that CAO may have typed counts as answered.

        ``within``: the seconds the checks before the input may take, from now (a host door with a
        deadline: ``ANSWER_CHECK_SECONDS``): the wait for another answer to the terminal and each
        read end by then, and the input's send starts by then, or the answer is refused with
        ``ANSWER_LATE_MESSAGE`` and nothing typed. ``expiry``: see ``_room``; each CAO call of the
        answer, the input too, ends by it.
        """
        tid = check_terminal_id(terminal_id)
        req = validate_object(body, ANSWER)
        _text_ok(req["answer"])
        CaoWriter._fits(req["answer"])  # a bad answer is a 400 whatever the terminal shows
        deadline = None if within is None else self._monotonic() + within

        def left() -> Optional[float]:
            budget = None if deadline is None else self._time_left(deadline, ANSWER_LATE_MESSAGE)
            return _least(budget, self._room(expiry))

        writer = self._writer_until(expiry)
        with self._answer_lock(tid, left):
            term = writer.get_terminal(tid, **_bound(left()))
            status = tiering._status(term.get("status"))
            if status != "waiting_user_answer":
                raise ShelfError(
                    "not_waiting", "that terminal is no longer waiting", detail={"status": status}
                )
            tail, digest, is_screen = self._fresh_tail(writer, tid, left)
            token = _prompt_token(_generations(term)[0], digest)
            now = self._clock()
            if req["prompt_token"] != token or not _readable(tail):
                with self._lock:
                    self._tails.pop(tid, None)
                raise ShelfError(
                    "prompt_changed",
                    "the prompt changed since it was read; read it again before answering",
                )
            provider = term.get("provider")
            form = (
                prompts.read_screen(tail, provider)["answer_in_terminal"]
                if is_screen and isinstance(provider, str)
                else None
            )
            if form is not None:
                # typing into these forms gives a wrong answer (recorded on 2.1.358): nothing is
                # typed and the prompt is not counted as answered
                raise ShelfError(
                    "answer_in_terminal", ANSWER_IN_TERMINAL_MESSAGE, detail={"form": form}
                )
            if self._recently_answered(tid, token, now):
                raise ShelfError(
                    "already_answered", "that prompt was answered moments ago; nothing was sent"
                )
            left()  # the checks ended by the budget's end, or nothing is typed
            typing = self._room(expiry)  # the input ends by the expiry, or is not sent
            try:
                with self._sent_by(writer, deadline, expiry, ANSWER_LATE_MESSAGE):
                    # typed input; never the inbox route
                    writer.post_input(tid, req["answer"], **_bound(typing))
            except ShelfError as err:
                if self._options.result_unknown and _no_answer(err):
                    # the page lets this prompt be answered again on this reply, so the guard
                    # counts from when the failure came: a reply that trickled in for longer than
                    # ANSWERED_SECONDS would leave none (Copilot 5083180540)
                    self._record_answer(tid, token, self._clock())
                    raise ShelfError("result_unknown", ANSWER_UNKNOWN_MESSAGE) from None
                if not _certainly_not_sent(err):
                    self._record_answer(tid, token, now)
                raise
            except Exception:
                self._record_answer(tid, token, now)
                raise
            self._record_answer(tid, token, now)
            with self._lock:
                self._tails.pop(tid, None)
        return {"delivered": True, "terminal_id": tid}

    # -------------------------------------------------------------------------------- profiles
    def profiles(self) -> Dict[str, Any]:
        now = self._clock()
        with self._lock:
            cached = self._profiles
        if cached is not None and now - cached[0] < PROFILE_CACHE_SECONDS:
            return self._profiles_reply(cached[1])
        out = []
        for row in self._writer().list_profiles():
            desc = row.get("description")
            provider = row.get("provider")
            out.append(
                {
                    "name": row["name"][:200],
                    "description": desc[:300] if isinstance(desc, str) else "",
                    "provider": provider if isinstance(provider, str) else None,
                }
            )
        with self._lock:
            self._profiles = (now, out)
        return self._profiles_reply(out)

    def _profiles_reply(self, rows: List[Dict[str, Any]]) -> Dict[str, Any]:
        if not self._options.start_wait_from_cao:
            return {"profiles": rows}
        return {"profiles": rows, "start_timeout_seconds": self.start_timeout()}

    def profile_start_timeout(
        self, agent_profile: str, idempotency_key: Optional[str] = None
    ) -> Dict[str, Any]:
        """``{"start_timeout_seconds": n}`` for a Start of ``agent_profile``: how long the Start
        waits (CAO's allowance for that profile plus ``START_SETUP_MARGIN``). A page asks this
        right before each Start and waits longer than ``n``. Given the dialog's
        ``idempotency_key``, the Start with that key waits exactly ``n``. When CAO's allowance
        cannot be read this raises (the page then does not send the Start); it never answers
        the server-wide wait for a profile whose own could not be read."""
        if not isinstance(agent_profile, str) or not 1 <= len(agent_profile) <= 200:
            raise ShelfError("invalid_request", "agent_profile must be 1 to 200 characters")
        _text_ok(agent_profile)
        if idempotency_key is not None and not (
            isinstance(idempotency_key, str)
            and re.fullmatch(IDEMPOTENCY_KEY_PATTERN, idempotency_key)
        ):
            raise ShelfError("invalid_request", "idempotency_key is not valid")
        seconds = self._profile_start_timeout(agent_profile)
        if idempotency_key is not None:
            now = self._clock()
            with self._lock:
                for key in [
                    k for k, (at, _) in self._start_waits.items() if now - at > START_WAIT_SECONDS
                ]:
                    del self._start_waits[key]
                if len(self._start_waits) >= MAX_START_WAITS:
                    oldest = min(self._start_waits, key=lambda k: self._start_waits[k][0])
                    del self._start_waits[oldest]
                self._start_waits[(idempotency_key, agent_profile)] = (now, seconds)
        return {"start_timeout_seconds": seconds}

    def start_timeout(self) -> int:
        """The server-wide Start wait (``/profiles``' ``start_timeout_seconds``): CAO's
        ``start_allowance_seconds`` from the poller's last health read, or
        ``FALLBACK_START_ALLOWANCE`` when no read has said it, plus ``START_SETUP_MARGIN``."""
        allowance = self._poller.start_allowance()
        return (allowance or FALLBACK_START_ALLOWANCE) + START_SETUP_MARGIN

    def _profile_start_timeout(self, agent_profile: str, writer: Optional[CaoWriter] = None) -> int:
        if self._poller.start_allowance() is None:
            # a CAO whose /health does not say it (2.7.0 or earlier, or none read yet) has no
            # per-profile route either: the fixed fallback
            return FALLBACK_START_ALLOWANCE + START_SETUP_MARGIN
        reader = writer if writer is not None else self._writer()
        allowance = reader.profile_allowance(agent_profile, START_ALLOWANCE_READ_TIMEOUT)
        return allowance + START_SETUP_MARGIN

    def _start_wait(
        self, idempotency_key: str, agent_profile: str, writer: Optional[CaoWriter] = None
    ) -> int:
        """The wait reported for this dialog's key and profile, or (a caller that did not ask)
        CAO's allowance read now (with ``writer``: the Start's, so a write's expiry bounds it).
        Raises, before anything is sent, when it cannot be read."""
        now = self._clock()
        with self._lock:
            reported = self._start_waits.get((idempotency_key, agent_profile))
        if reported is not None and now - reported[0] <= START_WAIT_SECONDS:
            return reported[1]
        return self._profile_start_timeout(agent_profile, writer)

    # ---------------------------------------------------------------------------------- start
    def start(self, body: Any, *, expiry: Optional[float] = None) -> Dict[str, Any]:
        """Create one session; the same key and request again get the first answer. ``expiry``:
        see ``_room``."""
        req = validate_object(body, START)
        _text_ok(req.get("name"), req["agent_profile"], req["working_directory"])
        provider = req.get("provider") or None
        model = req.get("model") or None
        fingerprint = json.dumps(
            [
                req.get("name"),
                req["agent_profile"],
                provider,
                req["working_directory"],
                req.get("message") or None,
                model,
            ],
            sort_keys=True,
        )
        memo = (req["idempotency_key"], fingerprint)
        now = self._clock()
        with self._lock:
            for key in [
                k for k, (at, _) in self._started.items() if now - at > START_RESULT_SECONDS
            ]:
                del self._started[key]
            first = self._started.get(memo)
        if first is not None:
            return dict(first[1])  # the browser retried: this is the first launch's answer
        # the writer first: building it resolves ``localhost``, and the room is what is left after
        writer = self._writer_until(expiry)
        read_timeout = START_READ_TIMEOUT
        if self._options.start_wait_from_cao:
            # outside the try below: a failed allowance read is an error of its own, and the
            # Start was not sent
            read_timeout = float(
                self._start_wait(req["idempotency_key"], req["agent_profile"], writer)
            )
        # with an expiry (a host door's write), the create is made only when its connect and its
        # whole read can end by then
        creating = self._room(expiry, CONNECT_TIMEOUT + read_timeout)
        try:
            data = writer.create_session(
                agent_profile=req["agent_profile"],
                provider=provider,
                session_name=req.get("name"),
                working_directory=req["working_directory"],
                initial_message=req.get("message") or None,
                idempotency_key=req["idempotency_key"],
                model=model,
                read_timeout=read_timeout,
                **_bound(creating),
            )
        except ShelfError as err:
            if self._options.result_unknown and _no_answer(err):
                # not offered again with the same key: CAO's key does not outlive a deleted session.
                # With ``start_wait_from_cao`` the wait was CAO's own allowance, so CAO may still be
                # starting it: ``detail.reason`` says so.
                still = {"reason": "still_starting"} if self._options.start_wait_from_cao else None
                raise ShelfError("result_unknown", START_UNKNOWN_MESSAGE, detail=still) from None
            if self._options.start_wait_from_cao and _no_answer(err):
                # The request reached CAO, which may still be starting the session: this is not a
                # failure, and a blind retry is not offered. A retry with the same key is still
                # answered by CAO's idempotency, so it cannot start a second session.
                raise ShelfError(
                    "cao_timeout",
                    _STILL_STARTING_MESSAGE,
                    detail={"reason": "still_starting"},
                    retryable=False,
                ) from None
            if err.code != "cao_error":
                raise
            if not self._options.start_error_reasons:
                # CAO's own text is never copied into a message (it could echo the request); the
                # code and the HTTP status stay in ``detail`` and the message names the usual
                # causes.
                raise ShelfError("cao_error", _GENERIC_START_MESSAGE, detail=err.detail) from None
            # CAO's own text is never copied into a message (it could echo the request); the
            # reason and the HTTP status stay in ``detail`` and the message is a fixed string
            # chosen by this app for each classified cause.
            cao_body = getattr(err, "_cao_body", b"")
            reason, message = _classify_start_error(
                cao_body, provider, self._poller.provider_init_timeout()
            )
            start_detail = dict(err.detail) if isinstance(err.detail, dict) else {}
            start_detail["reason"] = reason
            raise ShelfError("cao_error", message, detail=start_detail) from None
        created = data.get("session_name")
        bare = (
            created[len("cao-") :]
            if isinstance(created, str) and created.startswith("cao-")
            else created
        )
        if not isinstance(bare, str) or not bare:
            bare = req.get("name") or ""
        result: Dict[str, Any] = {"session": bare, "conductor_id": data["id"]}
        if model is not None:
            mh = data.get("model_honored")
            result["model_honored"] = mh if isinstance(mh, bool) else None
        with self._lock:
            if len(self._started) >= MAX_START_RESULTS:
                del self._started[min(self._started, key=lambda k: self._started[k][0])]
            self._started[memo] = (now, result)
        return dict(result)

    # ----------------------------------------------------------------------------- stop: plan
    def stop_plan(self, body: Any, *, expiry: Optional[float] = None) -> Dict[str, Any]:
        """Read what a stop would end, and keep it as a plan. ``expiry``: see ``_room``."""
        req = validate_object(body, STOP_PLAN)
        scope = req["scope"]
        names = req.get("sessions")
        if scope == "stale" and names is not None:
            raise ShelfError("invalid_request", "sessions is only for scope 'named'")
        if scope == "named":
            if not names:
                raise ShelfError("invalid_request", "sessions is required for scope 'named'")
            if len(set(names)) != len(names):
                raise ShelfError("invalid_request", "a session is listed twice")
        writer = self._writer_until(expiry)
        truncated = False
        if scope == "stale":
            snap = self._poller.peek()
            candidates = sorted(
                (s for s in (snap or {}).get("sessions", []) if s["tier"] == "stale"),
                key=lambda s: (-s["idle_seconds"], s["name"]),
            )
            truncated = len(candidates) > MAX_STOP_TARGETS
            names = [s["name"] for s in candidates[:MAX_STOP_TARGETS]]
        assert names is not None
        thresholds = self._thresholds()
        listed: List[Dict[str, Any]] = []
        plan_sessions: Dict[str, _PlanSession] = {}
        callers, live = self._poller.caller_ids(), self._poller.role_live_ids()
        now = self._now()
        for name in names:
            read = writer.get_session(cao_session_name(name), **_bound(self._room(expiry)))
            rows = [r for r in read["terminals"] if _valid_id(r)]
            if not rows:
                if scope == "named":
                    raise ShelfError("not_found", "that session has no terminals")
                continue
            facts = _facts(rows, now, thresholds)
            if scope == "stale" and facts["tier"] != "stale":
                continue  # it moved since the shelf was last read: not listed
            roles = tiering.assign_roles(rows, callers, live)
            listed.append(
                {
                    "name": name,
                    "tier": facts["tier"],
                    "last_active": facts["last_active"],
                    "terminals": [
                        {
                            "id": str(r["id"]),
                            "label": (
                                r.get("tmux_window")
                                if isinstance(r.get("tmux_window"), str)
                                else ""
                            ),
                            "role": roles[str(r["id"])],
                            "status": tiering._status(r.get("status")),
                        }
                        for r in rows
                    ],
                    "working": facts["working"],
                }
            )
            plan_sessions[name] = _PlanSession({str(r["id"]) for r in rows}, facts["last_active"])
        plan_id = secrets.token_urlsafe(18)
        expires = self._clock() + PLAN_TTL_SECONDS
        with self._lock:
            self._prune_plans()
            self._plans[plan_id] = _Plan(scope, expires, plan_sessions)
        return {
            "plan_id": plan_id,
            "expires_at": _iso(expires),
            "sessions": listed,
            "truncated": truncated,
        }

    def _prune_plans(self) -> None:
        now = self._clock()
        for key in [k for k, p in self._plans.items() if p.expires_at <= now]:
            del self._plans[key]
        while len(self._plans) >= MAX_PLANS:
            del self._plans[min(self._plans, key=lambda k: self._plans[k].expires_at)]

    def _thresholds(self) -> Dict[str, float]:
        s = self._settings()
        return {"warm_hours": float(s["warm_hours"]), "stale_hours": float(s["stale_hours"])}

    # --------------------------------------------------------------------------- stop: execute
    def stop_execute(self, body: Any, *, expiry: Optional[float] = None) -> Dict[str, Any]:
        """Stop the plan's sessions the page confirmed, each only after its checks. ``expiry``: see
        ``_room``; the wait for another stop ends by it too, and a session whose turn comes too
        late for its read and its stop is not stopped (nothing is sent for it)."""
        req = validate_object(body, STOP_EXECUTE)
        items: List[Dict[str, Any]] = req["sessions"]
        with self._lock:
            plan = self._plans.get(req["plan_id"])
            if plan is None or plan.expires_at <= self._clock():
                self._plans.pop(req["plan_id"], None)
                raise ShelfError("plan_expired", "that plan is unknown or older than 5 minutes")
        if plan.scope == "stale" and any(i.get("acknowledge_working") for i in items):
            raise ShelfError(
                "invalid_request", "a clean-up plan cannot stop sessions that are working"
            )
        writer = self._writer_until(expiry)
        thresholds = self._thresholds()
        results: List[Dict[str, Any]] = []
        halted = False
        # one stop at a time; a stop that cannot start in time stops nothing (its host may have
        # given up on it), and nothing of its plan is used
        room = self._room(expiry)  # no time for one call: nothing of the stop is done
        bounded = self._options.write_bounds or room is not None
        if not bounded:
            self._stop_lock.acquire()  # as long as the other stop takes
        else:
            wait = STOP_LOCK_WAIT_SECONDS if room is None else min(STOP_LOCK_WAIT_SECONDS, room)
            if not self._stop_lock.acquire(timeout=wait):
                said = "not stopped: another stop on this profile is still running. Try again."
                return {"results": [_result(i["name"], "failed", said) for i in items]}
        try:
            with self._lock:
                if bounded and plan.expires_at <= self._clock():
                    # it expired while this stop waited for the other: the sessions were not
                    # read for this stop since, so none is deleted
                    self._plans.pop(req["plan_id"], None)
                    raise ShelfError("plan_expired", "that plan is unknown or older than 5 minutes")
            # the wait for the other stop can use up the time: no room left for the first call,
            # refused as before the wait (request_expired), with nothing done
            self._room(expiry)
            late = False
            for item in items:
                name = item["name"]
                if halted:
                    results.append(_result(name, "failed", "not attempted: CAO stopped answering"))
                    continue
                if late:
                    results.append(_result(name, "failed", STOP_EXPIRED_MESSAGE))
                    continue
                try:
                    outcome, message, halted = self._stop_one(
                        writer, plan, item, thresholds, expiry
                    )
                except RequestExpired:
                    late = True  # this session and the ones after it: nothing is sent for them
                    outcome, message = "failed", STOP_EXPIRED_MESSAGE
                log.info(
                    "stop session=%s terminals=%d outcome=%s",
                    name,
                    len(plan.sessions[name].terminal_ids) if name in plan.sessions else 0,
                    outcome,
                )
                results.append(_result(name, outcome, message))
        finally:
            self._stop_lock.release()
        return {"results": results}

    def _stop_one(
        self,
        writer: CaoWriter,
        plan: _Plan,
        item: Mapping[str, Any],
        thresholds: Mapping[str, float],
        expiry: Optional[float] = None,
    ) -> Tuple[str, Optional[str], bool]:
        """One session: ``(outcome, message, halt)``. Sends a DELETE only after every check. With
        an ``expiry``, a read or a stop that cannot end by it raises ``request_expired`` instead;
        nothing was sent for the session then, so the plan is not used for it and the session can
        be stopped with this plan again."""
        name = item["name"]
        reading = self._room(expiry)
        with self._lock:
            listed = plan.sessions.get(name)
            if listed is None or name in plan.consumed:
                return "skipped_not_in_plan", "not in this plan, or already handled", False
            plan.consumed.add(name)
        try:
            data = writer.get_session(cao_session_name(name), **_bound(reading))
        except RequestExpired:
            with self._lock:
                plan.consumed.discard(name)  # nothing was read for it: the plan is not used
            raise
        except ShelfError as err:
            if err.code == "not_found":
                return "not_found", "the session is already gone", False
            return "failed", f"could not read the session ({err.code})", err.code in TRANSPORT_CODES
        rows = [r for r in data["terminals"] if _valid_id(r)]
        facts = _facts(rows, self._now(), thresholds)
        ids = {str(r["id"]) for r in rows}
        if not ids <= listed.terminal_ids:
            return "skipped_changed", "terminals were added since the plan", False
        if facts["last_active"] != item["last_active"] or item["last_active"] != listed.last_active:
            return "skipped_changed", "the session was active since the plan", False
        if facts["working"] and not (item.get("acknowledge_working") and plan.scope == "named"):
            return "skipped_working", "the session is working or waiting for an answer", False
        try:
            stopping = self._room(expiry)  # raised: the session is not stopped, nothing is sent
            writer.delete_session(cao_session_name(name), **_bound(stopping))
        except RequestExpired:
            # no time for the DELETE, or its connect ended after the expiry: not sent, so the
            # plan is not used for it ("Try again" with the same plan), as after a refused read
            with self._lock:
                plan.consumed.discard(name)
            raise
        except ShelfError as err:
            if err.code == "not_found":
                return "not_found", "the session is already gone", False
            if self._options.result_unknown and _no_answer(err):
                # the plan is used: a second press cannot send it again
                said = f"CAO did not answer the stop ({err.code}); the next read shows if it ended"
                return "unknown", said, True
            return "failed", f"CAO did not stop it ({err.code})", err.code in TRANSPORT_CODES
        return "stopped", None, False


def _valid_text_id(text: str) -> bool:
    return TERMINAL_ID_RE.fullmatch(text) is not None


def _valid_id(row: Any) -> bool:
    try:
        check_terminal_id(row.get("id"))
    except (ShelfError, AttributeError):
        return False
    return True


def _facts(
    rows: List[Mapping[str, Any]], now: datetime, thresholds: Mapping[str, float]
) -> Dict[str, Any]:
    """Tier, youngest ``last_active`` (CAO's own text) and whether anything is working."""
    youngest_at: Optional[datetime] = None
    raw: Any = None
    for r in rows:
        moment = tiering.parse_time_or_none(r.get("last_active"))
        if moment is not None and (youngest_at is None or moment > youngest_at):
            youngest_at, raw = moment, r.get("last_active")
    age, age_known = tiering.session_age(rows, now)
    statuses = [tiering._status(r.get("status")) for r in rows]
    tier, _, _ = tiering.classify(
        statuses,
        age,
        float(thresholds["warm_hours"]),
        float(thresholds["stale_hours"]),
        age_known,
    )
    return {
        "tier": tier,
        "last_active": raw if isinstance(raw, str) else "",
        "working": any(s in WORKING_STATUSES for s in statuses),
    }


def _result(name: str, outcome: str, message: Optional[str]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"name": name, "outcome": outcome}
    if message:
        out["message"] = message[:300]
    return out
