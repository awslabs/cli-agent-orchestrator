from datetime import datetime, timezone
from enum import Enum
from typing import Annotated, Any, Dict, List, Literal, Optional, get_args

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from cli_agent_orchestrator.models.kiro_engine import KiroEngine
from cli_agent_orchestrator.models.provider import ProviderType

# Terminal ID validation (8 character hex string)
TerminalId = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{8}$")]


class TerminalStatus(str, Enum):
    """Terminal status enumeration with provider-aware states."""

    UNKNOWN = "unknown"
    IDLE = "idle"
    PROCESSING = "processing"
    COMPLETED = "completed"
    WAITING_USER_ANSWER = "waiting_user_answer"
    ERROR = "error"


class TerminalInputBlockedReason(str, Enum):
    """Machine-readable cause of a ``TerminalInputBlockedError``.

    Lets a catcher like inbox_service's delivery loop decide PENDING-vs-FAILED from the raise
    site's own classification instead of taking a second, possibly stale or unreliable (e.g.
    herdr's CLI-backed ``get_status`` returning UNKNOWN on any error) status read (#896).
    """

    PROVIDER_ERROR = "provider_error"
    WAITING_USER_ANSWER = "waiting_user_answer"
    # The terminal's deferred initialization failed durably, or a Kiro terminal's
    # init ended without CAO recording that its identity check passed (#1074): a
    # refused Kiro identity, an init timeout before the header was read, a server
    # restart mid-init. Permanent, like PROVIDER_ERROR.
    INIT_FAILED = "init_failed"
    # A Kiro terminal this server is still initializing has not passed its identity
    # check yet (#1074), or a running one hides the header that names its agent
    # (#1135). Transient, like WAITING_USER_ANSWER: the inbox keeps the message
    # pending and delivers it once the header names the agent.
    IDENTITY_PENDING = "identity_pending"
    # A Kiro terminal's header names another agent than the one it was started with,
    # for example plan mode's (#1135). A person has to switch back, so the inbox
    # marks the message FAILED, as for PROVIDER_ERROR.
    AGENT_CHANGED = "agent_changed"


class TerminalInputBlockedError(Exception):
    """Raised when a terminal is alive but blocked on an interactive prompt that needs a human
    (or an explicit answer_user_prompt call) to proceed -- never auto-answered.

    Defined here (not in services/terminal_service.py, its original home) because
    providers/claude_code.py (and any other provider) needs to raise it from initialize() and
    services/terminal_service.py already imports providers/manager.py, which imports the concrete
    provider modules -- a provider importing back from terminal_service would be a circular
    import. models/terminal.py has no such dependency. terminal_service.py re-exports this name
    unchanged so every existing `from cli_agent_orchestrator.services.terminal_service import
    TerminalInputBlockedError` caller keeps working without edits.

    Two raise sites share this one exception, both in services/terminal_service.py's
    send_input(), and each sets ``reason`` so the catcher can tell them apart:
    1. The terminal's status is ERROR: its provider process may have exited -- refuse to type into
       what may now be a bare shell, since queued input would execute as arbitrary commands.
       Raised with ``reason=TerminalInputBlockedReason.PROVIDER_ERROR``. ERROR can also be a
       failed turn of a provider that still runs; only a caller that passes
       ``allow_failed_turn`` is let through then (#2132). inbox_service treats the refusal as
       permanent in both cases and marks the batch FAILED.
    2. An orchestrated message -- any ``OrchestrationType`` (assign, handoff, send_message, and
       any member added later; the set is derived from the enum, see #896) -- would answer a
       prompt still showing WAITING_USER_ANSWER -- refuse, since only a real answer_user_prompt
       call (or the operator themselves) should resolve it. This guard only actually fires for a
       given provider once that provider's own
       ``blocks_orchestrated_input_while_waiting_user_answer`` property opts in (see
       providers/base.py) -- claude_code did not opt in until PR #539's round-2 fix, so before
       that an orchestrated message reaching a claude_code terminal parked on
       WAITING_USER_ANSWER was NOT refused here; it was pasted straight into the live prompt.
       Raised with ``reason=TerminalInputBlockedReason.WAITING_USER_ANSWER``. Transient: the
       dialog will close, so inbox_service keeps the batch PENDING for the next sweep.
    The Kiro identity gate (``terminal_service.terminal_input_refusal``, #1074) raises it
    with ``reason=TerminalInputBlockedReason.IDENTITY_PENDING`` while this server is still
    initializing a Kiro terminal whose identity check has not passed yet. Transient too.
    The check before each send (``terminal_service._refuse_if_agent_changed``, #1135) raises
    it with that reason, or with ``AGENT_CHANGED``, which is permanent.
    No provider raises this from initialize() today (providers/claude_code.py's init timeout
    raises a bare TimeoutError on purpose); ``reason`` defaults to ``None`` only so a caller
    outside this tree can still construct the exception without classifying it.
    Both sites are "this terminal needs a human, not a teardown" -- see terminal_service.py's own
    _schedule_deferred_init, which catches this exception specifically to leave the terminal
    running instead of tearing it down the way any other exception from initialize() (or from the
    send_input it triggers on the deferred-init path) would.

    ``repeat_of_logged_hold`` is about logging only. The native-status pane check
    (#896) sets it on a refusal that continues a hold it already logged, because
    delivery is retried for as long as the dialog stays open; a catcher that logs
    each refusal logs that one at DEBUG. Callers must not branch on it otherwise.

    ``dialog_unreported_by_status`` is True on a WAITING_USER_ANSWER refusal
    that came from that pane check: a dialog is on screen, and the terminal's
    reported status is not ``waiting_user_answer``. It is about the remedy a
    catcher names, nothing else. ``answer_user_prompt`` acts only on a terminal
    whose reported status is ``waiting_user_answer``, so it refuses this
    terminal, and a message that tells the caller to use it sends them to a
    tool that cannot help. The dialog has to be answered in the terminal.
    """

    def __init__(
        self,
        message: str,
        reason: Optional[TerminalInputBlockedReason] = None,
        *,
        repeat_of_logged_hold: bool = False,
        dialog_unreported_by_status: bool = False,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.repeat_of_logged_hold = repeat_of_logged_hold
        self.dialog_unreported_by_status = dialog_unreported_by_status


class ProviderExitedInputBlockedError(TerminalInputBlockedError):
    """Input was refused because the provider process is gone, not because it asked a question.

    Raised by ``services/terminal_service.py``'s delivery guards when the
    terminal's status is ERROR or its pane's foreground process is the shell that
    was running before the CLI launched (#1018), and with
    ``reason=TerminalInputBlockedReason.INIT_FAILED`` for a Kiro terminal whose
    init ended without a durable record that its identity check passed, or that
    carries a durable deferred-init failure without one (#1074). Still a
    ``TerminalInputBlockedError`` so every existing handler keeps its answer --
    409 at ``/terminals/{id}/input``, 504 at ``run_step``, FAILED in the inbox --
    but the deferred-init path catches this subclass FIRST and tears the worker
    down: there is no prompt to answer, ``answer_user_prompt`` refuses because
    the status is not WAITING_USER_ANSWER, and a re-send is refused again, so
    "leave it alive for the operator" would keep a dead worker registered and
    tell the supervisor to wait on a prompt that does not exist.
    """


class TerminalLimitError(Exception):
    """Raised when creating a terminal would exceed this node's tracked-terminal cap.

    The cap comes from ``settings_service.get_max_terminals()`` (the
    ``CAO_MAX_TERMINALS`` env var / ``server.max_terminals`` setting; unset =
    unlimited, preserving pre-cap behavior). It exists for the one-agent-per-pod
    Kubernetes topology: worker pods set ``CAO_MAX_TERMINALS=1`` so each pod
    hosts exactly one agent and a second placement is rejected loudly instead
    of silently oversubscribing the pod. Deliberately NOT a ``ValueError``
    subclass — the API layer maps ValueError from terminal creation to 404
    ("session not found"), whereas a capacity rejection must surface as its own
    status (429) so a scheduler/supervisor can retry on a different node.
    """


class Terminal(BaseModel):
    """Terminal model - represents a tmux window."""

    model_config = ConfigDict(use_enum_values=True)

    id: str = Field(..., description="Unique terminal identifier")
    name: str = Field(..., description="Terminal/window name")
    provider: ProviderType = Field(..., description="CLI tool provider")
    session_name: str = Field(..., description="Session name")
    agent_profile: Optional[str] = Field(None, description="Agent profile")
    memory_briefing: Optional[dict[str, Any]] = Field(
        default=None, exclude_if=lambda value: value is None
    )
    model: Optional[str] = Field(None, description="Model requested at launch")
    model_honored: Optional[bool] = Field(
        None, description="Whether the provider applies the requested launch model"
    )
    ephemeral: bool = Field(
        default=False, description="Server-computed ephemeral registry membership"
    )
    caller_id: Optional[str] = Field(
        None, description="Terminal that created this one via handoff/assign (callback target)"
    )
    callback_terminal_id: Optional[str] = Field(
        default=None,
        description=(
            "For a worker created from ANOTHER node (assign/handoff with target_host): "
            "the creating supervisor's terminal id, read back from the "
            "CAO_CALLBACK_TERMINAL_ID the supervisor injected into this terminal's "
            "session environment. caller_id is None for such rows because the "
            "supervisor has no row on this node. None for locally created terminals, "
            "and None again after a cao-server restart (the session-env store is "
            "process-local)."
        ),
    )
    allowed_tools: Optional[List[str]] = Field(None, description="Allowed CAO tools")
    delegate_tools: Optional[List[str]] = Field(
        None,
        description=(
            "Delegation ceiling: the most this terminal may grant to children it "
            "creates via assign/handoff/workflow steps. Resolved from the profile's "
            "delegateTools (or the role default) and capped by the creator's own "
            "ceiling at creation time. None for rows written before the column existed."
        ),
    )
    engine: Optional[KiroEngine] = Field(None, description="Resolved Kiro engine")
    identity_verified: Optional[bool] = Field(
        default=None,
        description=(
            "Whether CAO has recorded that this kiro_cli terminal passed its identity "
            "check (#1074), as stored on its row: False until the check passes, and "
            "while it is False CAO refuses input to the terminal whatever ``status`` "
            "says. None for other providers and for Kiro rows written before the "
            "column existed (#1131). Read-only: the input gate decides on the row, "
            "never on this field."
        ),
    )
    shell_command: Optional[str] = Field(
        None, description="Shell process name captured before kiro launch"
    )
    group: Optional[List[str]] = Field(
        None,
        description=(
            "Ordered, general-to-specific grouping array (e.g. "
            '["tenant_1", "project_5", "folder_12"]). CAO does ordered-prefix '
            "matching only; consumers own what the levels mean. None = this "
            "terminal participates in no group-based discovery (see "
            "list_siblings)."
        ),
    )
    description: Optional[str] = None
    kept: bool = Field(
        default=False,
        description=(
            "True when this finished child is being KEPT instead of torn down "
            "(terminal.keep_finished, issue #1225). CAO tears it down the normal way "
            "after kept_until; work or a waiting message normally postpones that. An "
            "operator delete removes it now."
        ),
    )
    kept_until: Optional[datetime] = Field(
        default=None,
        description="End of a kept child's idle window (UTC); None when not kept",
    )
    metadata: Optional[Dict[str, Any]] = Field(
        None, description="Free-form, consumer-defined JSON describing what this terminal is doing"
    )
    deferred_init_failure: Optional[Dict[str, Any]] = Field(
        None,
        description=(
            "CAO-owned durable deferred-initialization failure metadata. "
            "Separate from consumer metadata so clients cannot overwrite lifecycle truth."
        ),
    )
    telemetry: Optional[Dict[str, Any]] = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "What arrived of the CLI's own telemetry: {state, reason, records, gaps, gaps_unknown}, "
            "see docs/telemetry.md. Absent when telemetry is off, or was at launch."
        ),
    )
    launch_notes: Optional[List[str]] = Field(
        default=None,
        description=(
            "Notes on how this launch was admitted, for the operator. Today only a Kiro "
            "v3 launch on a kiro-cli version still pending operator verification, "
            "admitted by the operator opt-in kiro.v3_allow_unverified_versions "
            "(#1167, provisional). Response-only, never persisted; None when there is "
            "nothing to note."
        ),
    )
    memory_manager: Optional[Dict[str, Any]] = Field(
        default=None,
        description=(
            "Outcome of the memory_manager sidecar a POST /sessions request asked for "
            "(memory_manager=true): {state: 'scheduled' | 'refused', detail}. 'refused' "
            "means the sidecar's tools exceed this primary's recorded delegation ceiling "
            "and it was not launched; detail carries the refusal text. Response-only, "
            "never persisted; None when no sidecar was requested."
        ),
    )
    initial_delivery: Optional[Dict[str, Any]] = Field(
        default=None,
        description=(
            "Durable outcome of the initial message this terminal was created with "
            "(deferred init): state pending/delivered/failed plus kind and message. A "
            "failed outcome may also carry typed: true, meaning the message was, or may "
            "have been, typed into the pane at least once before the failure, so check "
            "the terminal before sending it again; absent means nothing is known to have "
            "been typed. None when no initial message was accepted at creation."
        ),
    )
    session_incarnation_id: Optional[str] = Field(
        None,
        description=(
            "Durable CAO session incarnation identifier. Session names may be reused; "
            "this value distinguishes retained rows from a later replacement."
        ),
    )
    launch_uid: Optional[str] = Field(
        None,
        description=(
            "Random UUID of the launch that made this terminal. Unlike the terminal id it "
            "never repeats. None (unknown) for a terminal made before the field existed."
        ),
    )
    status: Optional[TerminalStatus] = Field(
        None, description="Current terminal status (live only)"
    )
    status_generation: Optional[int] = Field(
        default=None,
        description=(
            "Output generation that ``status`` was EARNED at, from "
            "StatusMonitor.status_observation(). A status counts as evidence for a "
            "particular send only when this is strictly greater than the dispatch "
            "boundary that POST /terminals/{id}/input returned for that send: a status "
            "VALUE alone cannot carry recency, so a ready status cached before a send is "
            "otherwise indistinguishable from one earned after it (#735, #407). None for "
            "event-inbox backends (herdr), which derive status on demand and never advance "
            "the generation, and None on a server that does not report it."
        ),
    )
    output_generation: Optional[int] = Field(
        default=None,
        description=(
            "The terminal's CURRENT output generation (StatusMonitor.output_generation()), "
            "reported alongside ``status_generation`` so a client can tell three cases "
            "apart against the dispatch boundary of a send. Equal to the boundary, "
            "nothing has landed since the send; above it while ``status_generation`` is "
            "still at or below it, output landed but the status was never re-earned, which "
            "is either "
            "a turn so fast its PROCESSING was never sampled or a repaint of the previous "
            "frame and the server cannot tell which, so a client must bound its wait rather "
            "than refuse until timeout (#735 review, P2-2); below it, the server's counter "
            "was reset (restart) and the boundary no longer shares its timeline. "
            "What it counts: output that changed "
            "the screen. A chunk that changes no cell, such as the terminal-mode codes an "
            "idle Antigravity CLI repeats, does not advance it, and it is counted in the "
            "same units as ``status_generation`` and the boundary. A turn that leaves every "
            "row's text as it was is not counted either (docs/inbox-delivery.md, Submit "
            "Confirmation). A provider read from raw output (one that does not use screen "
            "detection, such as kiro_cli and copilot_cli, and every provider when "
            "CAO_PYTE_STATUS is false) counts every chunk. For the others, a chunk counts "
            "even when the text is the same if the rows CAO must read (the rows the chunk "
            "dirtied, or every row when the text on record is unknown) hold more written "
            "cells than the comparison budget (2 cells for each character of the chunk, "
            "plus 512; a scroll, or a full repaint of a full screen; the budget is counted "
            "in cells, not rows). Each later chunk that dirties a row counts too, up to and "
            "including the first chunk that can read every row within the budget; after that "
            "chunk, a chunk that leaves the text of every row the same does not count. "
            "None for event-inbox backends (herdr) and on a server that does not report it."
        ),
    )
    last_active: Optional[datetime] = Field(None, description="Last active timestamp (UTC)")

    @field_validator("last_active")
    @classmethod
    def _last_active_is_utc(cls, v: Optional[datetime]) -> Optional[datetime]:
        if v is not None and v.tzinfo is None:
            return v.replace(tzinfo=timezone.utc)
        return v


class LaunchOwnerName(BaseModel):
    name: str


class LaunchOwner(LaunchOwnerName):
    uid: int


ProviderToolRule = Literal[
    "native", "installed", "advisory", "provider_profile", "off", "unlimited", "unknown"
]


LaunchParent = Literal["launch", "none", "workflow_run", "flow", "unknown"]


class LaunchSnapshot(BaseModel):
    """Facts recorded with the launch, before provider initialization.

    Here ``None`` means that the fact was not recorded. ``LaunchIdentity`` says it in words.
    """

    owner: LaunchOwner | None = None
    parent: LaunchParent = "unknown"
    parent_launch_uid: str | None = None
    parent_launch_name: str | None = None
    host: str | None = None
    backend: str | None = None
    configured_tools: list[str] | None = None
    delegation_ceiling: list[str] | None = None
    provider_rule: ProviderToolRule = "unknown"


LaunchFact = Literal[
    "owner",
    "parent",
    "parent_launch_uid",
    "parent_launch_name",
    "host",
    "backend",
    "configured_tools",
    "delegation_ceiling",
    "provider_rule",
    "last_confirmed_state",
    "last_confirmed_at",
]
LAUNCH_FACTS: tuple[LaunchFact, ...] = get_args(LaunchFact)


class LaunchIdentity(BaseModel):
    """What the terminal detail route says about a launch. No field is ever null.

    A fact that CAO has no record of says ``"unknown"`` and is listed in ``not_recorded``.
    Decide by that list: a profile or a host can really be called "unknown". The two
    ``parent_launch_*`` fields are ``"none"`` when ``parent`` is not an agent launch.
    An empty tool list means that no tool was configured.
    """

    not_recorded: list[LaunchFact] = Field(default_factory=lambda: list(LAUNCH_FACTS))
    owner: LaunchOwnerName | Literal["unknown"] = "unknown"
    parent: LaunchParent = "unknown"
    parent_launch_uid: str = "unknown"
    parent_launch_name: str = "unknown"
    host: str = "unknown"
    backend: str = "unknown"
    configured_tools: list[str] | Literal["unknown"] = "unknown"
    delegation_ceiling: list[str] | Literal["unknown"] = "unknown"
    provider_rule: ProviderToolRule = "unknown"
    execution_state: Literal["unknown"] = "unknown"
    last_confirmed_state: Literal["started", "launch_failed", "unknown"] = "unknown"
    last_confirmed_at: datetime | Literal["unknown"] = "unknown"
    cao_enforcement: Literal["off"] = "off"


class TerminalDetails(Terminal):
    """The response of the terminal detail route only."""

    identity: LaunchIdentity = Field(default_factory=LaunchIdentity)


class AgentStepResult(BaseModel):
    """Transient result of one agent step (issue #312, C3b). Not persisted.

    ``run_agent_step`` returns this ONLY on success (status COMPLETED); all
    failure modes raise narrow exceptions instead. It lives here in the terminal
    layer (not the workflow module) because it is the generic step substrate's
    return type and is conceptually workflow-independent — keeping it out of
    ``models/workflow.py`` lets ``services/agent_step.py`` avoid importing the
    workflow module (and its jsonschema/yaml deps).
    """

    terminal_id: str
    memory_briefing: Optional[dict[str, Any]] = Field(
        default=None, exclude_if=lambda value: value is None
    )
    memory_written: Optional[list[dict[str, str]]] = Field(
        default=None, exclude_if=lambda value: value is None
    )
    memory_receipt_error: Optional[str] = Field(
        default=None, exclude_if=lambda value: value is None
    )
    last_message: str
    status: TerminalStatus
    # True only when run_agent_step itself deleted the worker terminal it created
    # (issue #1203). False for reused terminals, teardown=False, and a failed delete.
    torn_down: bool = False
    waited_seconds: float = 0.0
